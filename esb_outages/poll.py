"""One collection run.

Ordering here is deliberate: the list response is written to the raw log before
any detail fetching begins, so a crash, a NAS reboot, or an OOM kill halfway
through still leaves a durable record of which outages existed at that moment.
"""

from __future__ import annotations

import contextlib
import fcntl
import os
import signal
import sqlite3
import sys
import time
import traceback
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from . import alert
from .client import ApiError, AuthError, EsbClient, NotFound, TransientError
from .parse import check_detail_schema, check_list_schema, normalize_detail
from .store import Store, utc_now_iso

# Half a second is courtesy, not a limit ESB states.
DEFAULT_DELAY_MS = 500

# About 2,550 details at the pace above; the gap to the unit's TimeoutStartSec
# is set in notes/storms.md and held by tests/test_poll.py::TestTheBackstop.
RUN_BUDGET_S = 22 * 60

# The backup holds the lock for seconds while it commits; a poll holds it for
# its whole run. Waiting this long tells the two apart, rather than skipping a
# poll every time a backup slot meets a trigger.
LOCK_WAIT_S = 120

# A failed detail fetch is not lost data: the outage stays in the list for the
# whole retention window and is not marked final, so every run until ESB purges
# it retries it. Only a broad failure is worth an email, so both a proportion
# and an absolute floor must be exceeded.
PARTIAL_FAILURE_THRESHOLD = 0.25
PARTIAL_FAILURE_MIN = 3

# Three hours of empty lists at the 30-minute interval, then a reminder a day.
EMPTY_RUNS_BEFORE_ALERT = 6
EMPTY_RUNS_BETWEEN_ALERTS = 48
EMPTY_FEED_STATUS = "empty_feed"
PARTIAL_STATUS = "partial"
SCHEMA_DRIFT_STATUS = "schema_drift"


@contextlib.contextmanager
def poll_lock(data_dir: Path, wait_s: float = 0):
    """Exclusive lock so two runs can never interleave writes.

    A manual run can overlap the timer's, and a storm run can outlast the 30
    minutes to the next trigger if it ever misses its budget. Overlapping runs
    would corrupt neither file irrecoverably, but they would duplicate work and
    confuse change history. The backup holds it too, for seconds.
    """
    data_dir.mkdir(parents=True, exist_ok=True)
    lock_path = data_dir / ".poll.lock"
    handle = lock_path.open("w")
    deadline = time.monotonic() + wait_s
    try:
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            # Only this means held; any other error must not read as a quiet skip.
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    yield False
                    return
                time.sleep(0.5)
        yield True
    finally:
        handle.close()


def check_writable(data_dir: Path) -> str | None:
    """Return a human explanation if the data directory is unusable, else None.

    Checked explicitly so a full disk or a wrong owner surfaces as a legible
    alert naming the directory, rather than as a bare PermissionError traceback.
    """
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return f"cannot create {data_dir}: {exc}"
    probe = data_dir / ".write-test"
    try:
        probe.touch()
        # An overlapping run shares the name and may have removed it already.
        probe.unlink(missing_ok=True)
    except OSError as exc:
        return f"cannot write inside {data_dir}: {exc}"
    return None


def milliseconds(value: str) -> int:
    """The poll delay, from --delay-ms or ESB_POLL_DELAY_MS."""
    delay = int(value)
    if delay < 0:
        # time.sleep raises on a negative pause, after the first detail.
        raise ValueError(f"{value} is negative")
    return delay


def _env_delay_ms() -> int:
    raw = os.environ.get("ESB_POLL_DELAY_MS")
    if raw is None:
        return DEFAULT_DELAY_MS
    try:
        return milliseconds(raw)
    except ValueError:
        print(
            f"warning: ESB_POLL_DELAY_MS={raw!r} is not a whole number of "
            f"milliseconds, 0 or more; using {DEFAULT_DELAY_MS}",
            file=sys.stderr,
        )
        return DEFAULT_DELAY_MS


# The SQLite errors a disk or its permissions cause. Anything else, such as a
# column an older esb.db lacks or a malformed file, is a crash: df and chown
# will not fix it.
_STORAGE_ERRORS = {
    sqlite3.SQLITE_FULL,
    sqlite3.SQLITE_IOERR,
    sqlite3.SQLITE_CANTOPEN,
    sqlite3.SQLITE_READONLY,
}


