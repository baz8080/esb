import contextlib
import copy
import errno
import io
import json
import os
import re
import signal
import sqlite3
import tempfile
import threading
import unittest
import unittest.mock
import urllib.error
from datetime import UTC, datetime, timedelta
from pathlib import Path

from esb_outages import alert
from esb_outages import client as esb_client
from esb_outages.client import ApiError, AuthError, NotFound, TransientError
from esb_outages.poll import (
    DEFAULT_DELAY_MS,
    EMPTY_RUNS_BEFORE_ALERT,
    EMPTY_RUNS_BETWEEN_ALERTS,
    RUN_BUDGET_S,
    check_writable,
    poll_lock,
    run_check,
    run_poll,
)
from esb_outages.store import Store

from .helpers import FakeClient, detail, local_server, make_list, quietly, stop_server

REPO = Path(__file__).resolve().parent.parent


class PollTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._tmp.name)
        # A shell that has sourced the Pi's env file would otherwise send every
        # fake poll's alarm and heartbeat to the real channels.
        self._env = unittest.mock.patch.dict(os.environ)
        self._env.start()
        os.environ.pop("ESB_ALERT_WEBHOOK", None)
        os.environ.pop("ESB_HEARTBEAT_URL", None)

    def tearDown(self):
        self._env.stop()
        self._tmp.cleanup()

    def poll(self, client):
        code, self.out, self.err = quietly(run_poll, self.data_dir, client=client, delay_ms=0, lock_wait_s=0)
        return code

    def store(self):
        return Store(self.data_dir).open()

    def client_with(self, *kinds):
        details = {detail(k)["outageId"]: detail(k) for k in kinds}
        return FakeClient(list_body=make_list(*[detail(k) for k in kinds]), details=details)


class TestHappyPath(PollTestCase):
    def test_successful_run_exits_zero_and_stores_everything(self):
        client = self.client_with("fault", "planned", "restored")
        self.assertEqual(self.poll(client), alert.EXIT_OK)

        with self.store() as store:
            stats = store.stats()
        self.assertEqual(stats["outages"], 3)
        self.assertEqual(stats["detailed"], 3)
        self.assertEqual(stats["final"], 1)
        self.assertEqual(stats["runs"], 1)

    def test_second_run_skips_finalised_outages(self):
        # The efficiency guarantee: restored outages are never re-fetched.
        client = self.client_with("fault", "planned", "restored")
        self.poll(client)
        client.detail_calls.clear()
        self.poll(client)

        self.assertNotIn(detail("restored")["outageId"], client.detail_calls)
        self.assertEqual(len(client.detail_calls), 2)

    def test_raw_log_records_every_response(self):
        self.poll(self.client_with("fault", "restored"))
        with self.store() as store:
            runs = list(store.iter_raw("runs"))
            obs = list(store.iter_raw("observations"))
        start, end = runs
        self.assertEqual(start["list_body"], make_list(detail("fault"), detail("restored")))
        self.assertEqual((end["event"], end["run_id"], end["status"]), ("end", start["run_id"], "ok"))
        self.assertEqual(len(obs), 2)


class TestFailurePaths(PollTestCase):
    def test_rejected_key_exits_two(self):
        client = FakeClient(list_error=AuthError("401 rejected"))
        self.assertEqual(self.poll(client), alert.EXIT_AUTH)

    def test_unreachable_api_exits_three(self):
        client = FakeClient(list_error=TransientError("connection refused"))
        self.assertEqual(self.poll(client), alert.EXIT_UNREACHABLE)

    def test_a_failed_list_alerts_with_the_banner_for_its_cause(self):
        self.poll(FakeClient(list_error=AuthError("401 rejected")))
        self.assertIn("KEY REJECTED", self.err)
        self.poll(FakeClient(list_error=TransientError("connection refused")))
        self.assertIn("API UNREACHABLE", self.err)
        self.assertNotIn("KEY REJECTED", self.err)

    def test_a_404_on_the_list_is_unreachable_not_a_crash(self):
        client = FakeClient(list_error=NotFound("404 for /outages"))
        self.assertEqual(self.poll(client), alert.EXIT_UNREACHABLE)
        self.assertEqual(quietly(run_check, client)[0], alert.EXIT_UNREACHABLE)

    def test_a_key_rejected_mid_run_keeps_the_errors_before_it(self):
        many = [dict(detail("fault"), outageId=str(4000000 + i)) for i in range(3)]
        errors = {
            many[0]["outageId"]: TransientError("503"),
            many[1]["outageId"]: TransientError("503"),
            many[2]["outageId"]: AuthError("401 rejected"),
        }
        self.poll(FakeClient(list_body=make_list(*many), details={}, detail_errors=errors))
        with self.store() as store:
            row = store.conn.execute("SELECT n_errors, error_summary FROM run").fetchone()
        self.assertEqual(row["n_errors"], 3)
        self.assertEqual(row["error_summary"].count("503"), 2)

    def test_failures_are_still_recorded_in_the_run_table(self):
        self.poll(FakeClient(list_error=AuthError("401 rejected")))
        with self.store() as store:
            row = store.conn.execute("SELECT * FROM run").fetchone()
        self.assertEqual(row["status"], "auth_error")
        self.assertEqual(row["exit_code"], alert.EXIT_AUTH)

    def test_a_run_that_failed_at_the_list_is_in_the_raw_log_with_its_status(self):
        self.poll(FakeClient(list_error=AuthError("401 rejected")))
        self.poll(FakeClient(list_error=AuthError("403 rejected", 403)))
        self.poll(FakeClient(list_error=TransientError("connection refused")))
        with self.store() as store:
            starts = [record for record in store.iter_raw("runs") if record.get("event") != "end"]
        logged = [(start["list_status"], start["status"], start["list_body"]) for start in starts]
        self.assertEqual(logged, [(401, "auth_error", None), (403, "auth_error", None), (0, "unreachable", None)])

    def test_schema_drift_exits_four(self):
        body = dict(detail("fault"))
        body["brandNewField"] = "surprise"
        client = FakeClient(list_body=make_list(detail("fault")), details={body["outageId"]: body})
        self.assertEqual(self.poll(client), alert.EXIT_SCHEMA_DRIFT)

    def test_a_drifted_run_alerts_with_the_field_that_changed(self):
        body = dict(detail("fault"))
        body["brandNewField"] = "surprise"
        self.poll(FakeClient(list_body=make_list(detail("fault")), details={body["outageId"]: body}))
        self.assertIn("API SCHEMA CHANGED", self.err)
        self.assertIn("brandNewField", self.err)

    def test_a_drifted_list_alerts_with_what_is_wrong_with_each_field(self):
        item = make_list(detail("fault"))["outageMessage"][0]
        item["brandNew"] = 2
        del item["p"], item["t"]
        self.poll(FakeClient(list_body={"outageMessage": [item]}))
        self.assertIn("- unexpected list field(s): brandNew\n", self.err)
        self.assertIn("- missing list field(s): p, t\n", self.err)

    def test_a_field_changed_on_every_outage_is_reported_once(self):
        bodies = [dict(detail("fault"), outageId=str(4000000 + i), brandNewField=i) for i in range(3)]
        self.poll(FakeClient(list_body=make_list(*bodies), details={body["outageId"]: body for body in bodies}))
        self.assertEqual(self.err.count("- unexpected field(s): brandNewField\n"), 1)

    def test_drifted_response_is_still_written_to_the_raw_log(self):
        # Exiting non-zero must not mean discarding data.
        body = dict(detail("fault"))
        body["brandNewField"] = "surprise"
        client = FakeClient(list_body=make_list(detail("fault")), details={body["outageId"]: body})
        self.poll(client)
        with self.store() as store:
            obs = list(store.iter_raw("observations"))
        self.assertEqual(obs[0]["body"]["brandNewField"], "surprise")

    def test_purged_outage_is_normal_and_does_not_fail_the_run(self):
        # 404 between the list call and the detail call is expected behaviour.
        client = FakeClient(list_body=make_list(detail("fault")), details={})
        self.assertEqual(self.poll(client), alert.EXIT_OK)
        with self.store() as store:
            row = store.conn.execute("SELECT * FROM outage").fetchone()
            obs = list(store.iter_raw("observations"))
        # The stub survives with its coordinates from the list response.
        self.assertEqual(row["has_detail"], 0)
        self.assertIsNotNone(row["lat"])
        self.assertEqual(obs[0]["http_status"], 404)

    def synthetic_outages(self, count, failing=0):
        """`count` distinct live outages, the first `failing` of which error out."""
        template = detail("fault")
        bodies = [dict(template, outageId=str(9000000 + i), location=f"Place {i}") for i in range(count)]
        return FakeClient(
            list_body=make_list(*bodies),
            details={body["outageId"]: body for body in bodies},
            detail_errors={body["outageId"]: TransientError("boom") for body in bodies[:failing]},
        )

    def test_broad_failure_exits_five(self):
        self.assertEqual(self.poll(self.synthetic_outages(10, failing=6)), alert.EXIT_PARTIAL)

    def test_a_broad_failure_alerts_with_how_many_fetches_failed(self):
        self.poll(self.synthetic_outages(10, failing=6))
        self.assertIn("6 of 10 detail fetches failed", self.err)

    def test_isolated_failures_do_not_fail_the_run(self):
        # Not data loss: these outages stay listed and unfinalised, so the next
        # run retries them. Alerting here would just train us to ignore emails.
        self.assertEqual(self.poll(self.synthetic_outages(10, failing=2)), alert.EXIT_OK)

    def test_a_single_failure_on_a_tiny_run_does_not_fail_the_run(self):
        # 1 of 3 is 33%, over the ratio, but well under the absolute floor.
        self.assertEqual(self.poll(self.synthetic_outages(3, failing=1)), alert.EXIT_OK)

    def test_failed_outages_are_retried_on_the_next_run(self):
        failing = self.synthetic_outages(4, failing=2)
        self.poll(failing)
        healthy = self.synthetic_outages(4, failing=0)
        self.poll(healthy)
        # All four still needed fetching: none were finalised by the failed run.
        self.assertEqual(len(healthy.detail_calls), 4)
        with self.store() as store:
            self.assertEqual(store.stats()["detailed"], 4)

    def test_key_dying_mid_run_aborts_immediately(self):
        # No point burning hundreds of guaranteed-failing requests. The key
        # dies on the fault's fetch; the restored outage ranks ahead of it, so
        # what is asserted is that nothing follows the failure.
        kinds = ["fault", "planned", "restored"]
        details = {detail(k)["outageId"]: detail(k) for k in kinds}
        dying = detail("fault")["outageId"]
        client = FakeClient(
            list_body=make_list(*[detail(k) for k in kinds]),
            details=details,
            detail_errors={dying: AuthError("401 mid-run")},
        )
        self.assertEqual(self.poll(client), alert.EXIT_AUTH)
        self.assertEqual(client.detail_calls[-1], dying)
        self.assertEqual(len(client.detail_calls), 2)

    def test_a_403_on_one_outage_does_not_stop_the_others(self):
        client = self.synthetic_outages(3)
        refused = "9000000"
        client.detail_errors = {refused: AuthError("403 rejected", 403)}
        self.assertEqual(self.poll(client), alert.EXIT_OK)
        self.assertEqual(len(client.detail_calls), 3)
        with self.store() as store:
            self.assertEqual(store.stats()["detailed"], 2)