def _is_storage(exc: Exception) -> bool:
    if isinstance(exc, OSError):
        return True
    if isinstance(exc, sqlite3.Error):
        return (getattr(exc, "sqlite_errorcode", 0) & 0xFF) in _STORAGE_ERRORS
    return False


def run_poll(
    data_dir,
    client: EsbClient | None = None,
    delay_ms: int | None = None,
    budget_s: float = RUN_BUDGET_S,
    lock_wait_s: float = LOCK_WAIT_S,
) -> int:
    # From the start, so a wait for the lock comes out of the budget.
    deadline = time.monotonic() + budget_s
    data_dir = Path(data_dir)
    client = client or EsbClient()
    if delay_ms is None:
        delay_ms = _env_delay_ms()

    problem = check_writable(data_dir)
    if problem:
        return alert.fail(alert.storage_banner(data_dir, problem), alert.EXIT_STORAGE)

    try:
        with poll_lock(data_dir, lock_wait_s) as acquired:
            if not acquired:
                print(
                    f"the lock has been held for {lock_wait_s:.0f}s (by a poll, the "
                    "backup, or esb rebuild or compact); skipping this trigger"
                )
                return alert.EXIT_OK
            code = _run(data_dir, client, delay_ms, deadline)
    # The probe above passes on a full disk, which still has inodes for an
    # empty file; the first real write is what fails.
    except Exception as exc:
        traceback.print_exc()
        if _is_storage(exc):
            return alert.fail(alert.storage_banner(data_dir, str(exc)), alert.EXIT_STORAGE)
        return alert.fail(alert.crash_banner(exc), alert.EXIT_CRASH)
    # Sent for every run that reached the feed, not only a clean one: schema
    # drift and partial detail loss still leave the list on disk, and the
    # webhook already carries them. Silence means collection has stopped.
    if code not in (alert.EXIT_AUTH, alert.EXIT_UNREACHABLE):
        alert.heartbeat()
    return code


@contextlib.contextmanager
def _stop_on_sigterm():
    """Yield a list that gains an entry when SIGTERM arrives.

    The backstop behind RUN_BUDGET_S: systemd sends it if a run outlives
    TimeoutStartSec anyway. Left to Python's default the process dies
    mid-transaction, with no run record, no heartbeat, and the database
    forgetting what was fetched. Handled, the loop stops and the run closes
    itself out.
    """
    stop: list[int] = []
    try:
        previous = signal.signal(signal.SIGTERM, lambda signum, frame: stop.append(signum))
    except ValueError:  # not the main thread; nothing to catch there
        yield stop
        return
    try:
        yield stop
    finally:
        signal.signal(signal.SIGTERM, previous)


def _run(data_dir: Path, client: EsbClient, delay_ms: int, deadline: float) -> int:
    with _stop_on_sigterm() as stop, Store(data_dir) as store:
        return _collect(store, client, delay_ms, stop, deadline)


def _empty_alarm_due(earlier_statuses: list[str | None]) -> bool:
    """Whether an empty run should alert, given the statuses of the empty runs before it, newest first."""
    if len(earlier_statuses) + 1 < EMPTY_RUNS_BEFORE_ALERT:
        return False
    # Not a test for the sixth run exactly: a rebuild can add a run that
    # crashed, which would carry the count past it.
    return EMPTY_FEED_STATUS not in earlier_statuses[: EMPTY_RUNS_BETWEEN_ALERTS - 1]


def _run_status(partial, drift, unstarted_fetches, empty_alarm):
    if partial:
        status, code = PARTIAL_STATUS, alert.EXIT_PARTIAL
    elif drift:
        status, code = SCHEMA_DRIFT_STATUS, alert.EXIT_SCHEMA_DRIFT
    elif unstarted_fetches:
        # Told to stop with work undone. Not an alarm: the list is on disk,
        # what was fetched is committed, and the next run takes the rest first.
        status, code = "cut_short", alert.EXIT_OK
    elif empty_alarm:
        status, code = EMPTY_FEED_STATUS, alert.EXIT_EMPTY_FEED
    else:
        status, code = "ok", alert.EXIT_OK
    return status, code


def _record_failed_list(
    store: Store, run_id: str, started_at: str, *, list_status: int, status: str, exit_code: int, error: Exception
) -> None:
    """Log and record a run that ended at the list."""
    store.write_run_raw(run_id, started_at, list_status, None, status=status)
    store.finish_run(
        run_id=run_id,
        started_at_utc=started_at,
        finished_at_utc=utc_now_iso(),
        status=status,
        exit_code=exit_code,
        n_errors=1,
        error_summary=str(error),
    )


@dataclass
class _StartedRun:
    id: str
    started_at: str
    n_listed: int
    n_skipped: int
    n_todo: int


@dataclass
class _DetailTally:
    fetched: int = 0
    purged: int = 0
    begun: int = 0  # every fetch started: purged, failed and the rejected one too
    errors: list[str] = field(default_factory=list)
    auth_error: AuthError | None = None


def _fetch_details(
    store: Store,
    client: EsbClient,
    run_id: str,
    todo: list[str],
    drift: list[str],
    *,
    delay_ms: int,
    stop: list,
    deadline: float,
) -> _DetailTally:
    """Fetch each outage's detail in turn until done, stopped or out of time.

    Schema drift in the bodies is appended to `drift`. A rejected key ends the
    loop at once and comes back as `auth_error`, for the caller to record.
    """
    tally = _DetailTally()
    for index, outage_id in enumerate(todo):
        if index:
            time.sleep(delay_ms / 1000.0)
        # Checked after the sleep: a SIGTERM that lands during it resumes the
        # sleep, and must not start one more fetch. The first fetch always
        # runs, so a tiny budget still makes progress.
        if stop or (index and time.monotonic() >= deadline):
            break
        tally.begun += 1
        observed_at = utc_now_iso()
        try:
            body = client.get_outage_detail(outage_id)
        except NotFound:
            # Normal: purged between the list call and this one. The stub row
            # from apply_list keeps its ID and coordinates.
            store.write_observation_raw(run_id, observed_at, outage_id, 404, None)
            tally.purged += 1
            continue
        except AuthError as exc:
            # The key died mid-run. Stop immediately rather than burning
            # through hundreds of guaranteed-failing requests.
            tally.auth_error = exc
            return tally
        except (TransientError, ApiError) as exc:
            # Logged with status 0 so a rebuild can still account for the
            # attempt rather than showing a run that quietly fetched less.
            store.write_observation_raw(run_id, observed_at, outage_id, 0, None)
            tally.errors.append(f"{outage_id}: {exc}")
            continue

        store.write_observation_raw(run_id, observed_at, outage_id, 200, body)
        drift.extend(f"outage {outage_id}: {p}" for p in check_detail_schema(body))
        if not isinstance(body, dict):
            continue
        store.apply_detail(observed_at, normalize_detail(body))
        # Committed per detail so a run killed outright still leaves the
        # database knowing what it fetched; the next run then carries on
        # rather than starting the same list over.
        store.conn.commit()
        tally.fetched += 1
    return tally


def _collect(store: Store, client: EsbClient, delay_ms: int, stop: list, deadline: float) -> int:
    started_at = utc_now_iso()
    # Timestamps are only second-resolution, so they cannot identify a run on
    # their own; rebuild groups observations by run_id and needs it unique.
    run_id = f"{started_at}-{uuid.uuid4().hex[:8]}"

    # --- list -------------------------------------------------------------
    try:
        list_body = client.get_outage_list()
    except AuthError as error:
        _record_failed_list(
            store, run_id, started_at, list_status=401, status="auth_error", exit_code=alert.EXIT_AUTH, error=error
        )
        return alert.fail(alert.auth_banner(client.masked_key, str(error)), alert.EXIT_AUTH)
    except (TransientError, ApiError, NotFound) as error:
        _record_failed_list(
            store,
            run_id,
            started_at,
            list_status=0,
            status="unreachable",
            exit_code=alert.EXIT_UNREACHABLE,
            error=error,
        )
        return alert.fail(alert.unreachable_banner(str(error)), alert.EXIT_UNREACHABLE)

    # Durability point: the list is on disk before anything else happens.
    store.write_run_raw(run_id, started_at, 200, list_body)

    drift = check_list_schema(list_body)
    items = (list_body.get("outageMessage") if isinstance(list_body, dict) else None) or []
    if not isinstance(items, list):
        items = []

    store.apply_list(started_at, items)
    store.conn.commit()
    listed_ids = [str(i.get("i")) for i in items if isinstance(i, dict)]
    todo = store.ids_needing_detail(listed_ids, now=started_at)
    skipped = len(listed_ids) - len(todo)

    # --- details ----------------------------------------------------------
    tally = _fetch_details(store, client, run_id, todo, drift, delay_ms=delay_ms, stop=stop, deadline=deadline)
    run = _StartedRun(run_id, started_at, len(listed_ids), skipped, len(todo))
    return _record_outcome(store, client, run, tally, drift)