class TestUnwritableDataDir(PollTestCase):
    @unittest.skipIf(os.geteuid() == 0, "root bypasses permission checks")
    def test_readonly_directory_exits_six_without_a_traceback(self):
        # The directory exists but the process cannot write to it: a full disk,
        # or an owner that does not match the user the collector runs as.
        target = self.data_dir / "readonly"
        target.mkdir()
        os.chmod(target, 0o500)
        try:
            client = self.client_with("fault")
            self.assertEqual(quietly(run_poll, target, client=client, delay_ms=0)[0], alert.EXIT_STORAGE)
            # Fails before touching the network: nothing to report on.
            self.assertEqual(client.list_calls, 0)
        finally:
            os.chmod(target, 0o700)

    def test_an_overlapping_run_removing_the_probe_is_not_an_alarm(self):
        touch = Path.touch

        def touched_then_removed_by_the_other_run(path, *args, **kwargs):
            touch(path, *args, **kwargs)
            os.unlink(path)

        with unittest.mock.patch.object(Path, "touch", touched_then_removed_by_the_other_run):
            self.assertIsNone(check_writable(self.data_dir))

    def test_leaves_no_probe_file_behind(self):
        self.poll(self.client_with("fault"))
        self.assertFalse((self.data_dir / ".write-test").exists())