def _record_rejected_key(store: Store, client: EsbClient, run: _StartedRun, tally: _DetailTally) -> int:
    """The key died mid-run: recorded with the errors before it, and no more fetches."""
    store.finish_run(
        run_id=run.id,
        started_at_utc=run.started_at,
        finished_at_utc=utc_now_iso(),
        status="auth_error",
        exit_code=alert.EXIT_AUTH,
        n_listed=run.n_listed,
        n_detail_fetched=tally.fetched,
        n_detail_skipped=run.n_skipped,
        n_errors=len(tally.errors) + 1,
        error_summary="; ".join(tally.errors[:9] + [str(tally.auth_error)]),
    )
    return alert.fail(alert.auth_banner(client.masked_key, str(tally.auth_error)), alert.EXIT_AUTH)


def _record_outcome(store: Store, client: EsbClient, run: _StartedRun, tally: _DetailTally, drift: list[str]) -> int:
    """Record how the run went, print its summary and return its exit code."""
    if tally.auth_error is not None:
        return _record_rejected_key(store, client, run, tally)

    fetched, purged, errors = tally.fetched, tally.purged, tally.errors
    attempted = tally.begun - purged
    failed = len(errors)
    unstarted_fetches = run.n_todo - tally.begun
    partial = attempted > 0 and failed >= PARTIAL_FAILURE_MIN and failed / attempted > PARTIAL_FAILURE_THRESHOLD

    listed_nothing = run.n_listed == 0
    earlier_empty_statuses = store.empty_run_statuses() if listed_nothing else []
    empty_alarm = listed_nothing and _empty_alarm_due(earlier_empty_statuses)
    status, code = _run_status(partial, drift, unstarted_fetches, empty_alarm)

    store.finish_run(
        run_id=run.id,
        started_at_utc=run.started_at,
        finished_at_utc=utc_now_iso(),
        status=status,
        exit_code=code,
        n_listed=run.n_listed,
        n_detail_fetched=fetched,
        n_detail_skipped=run.n_skipped,
        n_errors=failed,
        error_summary="; ".join(errors[:10]) or None,
    )
    store.conn.commit()

    print(
        f"run {run.started_at}: {run.n_listed} listed, {fetched} fetched, "
        f"{run.n_skipped} cached, {purged} purged, {failed} failed"
        + (f", cut short with {unstarted_fetches} left for the next run" if unstarted_fetches else "")
    )

    if status == PARTIAL_STATUS:
        return alert.fail(alert.partial_banner(failed, attempted, errors), code)
    if status == SCHEMA_DRIFT_STATUS:
        # Deduplicated: one changed field would otherwise report once per outage.
        unique = sorted({d.split(": ", 1)[-1] for d in drift})
        return alert.fail(alert.schema_banner(unique), code)
    if status == EMPTY_FEED_STATUS:
        return alert.fail(alert.empty_feed_banner(len(earlier_empty_statuses) + 1), code)
    return code


def run_check(client: EsbClient | None = None) -> int:
    """Validate connectivity and the API key without writing anything.

    Safe to run at any time, including while a poll is in progress, since it
    takes no lock and touches no files.
    """
    client = client or EsbClient()
    try:
        body = client.get_outage_list()
    except AuthError as exc:
        return alert.fail(alert.auth_banner(client.masked_key, str(exc)), alert.EXIT_AUTH)
    except (TransientError, ApiError, NotFound) as exc:
        return alert.fail(alert.unreachable_banner(str(exc)), alert.EXIT_UNREACHABLE)

    problems = check_list_schema(body)
    if problems:
        return alert.fail(alert.schema_banner(problems), alert.EXIT_SCHEMA_DRIFT)

    count = len(body.get("outageMessage") or [])
    print(f"ok: key {client.masked_key} accepted, {count} outages currently listed")
    return alert.EXIT_OK