class TestAFailureMidRun(PollTestCase):
    """What the pre-run probe cannot see still reaches the webhook, and a run
    that stored nothing sends no heartbeat."""

    def setUp(self):
        super().setUp()
        self.requests = []
        url, self.server, self.thread = local_server(self.requests)
        os.environ["ESB_HEARTBEAT_URL"] = url
        os.environ["ESB_ALERT_WEBHOOK"] = url.replace("/hook", "/alert")

    def tearDown(self):
        stop_server(self.server, self.thread)
        super().tearDown()

    def poll_failing(self, method, error):
        with (
            unittest.mock.patch.object(Store, method, side_effect=error),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            return self.poll(self.client_with("fault"))

    def test_a_full_disk_is_a_storage_alert(self):
        code = self.poll_failing("write_run_raw", OSError(28, "No space left on device"))
        self.assertEqual(code, alert.EXIT_STORAGE)
        self.assertEqual([p for p, _ in self.requests], ["/alert"])
        self.assertIn("No space left on device", self.requests[0][1])

    def test_a_full_database_is_a_storage_alert(self):
        error = sqlite3.OperationalError("database or disk is full")
        error.sqlite_errorcode = sqlite3.SQLITE_FULL
        self.assertEqual(self.poll_failing("apply_list", error), alert.EXIT_STORAGE)
        self.assertEqual([p for p, _ in self.requests], ["/alert"])

    def test_a_database_from_older_code_is_not_a_disk_problem(self):
        try:
            with contextlib.closing(sqlite3.connect(":memory:")) as conn:
                conn.execute("SELECT no_such_column FROM sqlite_master")
        except sqlite3.OperationalError as caught:
            error = caught
        self.assertEqual(self.poll_failing("apply_list", error), alert.EXIT_CRASH)
        self.assertIn("RUN CRASHED", self.requests[0][1])
        self.assertIn("sudo esb rebuild", self.requests[0][1])

    def test_a_malformed_database_points_to_rebuild(self):
        error = sqlite3.DatabaseError("database disk image is malformed")
        error.sqlite_errorcode = sqlite3.SQLITE_CORRUPT
        self.assertEqual(self.poll_failing("apply_list", error), alert.EXIT_CRASH)
        self.assertIn("sudo esb rebuild", self.requests[0][1])

    def test_anything_else_is_a_crash_alert(self):
        code = self.poll_failing("apply_list", KeyError("i"))
        self.assertEqual(code, alert.EXIT_CRASH)
        self.assertEqual([p for p, _ in self.requests], ["/alert"])
        self.assertIn("RUN CRASHED", self.requests[0][1])
        self.assertIn("esb rebuild", self.requests[0][1])
        self.assertIn("rebuild again once it has one", self.requests[0][1])
        # A bug in the poll's own path replays cleanly and crashes again.
        self.assertIn("or the next run crashes", self.requests[0][1])


class TestTheDelay(PollTestCase):
    def poll_with_env(self, value):
        os.environ["ESB_POLL_DELAY_MS"] = value
        client = self.client_with("fault", "restored")
        code, _, err = quietly(run_poll, self.data_dir, client=client)
        return code, client, err

    def test_a_negative_delay_falls_back_to_the_default(self):
        with unittest.mock.patch("esb_outages.poll.time.sleep") as sleep:
            code, client, err = self.poll_with_env("-1")
        self.assertIn("0 or more", err)
        self.assertEqual(code, alert.EXIT_OK)
        self.assertEqual(len(client.detail_calls), 2)
        sleep.assert_called_with(DEFAULT_DELAY_MS / 1000.0)

    def test_a_delay_that_is_not_a_number_falls_back_to_the_default(self):
        with unittest.mock.patch("esb_outages.poll.time.sleep"):
            code, client, _ = self.poll_with_env("half a second")
        self.assertEqual(code, alert.EXIT_OK)
        self.assertEqual(len(client.detail_calls), 2)

    def test_the_flag_refuses_a_negative_delay(self):
        from esb_outages.__main__ import main

        err = io.StringIO()
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(err):
            main(["--data-dir", str(self.data_dir), "poll", "--delay-ms", "-1"])
        self.assertIn("invalid milliseconds value: '-1'", err.getvalue())


class TestLocking(PollTestCase):
    def test_second_run_backs_off_while_first_holds_the_lock(self):
        with poll_lock(self.data_dir) as acquired:
            self.assertTrue(acquired)
            client = self.client_with("fault")
            # Exits 0: an overlapping trigger is not a failure worth emailing about.
            self.assertEqual(self.poll(client), alert.EXIT_OK)
            self.assertEqual(client.list_calls, 0)
            # Not only polls hold it, so the message must not blame one.
            self.assertIn("the backup, or esb rebuild or compact", self.out)

    def test_a_lock_that_cannot_be_taken_is_not_a_quiet_skip(self):
        error = OSError(errno.ENOLCK, "No locks available")
        with (
            unittest.mock.patch("esb_outages.poll.fcntl.flock", side_effect=error),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(self.poll(self.client_with("fault")), alert.EXIT_STORAGE)

    def test_a_run_waits_out_a_brief_holder(self):
        # The backup, committing: a poll that met it used to lose its slot.
        held, release, acquired = threading.Event(), threading.Event(), []

        def backup():
            with poll_lock(self.data_dir) as got:
                acquired.append(got)
                held.set()
                release.wait(5)

        thread = threading.Thread(target=backup)
        thread.start()
        self.assertTrue(held.wait(5))
        self.assertEqual(acquired, [True])
        timer = threading.Timer(1, release.set)
        timer.start()
        client = self.client_with("fault")
        code, _, _ = quietly(run_poll, self.data_dir, client=client, delay_ms=0, lock_wait_s=10)
        timer.join()
        thread.join()
        self.assertEqual(code, alert.EXIT_OK)
        self.assertEqual(client.list_calls, 1)

    def test_lock_is_released_afterwards(self):
        with poll_lock(self.data_dir) as acquired:
            self.assertTrue(acquired)
        with poll_lock(self.data_dir) as acquired:
            self.assertTrue(acquired)


def storm(count=30):
    """`count` fault bodies with distinct ids, shaped like ESB's."""
    base = detail("fault")
    bodies = []
    for i in range(count):
        body = copy.deepcopy(base)
        body["outageId"] = str(3000000 + i)
        bodies.append(body)
    return bodies


def storm_client(bodies, budget):
    """A feed that sends the process SIGTERM during the last fetch in `budget`,
    as systemd would; the collector's handler is what must catch it, and the
    next fetch must never start."""

    class StormClient(FakeClient):
        def get_outage_detail(inner, outage_id):
            if len(inner.detail_calls) == budget - 1:
                os.kill(os.getpid(), signal.SIGTERM)
            return super().get_outage_detail(outage_id)

    return StormClient(list_body=make_list(*bodies), details={body["outageId"]: body for body in bodies})


class TestStorm(PollTestCase):
    """A storm lists more than one run can fetch. Simulated on 30 outages with
    a run stopped after ten, as the service timeout stops a real one."""

    LISTED, BUDGET = 30, 10

    def ranked(self, listed, fetched=()):
        """ids_needing_detail over `listed` bodies after `fetched` have detail."""
        from esb_outages.parse import normalize_detail

        with self.store() as store:
            store.apply_list("2026-09-06T10:00:00Z", make_list(*listed)["outageMessage"])
            for body in fetched:
                store.apply_detail("2026-09-06T10:00:01Z", normalize_detail(body))
            return store.ids_needing_detail([body["outageId"] for body in listed], now="2026-09-06T10:30:00Z")

    def test_never_fetched_outages_go_before_rechecks(self):
        first, second = storm(2)
        self.assertEqual(self.ranked([first, second], fetched=[first]), [second["outageId"], first["outageId"]])

    def test_the_purge_clock_outranks_a_live_outage_never_seen(self):
        """ESB purges a few hours after restoration and not before: a live
        outage never fetched keeps its place in the feed while it is out, one
        listed Restored does not, whether never captured or just flipped."""
        live_new, restored_new, flipped = storm(3)
        restored_new["outageType"] = "Restored"
        self.ranked([flipped], fetched=[flipped])
        flipped_now = dict(flipped, outageType="Restored")
        order = self.ranked([live_new, restored_new, flipped_now])
        self.assertEqual(order, [restored_new["outageId"], flipped["outageId"], live_new["outageId"]])

    def test_a_run_cut_short_records_itself_and_the_next_run_carries_on(self):
        bodies = storm(self.LISTED)
        fetched = []
        for _ in range(3):
            client = storm_client(bodies, self.BUDGET)
            self.assertEqual(self.poll(client), alert.EXIT_OK)
            fetched.append(set(client.detail_calls))
        # each run fetched only outages no earlier run had, and three runs
        # covered the whole list
        self.assertEqual([len(f) for f in fetched], [self.BUDGET] * 3)
        self.assertEqual(len(set().union(*fetched)), self.LISTED)
        with self.store() as store:
            statuses = [
                r["status"] for r in store.conn.execute("SELECT status FROM run ORDER BY started_at_utc, run_id")
            ]
            have = store.conn.execute("SELECT COUNT(*) FROM outage WHERE has_detail = 1").fetchone()[0]
        # every run still had re-checks queued behind the new ones when the
        # stop landed, and every outage was captured by the third
        self.assertEqual(statuses, ["cut_short"] * 3)
        self.assertEqual(have, self.LISTED)

    def test_the_stop_is_not_an_alarm(self):
        received = []
        url, server, thread = local_server(received)
        try:
            with unittest.mock.patch.dict(os.environ, {"ESB_ALERT_WEBHOOK": url}):
                self.assertEqual(self.poll(storm_client(storm(), self.BUDGET)), alert.EXIT_OK)
        finally:
            stop_server(server, thread)
        self.assertEqual(received, [])

    def test_a_run_stops_itself_at_its_budget(self):
        """The service timeout is a backstop and a failed unit; the run's own
        clock is what normally ends a storm run. A budget of nothing still
        fetches once, so progress is never zero."""
        bodies = storm(6)
        client = FakeClient(list_body=make_list(*bodies), details={body["outageId"]: body for body in bodies})
        self.assertEqual(
            quietly(run_poll, self.data_dir, client=client, delay_ms=0, budget_s=0)[0],
            alert.EXIT_OK,
        )
        self.assertEqual(len(client.detail_calls), 1)
        with self.store() as store:
            row = store.conn.execute("SELECT status, n_detail_fetched FROM run").fetchone()
        self.assertEqual((row["status"], row["n_detail_fetched"]), ("cut_short", 1))

    def test_each_detail_is_committed_as_it_lands(self):
        """A run killed outright, with no handler to close it out, must still
        leave the database knowing what it fetched. Checked from a second
        connection during the run, which sees only committed rows."""
        bodies = storm(6)
        db = self.data_dir / "esb.db"
        seen = []

        class Peeking(FakeClient):
            def get_outage_detail(inner, outage_id):
                other = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
                seen.append(other.execute("SELECT COUNT(*) FROM outage WHERE has_detail = 1").fetchone()[0])
                other.close()
                return super().get_outage_detail(outage_id)

        self.poll(Peeking(list_body=make_list(*bodies), details={body["outageId"]: body for body in bodies}))
        self.assertEqual(seen, list(range(6)))

    def test_the_handler_is_gone_after_the_run(self):
        self.poll(self.client_with("fault"))
        self.assertEqual(signal.getsignal(signal.SIGTERM), signal.SIG_DFL)


class TestEmptyFeed(PollTestCase):
    """An empty list passes every other check, so only a run of them can say
    that collection has stopped."""

    def setUp(self):
        super().setUp()
        self.now = datetime(2026, 9, 6, tzinfo=UTC)

    def poll(self, client):
        # Each run gets its own half hour: the streak is read in start order.
        self.now += timedelta(minutes=30)
        stamp = self.now.strftime("%Y-%m-%dT%H:%M:%SZ")
        with unittest.mock.patch("esb_outages.poll.utc_now_iso", return_value=stamp):
            return super().poll(client)

    def poll_empty(self, times):
        return [self.poll(FakeClient(list_body=make_list())) for _ in range(times)]

    def test_the_sixth_empty_run_alerts_and_no_earlier_one_does(self):
        *before, last = self.poll_empty(EMPTY_RUNS_BEFORE_ALERT)
        self.assertEqual(set(before), {alert.EXIT_OK})
        self.assertEqual(last, alert.EXIT_EMPTY_FEED)
        self.assertIn(f"The last {EMPTY_RUNS_BEFORE_ALERT} runs", self.err)
        with self.store() as store:
            row = store.conn.execute("SELECT status, exit_code FROM run ORDER BY started_at_utc DESC").fetchone()
        self.assertEqual(tuple(row), ("empty_feed", alert.EXIT_EMPTY_FEED))

    def test_it_repeats_once_a_day_not_every_run(self):
        self.poll_empty(EMPTY_RUNS_BEFORE_ALERT)
        *quiet, repeat = self.poll_empty(EMPTY_RUNS_BETWEEN_ALERTS)
        self.assertEqual(set(quiet), {alert.EXIT_OK})
        self.assertEqual(repeat, alert.EXIT_EMPTY_FEED)

    def test_a_run_that_lists_an_outage_starts_the_count_again(self):
        self.poll_empty(EMPTY_RUNS_BEFORE_ALERT - 1)
        self.poll(self.client_with("fault"))
        codes = self.poll_empty(EMPTY_RUNS_BEFORE_ALERT)
        self.assertEqual(codes.index(alert.EXIT_EMPTY_FEED), EMPTY_RUNS_BEFORE_ALERT - 1)

    def test_an_unreachable_run_neither_counts_nor_resets(self):
        self.poll_empty(EMPTY_RUNS_BEFORE_ALERT - 1)
        self.assertEqual(self.poll(FakeClient(list_error=TransientError("refused"))), alert.EXIT_UNREACHABLE)
        self.assertEqual(self.poll_empty(1), [alert.EXIT_EMPTY_FEED])

    def test_a_drifted_list_neither_counts_nor_resets(self):
        self.poll_empty(EMPTY_RUNS_BEFORE_ALERT - 1)
        for _ in range(EMPTY_RUNS_BEFORE_ALERT):
            self.assertEqual(self.poll(FakeClient(list_body={})), alert.EXIT_SCHEMA_DRIFT)
        self.assertEqual(self.poll_empty(1), [alert.EXIT_EMPTY_FEED])
        self.assertIn(f"The last {EMPTY_RUNS_BEFORE_ALERT} runs", self.err)

    def test_a_crashed_run_restored_by_a_rebuild_does_not_skip_the_alarm(self):
        self.poll_empty(EMPTY_RUNS_BEFORE_ALERT - 1)
        with unittest.mock.patch.object(Store, "finish_run", side_effect=RuntimeError("boom")):
            self.assertEqual(self.poll_empty(1), [alert.EXIT_CRASH])
        with self.store() as store:
            store.rebuild()
        self.assertEqual(self.poll_empty(1), [alert.EXIT_EMPTY_FEED])

    def test_the_count_survives_a_rebuild(self):
        self.poll_empty(EMPTY_RUNS_BEFORE_ALERT - 1)
        with self.store() as store:
            store.rebuild()
        self.assertEqual(self.poll_empty(1), [alert.EXIT_EMPTY_FEED])


class TestWebhookAlerting(unittest.TestCase):
    """The webhook is the alerting channel; failures must reach it."""

    def setUp(self):
        self.received = []
        self.url, self.server, self.thread = local_server(self.received)

    def tearDown(self):
        stop_server(self.server, self.thread)

    def test_failure_is_pushed_to_the_webhook(self):
        with unittest.mock.patch.dict(os.environ, {"ESB_ALERT_WEBHOOK": self.url}):
            _, _, err = quietly(alert.fail, alert.auth_banner("abc...xyz"), alert.EXIT_AUTH)
        self.assertIn("SUBSCRIPTION KEY REJECTED", err)
        self.assertEqual(len(self.received), 1)
        self.assertIn("SUBSCRIPTION KEY REJECTED", self.received[0][1])

    def test_ntfy_gets_the_banner_as_the_body_with_a_title(self):
        seen = []
        url, server, thread = local_server([], seen)
        try:
            with unittest.mock.patch.dict(os.environ, {"ESB_ALERT_WEBHOOK": url + "/ntfy"}):
                self.assertTrue(alert.notify("the banner"))
        finally:
            stop_server(server, thread)
        [(method, _, headers, body)] = seen
        self.assertEqual((method, body), ("POST", "the banner"))
        self.assertEqual(headers["Title"], "ESB poller failure")

    def test_any_other_webhook_gets_json(self):
        seen = []
        url, server, thread = local_server([], seen)
        try:
            with unittest.mock.patch.dict(os.environ, {"ESB_ALERT_WEBHOOK": url}):
                self.assertTrue(alert.notify("the banner"))
        finally:
            stop_server(server, thread)
        [(method, _, headers, body)] = seen
        self.assertEqual(method, "POST")
        self.assertEqual(headers["Content-Type"], "application/json")
        self.assertEqual(json.loads(body), {"content": "the banner", "text": "the banner"})

    def test_a_long_alert_fits_discord(self):
        with unittest.mock.patch.dict(os.environ, {"ESB_ALERT_WEBHOOK": self.url}):
            self.assertTrue(alert.notify("x" * 10_000))
        content = json.loads(self.received[0][1])["content"]
        self.assertLessEqual(len(content), 2000)
        self.assertTrue(content.endswith("the full text is in the journal]"))

    def test_notify_reports_delivery(self):
        with unittest.mock.patch.dict(os.environ, {"ESB_ALERT_WEBHOOK": self.url}):
            self.assertTrue(alert.notify("hello"))

    def test_notify_is_a_no_op_when_unconfigured(self):
        with unittest.mock.patch.dict(os.environ, {}, clear=True):
            self.assertFalse(alert.notify("hello"))

    def test_unreachable_webhook_does_not_raise(self):
        # Alerting must never be able to break the run it is reporting on.
        with unittest.mock.patch.dict(os.environ, {"ESB_ALERT_WEBHOOK": "http://127.0.0.1:9/dead"}):
            delivered, _, err = quietly(alert.notify, "hello")
        self.assertFalse(delivered)
        self.assertIn("alert webhook failed", err)

    def test_a_url_missing_its_scheme_does_not_raise(self):
        with unittest.mock.patch.dict(os.environ, {"ESB_ALERT_WEBHOOK": "ntfy.sh/topic"}):
            code, _, err = quietly(alert.fail, "drift", alert.EXIT_SCHEMA_DRIFT)
        self.assertEqual(code, alert.EXIT_SCHEMA_DRIFT)
        self.assertIn("check the URL's form", err)

    def test_a_failed_delivery_does_not_print_the_url(self):
        for url in (
            "hc-ping.com/0f3c9a1e-secret",
            # a stray space: http.client quotes the path alone
            "http://127.0.0.1:9/0f3c9a1e-secret x",
            "http://127.0.0.1:9/0f3c9a1e-secret",
        ):
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                self.assertFalse(alert._deliver("heartbeat ping", url))
            self.assertIn("heartbeat ping failed: ", err.getvalue())
            self.assertNotIn("secret", err.getvalue(), url)

    def test_a_reason_given_as_text_is_named_by_its_error(self):
        error = urllib.error.URLError("unknown url type: secret")
        self.assertEqual(alert._describe(error), "URLError")


class TestHeartbeat(PollTestCase):
    """The ping a dead-man's monitor waits for: sent whenever a run reached
    the feed, and never when it did not. The ping is synchronous, so what
    the server saw is final the moment poll() returns."""

    def setUp(self):
        super().setUp()
        self.pings = []
        self.url, self.server, self.thread = local_server(self.pings)
        os.environ["ESB_HEARTBEAT_URL"] = self.url

    def tearDown(self):
        stop_server(self.server, self.thread)
        super().tearDown()

    def paths(self):
        return [path for path, _ in self.pings]

    def test_a_clean_run_pings(self):
        self.assertEqual(self.poll(self.client_with("fault")), alert.EXIT_OK)
        self.assertEqual(self.paths(), ["/hook"])

    def test_a_drifted_run_still_pings(self):
        # the list is on disk and the webhook carries the drift; silence would
        # raise a second alarm for a collector that is running
        body = dict(detail("fault"))
        body["brandNewField"] = "surprise"
        client = FakeClient(list_body=make_list(detail("fault")), details={body["outageId"]: body})
        self.assertEqual(self.poll(client), alert.EXIT_SCHEMA_DRIFT)
        self.assertEqual(self.paths(), ["/hook"])

    def test_a_mistyped_webhook_does_not_cost_the_ping(self):
        os.environ["ESB_ALERT_WEBHOOK"] = "ntfy.sh/topic"
        body = dict(detail("fault"))
        body["brandNewField"] = "surprise"
        client = FakeClient(list_body=make_list(detail("fault")), details={body["outageId"]: body})
        self.assertEqual(self.poll(client), alert.EXIT_SCHEMA_DRIFT)
        self.assertEqual(self.paths(), ["/hook"])

    def test_a_run_cut_short_still_pings(self):
        # a storm that outruns every run must not read as a stopped collector
        self.assertEqual(self.poll(storm_client(storm(), TestStorm.BUDGET)), alert.EXIT_OK)
        self.assertEqual(self.paths(), ["/hook"])

    def test_a_partial_run_still_pings(self):
        kinds = ["fault", "planned", "restored"]
        client = FakeClient(
            list_body=make_list(*[detail(k) for k in kinds]),
            detail_errors={detail(k)["outageId"]: TransientError("503") for k in kinds},
        )
        self.assertEqual(self.poll(client), alert.EXIT_PARTIAL)
        self.assertEqual(self.paths(), ["/hook"])

    def test_an_empty_feed_alert_still_pings(self):
        with unittest.mock.patch("esb_outages.poll.EMPTY_RUNS_BEFORE_ALERT", 1):
            self.assertEqual(self.poll(FakeClient(list_body=make_list())), alert.EXIT_EMPTY_FEED)
        self.assertEqual(self.paths(), ["/hook"])

    def test_the_ping_is_a_get(self):
        seen = []
        url, server, thread = local_server([], seen)
        try:
            os.environ["ESB_HEARTBEAT_URL"] = url
            self.assertTrue(alert.heartbeat())
        finally:
            stop_server(server, thread)
        self.assertEqual([method for method, *_ in seen], ["GET"])

    def test_a_rejected_key_does_not_ping(self):
        self.poll(FakeClient(list_error=AuthError("401 rejected")))
        self.assertEqual(self.paths(), [])

    def test_an_unreachable_feed_does_not_ping(self):
        self.poll(FakeClient(list_error=TransientError("connection refused")))
        self.assertEqual(self.paths(), [])

    def test_a_key_rejected_mid_run_does_not_ping(self):
        dying = detail("fault")["outageId"]
        client = FakeClient(list_body=make_list(detail("fault")), detail_errors={dying: AuthError("401")})
        self.assertEqual(self.poll(client), alert.EXIT_AUTH)
        self.assertEqual(self.paths(), [])

    def test_an_unwritable_directory_does_not_ping(self):
        with unittest.mock.patch("esb_outages.poll.check_writable", return_value="read-only"):
            self.assertEqual(self.poll(self.client_with("fault")), alert.EXIT_STORAGE)
        self.assertEqual(self.paths(), [])

    def test_a_skipped_trigger_does_not_ping(self):
        with poll_lock(self.data_dir) as acquired:
            self.assertTrue(acquired)
            self.poll(self.client_with("fault"))
        self.assertEqual(self.paths(), [])

    def test_unconfigured_is_a_no_op(self):
        del os.environ["ESB_HEARTBEAT_URL"]
        self.assertFalse(alert.heartbeat())
        self.assertEqual(self.poll(self.client_with("fault")), alert.EXIT_OK)
        self.assertEqual(self.paths(), [])

    def test_a_dead_monitor_does_not_change_the_exit_code(self):
        os.environ["ESB_HEARTBEAT_URL"] = "http://127.0.0.1:9/dead"
        sent, _, err = quietly(alert.heartbeat)
        self.assertFalse(sent)
        self.assertIn("heartbeat ping failed", err)
        self.assertEqual(self.poll(self.client_with("fault")), alert.EXIT_OK)


class TestBanners(unittest.TestCase):
    def test_the_storage_fix_names_the_directory_in_use(self):
        text = alert.storage_banner(Path("/data"), "full")
        self.assertIn("chown -R esb:esb /data\n", text)
        self.assertNotIn("/var/lib", text)

    def test_the_unreachable_banner_does_not_promise_an_hourly_run(self):
        self.assertNotIn("hourly", alert.unreachable_banner("timeout"))


class TestTheBackstop(unittest.TestCase):
    systemd = REPO / "scripts" / "systemd"

    def setting(self, unit, name):
        [value] = re.findall(rf"^{name}=(\d+)$", (self.systemd / unit).read_text(), re.M)
        return int(value)

    def test_the_slowest_end_of_a_run_is_before_systemd_stops_it(self):
        # A request can time out connecting to two addresses, then reading.
        def request(timeout):
            return 3 * timeout

        attempts = esb_client.DEFAULT_RETRIES
        backoff = sum(max(2**count + 1, esb_client.MAX_RETRY_AFTER_S) for count in range(attempts - 1))
        fetch = attempts * request(esb_client.DEFAULT_TIMEOUT) + backoff
        webhook_then_ping = 2 * request(alert.DELIVERY_TIMEOUT_S)
        backstop = self.setting("esb-outages.service", "TimeoutStartSec")
        self.assertLessEqual(RUN_BUDGET_S + fetch + webhook_then_ping, backstop)

    def test_a_stopped_run_is_over_before_the_next_trigger(self):
        timer = (self.systemd / "esb-outages.timer").read_text()
        self.assertIn("OnCalendar=*:0/30", timer)
        jitter = self.setting("esb-outages.timer", "RandomizedDelaySec")
        backstop = self.setting("esb-outages.service", "TimeoutStartSec")
        self.assertLessEqual(jitter + backstop, 30 * 60)


class TestTestAlert(PollTestCase):
    """`esb test-alert` is the proof both channels work, so each outcome must
    say what it found."""

    def setUp(self):
        super().setUp()
        self.requests = []
        self.url, self.server, self.thread = local_server(self.requests)

    def tearDown(self):
        stop_server(self.server, self.thread)
        super().tearDown()

    def run_it(self, **env):
        from esb_outages.__main__ import main

        os.environ.update(env)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(["--data-dir", str(self.data_dir), "test-alert"])
        return code, err.getvalue()

    def test_no_webhook_is_a_failure(self):
        code, err = self.run_it()
        self.assertEqual(code, 1)
        self.assertIn("ESB_ALERT_WEBHOOK is not set", err)
        self.assertEqual(self.requests, [])

    def test_a_webhook_that_cannot_be_reached_is_a_failure(self):
        code, err = self.run_it(ESB_ALERT_WEBHOOK="http://127.0.0.1:9/dead")
        self.assertEqual(code, 1)
        self.assertIn("alert delivery FAILED", err)

    def test_no_heartbeat_passes_with_a_warning(self):
        code, err = self.run_it(ESB_ALERT_WEBHOOK=self.url)
        self.assertEqual(code, alert.EXIT_OK)
        self.assertIn("ESB_HEARTBEAT_URL is not set", err)
        self.assertEqual(len(self.requests), 1)

    def test_a_heartbeat_that_cannot_be_reached_is_a_failure(self):
        code, err = self.run_it(ESB_ALERT_WEBHOOK=self.url, ESB_HEARTBEAT_URL="http://127.0.0.1:9/dead")
        self.assertEqual(code, 1)
        self.assertIn("heartbeat delivery FAILED", err)

    def test_both_delivered(self):
        code, _ = self.run_it(ESB_ALERT_WEBHOOK=self.url, ESB_HEARTBEAT_URL=self.url)
        self.assertEqual(code, alert.EXIT_OK)
        self.assertEqual(len(self.requests), 2)
        self.assertIn("TEST ALERT", self.requests[0][1])


class TestCheck(unittest.TestCase):
    def check(self, client):
        return quietly(run_check, client)[0]

    def test_ok(self):
        ok = FakeClient(list_body=make_list(detail("fault")))
        self.assertEqual(self.check(ok), alert.EXIT_OK)

    def test_bad_key(self):
        self.assertEqual(self.check(FakeClient(list_error=AuthError("401"))), alert.EXIT_AUTH)

    def test_unreachable(self):
        self.assertEqual(self.check(FakeClient(list_error=ApiError("418 teapot"))), alert.EXIT_UNREACHABLE)

    def test_drift(self):
        self.assertEqual(self.check(FakeClient(list_body={"nope": []})), alert.EXIT_SCHEMA_DRIFT)


if __name__ == "__main__":
    unittest.main()
