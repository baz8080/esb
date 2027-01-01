"""Unit tests for the site's arithmetic, on synthetic outages.

These build a database the same way a real run does - through Store.apply_* -
so the timeline reconstruction is exercised against the change log the collector
actually writes rather than against a hand-made fixture.
"""

from __future__ import annotations

import math
import tempfile
import unittest
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from esb_outages.parse import normalize_detail
from esb_outages.store import Store
from esb_site import model, render

NOW = datetime(2026, 8, 20, 0, 0, 0, tzinfo=UTC)


def iso(moment):
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def detail(outage_id, **over):
    """A detail body shaped exactly like ESB's, in Dublin local time."""
    body = {
        "outageId": outage_id,
        "outageType": "Fault",
        "point": {"c": "53.36858,-6.27098"},  # Glasnevin, Dublin
        "location": "Glasnevin",
        "plannerGroup": "Dublin Central",
        "numCustAffected": 100,
        "startTime": "10/08/2026 09:00",
        "estRestoreTime": "10/08/2026 13:00",
        "statusMessage": "",
        "restoreTime": "",
        "plannedOutageReason": "",
    }
    body.update(over)
    return body


class SiteModelCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.store = Store(self.dir).open()
        self.addCleanup(self._tmp.cleanup)
        self.addCleanup(self.store.close)

    def observe(self, body, at):
        """Apply one list+detail observation, as a poll run would."""
        item = {"i": body["outageId"], "t": body["outageType"], "p": body["point"]}
        self.store.apply_list(iso(at), [item])
        self.store.apply_detail(iso(at), normalize_detail(body))

    def poll(self, at, n_listed=0):
        """Record a run that reached the feed, which is what sets the horizon."""
        self.store.record_run(run_id=iso(at), started_at_utc=iso(at), status="ok", n_listed=n_listed)

    def load(self, now=NOW):
        self.store.conn.commit()
        index = model.SmallAreaIndex.load()
        outages, unplaced, until = model.load_outages(self.store.db_path, index, now)
        # Where the collected data stops, as distinct from the clock. Kept on
        # the case so the county-month tests can measure the same window the
        # site does.
        self.until = until
        return outages, unplaced, index


class TestGrade(unittest.TestCase):
    def test_a_is_esbs_own_published_aim(self):
        """95% inside 4 hours, from the CRU-approved Customer Charter."""
        self.assertEqual(model.CHARTER_TARGET_SHARE, 95.0)
        self.assertEqual(model.CHARTER_TARGET_HOURS, 4.0)
        self.assertEqual(model.grade(95.0), "A")
        self.assertEqual(model.grade(94.9), "B")

    def test_bands(self):
        self.assertEqual(model.grade(100.0), "A")
        self.assertEqual(model.grade(90.0), "B")
        self.assertEqual(model.grade(89.9), "C")
        self.assertEqual(model.grade(80.0), "C")
        self.assertEqual(model.grade(79.9), "D")
        self.assertEqual(model.grade(70.0), "D")
        self.assertEqual(model.grade(69.9), "E")
        self.assertEqual(model.grade(60.0), "E")
        self.assertEqual(model.grade(59.9), "F")
        self.assertEqual(model.grade(0.0), "F")

    def test_the_scale_runs_a_to_f_inclusive(self):
        """A scale that skips E is an American-ism, and ESB is not American."""
        letters = [letter for letter, _ in model.GRADE_BANDS] + ["F"]
        self.assertEqual(letters, list("ABCDEF"))

    def test_nothing_to_judge_means_no_grade(self):
        self.assertIsNone(model.grade(None))


class TestDayBuckets(unittest.TestCase):
    def test_boundaries(self):
        self.assertEqual(model.day_bucket(0.0, False), 0)
        self.assertEqual(model.day_bucket(0.049, False), 0)
        self.assertEqual(model.day_bucket(0.05, False), 1)
        self.assertEqual(model.day_bucket(0.29, False), 1)
        self.assertEqual(model.day_bucket(0.3, False), 2)
        self.assertEqual(model.day_bucket(0.99, False), 2)
        self.assertEqual(model.day_bucket(1.0, False), 3)
        self.assertEqual(model.day_bucket(2.99, False), 3)
        self.assertEqual(model.day_bucket(3.0, False), model.DAY_SEVERE)

    def test_planned_shows_only_when_faults_are_negligible(self):
        self.assertEqual(model.day_bucket(0.0, True), model.DAY_PLANNED)
        self.assertEqual(model.day_bucket(0.01, True), model.DAY_PLANNED)
        # A real fault outranks planned works; the day is not "maintenance".
        self.assertEqual(model.day_bucket(0.5, True), 2)


class TestPlacement(SiteModelCase):
    def test_coordinates_resolve_to_a_county_and_town(self):
        self.observe(detail("1"), datetime(2026, 8, 10, 10, tzinfo=UTC))
        outages, unplaced, _ = self.load()
        self.assertEqual(unplaced, 0)
        self.assertEqual(len(outages), 1)
        self.assertEqual(outages[0].county, "Dublin")

    def test_a_point_off_the_island_is_not_placed(self):
        self.observe(
            detail("1", point={"c": "48.85,2.35"}),  # Paris
            datetime(2026, 8, 10, 10, tzinfo=UTC),
        )
        outages, unplaced, _ = self.load()
        self.assertEqual((len(outages), unplaced), (0, 1))

    def test_every_county_has_customers_apportioned(self):
        index = model.SmallAreaIndex.load()
        self.assertEqual(len(index.counties), 26)
        self.assertAlmostEqual(sum(index.customers.values()), model.NATIONAL_CUSTOMERS, places=3)


class TestClassification(SiteModelCase):
    def test_restored_does_not_erase_that_it_was_a_fault(self):
        first_poll = datetime(2026, 8, 10, 10, tzinfo=UTC)
        self.observe(detail("1"), first_poll)
        self.observe(
            detail("1", outageType="Restored", restoreTime="10/08/2026 12:30"),
            first_poll + timedelta(minutes=30),
        )
        outages, _, _ = self.load()
        self.assertFalse(outages[0].planned)
        self.assertEqual(outages[0].end_src, "restored")

    def test_planned_stays_planned_and_never_reports_a_restore(self):
        first_poll = datetime(2026, 8, 10, 10, tzinfo=UTC)
        self.observe(detail("1", outageType="Planned"), first_poll)
        outages, _, _ = self.load()
        self.assertTrue(outages[0].planned)
        self.assertNotEqual(outages[0].end_src, "restored")


class TestEndTime(SiteModelCase):
    def test_real_restore_time_wins(self):
        first_poll = datetime(2026, 8, 10, 10, tzinfo=UTC)
        self.observe(detail("1", outageType="Restored", restoreTime="10/08/2026 11:45"), first_poll)
        outages, _, _ = self.load()
        outage = outages[0]
        self.assertEqual(outage.end_src, "restored")
        # 11:45 Dublin in August is 10:45 UTC.
        self.assertEqual(outage.end, datetime(2026, 8, 10, 10, 45, tzinfo=UTC))

    def test_estimate_is_used_when_it_precedes_the_last_sighting(self):
        # Seen at 09:30 and 14:00 UTC, estimated back at 13:00 Dublin = 12:00 UTC,
        # and gone from the feed by the next poll.
        self.observe(detail("1"), datetime(2026, 8, 10, 9, 30, tzinfo=UTC))
        self.observe(detail("1"), datetime(2026, 8, 10, 14, 0, tzinfo=UTC))
        self.poll(datetime(2026, 8, 10, 15, 0, tzinfo=UTC))
        outages, _, _ = self.load()
        outage = outages[0]
        self.assertEqual(outage.end_src, "estimated")
        self.assertEqual(outage.end, datetime(2026, 8, 10, 12, 0, tzinfo=UTC))

    def test_last_sighting_wins_when_it_precedes_the_estimate(self):
        # Dropped out of the feed at 09:30 UTC, long before its 12:00 estimate.
        self.observe(detail("1"), datetime(2026, 8, 10, 9, 30, tzinfo=UTC))
        outages, _, _ = self.load()
        outage = outages[0]
        self.assertEqual(outage.end_src, "listed")
        self.assertEqual(outage.end, datetime(2026, 8, 10, 9, 30, tzinfo=UTC))

    def test_an_estimate_before_the_start_is_not_an_estimate(self):
        """Falling back rather than clamping: clamping made the outage zero-length."""
        self.observe(
            detail("1", startTime="10/08/2026 09:00", estRestoreTime="10/08/2026 08:00"),
            datetime(2026, 8, 10, 9, 30, tzinfo=UTC),
        )
        outages, _, _ = self.load()
        outage = outages[0]
        self.assertEqual(outage.end_src, "listed")
        self.assertGreaterEqual(outage.end, outage.start)
        self.assertEqual(outage.minutes, 90.0)


class TestUpdates(SiteModelCase):
    def updates_of_only_outage(self):
        row = self.store.conn.execute("SELECT * FROM outage").fetchone()
        return model._build_updates(row, model._timelines(self.store.conn)[row["outage_id"]])

    def test_an_outage_that_never_changes_has_one_update(self):
        first_poll = datetime(2026, 8, 10, 10, tzinfo=UTC)
        for i in range(5):
            self.observe(detail("1"), first_poll + timedelta(minutes=30 * i))
        self.assertEqual(len(self.updates_of_only_outage()), 1)

    def test_one_poll_cycle_is_one_update(self):
        """A list change and a detail change seconds apart are the same event.

        Without coalescing, every Fault -> Restored transition would read as two
        updates a few seconds apart, which inflated the count on a third of all
        outages.
        """
        first_poll = datetime(2026, 8, 10, 10, tzinfo=UTC)
        self.observe(detail("1"), first_poll)
        body = detail("1", outageType="Restored", restoreTime="10/08/2026 12:30")
        item = {"i": "1", "t": "Restored", "p": body["point"]}
        later = first_poll + timedelta(minutes=30)
        self.store.apply_list(iso(later), [item])
        self.store.apply_detail(iso(later + timedelta(seconds=4)), normalize_detail(body))
        self.assertEqual(len(self.updates_of_only_outage()), 2)

    def test_runs_close_together_do_not_slide_the_window(self):
        # Hand-run polls ten minutes apart: 00 and 10 are one run's worth,
        # 20 and 30 the next. The window used to slide and fold all four.
        first_poll = datetime(2026, 8, 10, 8, tzinfo=UTC)
        self.observe(detail("1", numCustAffected=100), first_poll)
        later = first_poll + timedelta(hours=2)
        for i, customers in enumerate((90, 80, 70, 60)):
            self.observe(detail("1", numCustAffected=customers), later + timedelta(minutes=10 * i))
        self.assertEqual([update.customers for update in self.updates_of_only_outage()], [100, 80, 60])

    def test_customer_count_changes_are_updates(self):
        first_poll = datetime(2026, 8, 10, 10, tzinfo=UTC)
        for i, customers in enumerate((100, 80, 40)):
            self.observe(detail("1", numCustAffected=customers), first_poll + timedelta(minutes=30 * i))
        self.assertEqual([update.customers for update in self.updates_of_only_outage()], [100, 80, 40])

    def test_status_message_noise_is_not_an_update(self):
        """statusMessage has five distinct values and unstable whitespace."""
        first_poll = datetime(2026, 8, 10, 10, tzinfo=UTC)
        self.observe(detail("1", statusMessage="We apologise."), first_poll)
        self.observe(detail("1", statusMessage="We  apologise."), first_poll + timedelta(minutes=30))
        self.assertEqual(len(self.updates_of_only_outage()), 1)

    def test_coordinate_refinement_is_not_an_update(self):
        first_poll = datetime(2026, 8, 10, 10, tzinfo=UTC)
        self.observe(detail("1"), first_poll)
        self.observe(detail("1", point={"c": "53.36861,-6.27101"}), first_poll + timedelta(minutes=30))
        self.assertEqual(len(self.updates_of_only_outage()), 1)


class TestCustomerMinutes(SiteModelCase):
    def test_the_count_is_integrated_not_multiplied(self):
        """100 customers for an hour then 40 for an hour is 140 customer-hours.

        Multiplying the final count by the whole duration would say 80, and the
        first count by the whole duration would say 200.
        """
        first_poll = datetime(2026, 8, 10, 9, 0, tzinfo=UTC)  # 10:00 Dublin
        self.observe(detail("1", numCustAffected=100, startTime="10/08/2026 10:00"), first_poll)
        self.observe(
            detail("1", numCustAffected=40, startTime="10/08/2026 10:00"),
            first_poll + timedelta(hours=1),
        )
        self.observe(
            detail(
                "1",
                numCustAffected=40,
                startTime="10/08/2026 10:00",
                outageType="Restored",
                restoreTime="10/08/2026 12:00",
            ),
            first_poll + timedelta(hours=2),
        )
        outages, _, _ = self.load()
        outage = outages[0]
        lo = datetime(2026, 8, 1, tzinfo=UTC)
        self.assertAlmostEqual(outage.customer_minutes_lost(lo, NOW) / 60.0, 140.0, places=3)

    def test_nothing_accrues_outside_the_window(self):
        first_poll = datetime(2026, 8, 10, 9, 0, tzinfo=UTC)
        self.observe(detail("1"), first_poll)
        outages, _, _ = self.load()
        outage = outages[0]
        after = datetime(2026, 8, 11, tzinfo=UTC)
        self.assertEqual(outage.customer_minutes_lost(after, NOW), 0.0)


class TestEventMerging(SiteModelCase):
    """ESB opens a new outage id each time a fault's scope changes."""

    def split_fault(self):
        # One event: 900 customers off at 10:00 Dublin, restored in two stages.
        first_poll = datetime(2026, 8, 10, 9, 0, tzinfo=UTC)
        common = {"location": "Glasnevin", "startTime": "10/08/2026 10:00"}
        self.observe(detail("1", numCustAffected=900, **common), first_poll)
        self.observe(
            detail(
                "1",
                numCustAffected=900,
                outageType="Restored",
                restoreTime="10/08/2026 11:00",
                **common,
            ),
            first_poll + timedelta(hours=1),
        )
        self.observe(
            detail(
                "2",
                numCustAffected=400,
                outageType="Restored",
                restoreTime="10/08/2026 12:00",
                **common,
            ),
            first_poll + timedelta(hours=2),
        )

    def test_ids_sharing_a_location_and_start_are_one_event(self):
        self.split_fault()
        outages, _, _ = self.load()
        self.assertEqual(len(outages), 1)
        self.assertEqual(outages[0].ids, ["1", "2"])

    def test_customers_are_the_envelope_not_the_sum(self):
        """Adding the records counts the same customer once per record."""
        self.split_fault()
        outages, _, _ = self.load()
        self.assertEqual(outages[0].customers, 900)  # not 900 + 400

    def test_the_event_ends_when_its_last_section_returns(self):
        self.split_fault()
        outages, _, _ = self.load()
        outage = outages[0]
        self.assertEqual(outage.end, datetime(2026, 8, 10, 11, 0, tzinfo=UTC))
        self.assertEqual(outage.end_src, "restored")
        self.assertEqual(outage.minutes, 120.0)

    def test_customer_minutes_use_the_decaying_envelope(self):
        """900 off for an hour, then 400 for an hour: 1300 customer-hours."""
        self.split_fault()
        outages, _, _ = self.load()
        lo = datetime(2026, 8, 1, tzinfo=UTC)
        self.assertAlmostEqual(outages[0].customer_minutes_lost(lo, NOW) / 60.0, 1300.0, places=3)

    def test_a_record_lingering_past_a_confirmed_restore_does_not_downgrade_it(self):
        """The feed leaves a Fault row up briefly after the last section is back."""
        first_poll = datetime(2026, 8, 10, 9, 0, tzinfo=UTC)
        common = {"location": "Glasnevin", "startTime": "10/08/2026 10:00"}
        self.observe(
            detail("1", outageType="Restored", restoreTime="10/08/2026 11:00", **common),
            first_poll + timedelta(hours=1),
        )
        # A second id still showing as a fault five minutes later.
        self.observe(detail("2", **common), first_poll + timedelta(hours=1, minutes=5))
        outages, _, _ = self.load()
        self.assertEqual(outages[0].end_src, "restored")
        self.assertEqual(outages[0].end, datetime(2026, 8, 10, 10, 0, tzinfo=UTC))

    def test_a_lingering_record_does_not_make_a_restored_event_ongoing(self):
        """any() over the members called this event both restored and still
        out, and held it out of the grade until the sibling was purged."""
        first_poll = datetime(2026, 8, 10, 9, 0, tzinfo=UTC)
        common = {"location": "Glasnevin", "startTime": "10/08/2026 10:00"}
        self.observe(
            detail("1", outageType="Restored", restoreTime="10/08/2026 11:00", **common),
            first_poll + timedelta(hours=1),
        )
        self.observe(detail("2", **common), first_poll + timedelta(hours=1, minutes=5))
        self.poll(first_poll + timedelta(hours=1, minutes=5), n_listed=1)
        outages, _, _ = self.load()
        self.assertEqual(outages[0].end_src, "restored")
        self.assertFalse(outages[0].ongoing)
        self.assertEqual(render.case_record(outages[0]).ongoing, 0)

    def test_a_live_event_borrows_a_siblings_estimate_when_its_ender_has_none(self):
        """The ender is the record still listed latest, and it need not be the
        one ESB put a time on. "No estimate published" would be false."""
        first_poll = datetime(2026, 8, 10, 9, 0, tzinfo=UTC)
        common = {"location": "Glasnevin", "startTime": "10/08/2026 10:00"}
        self.observe(detail("1", estRestoreTime="10/08/2026 10:30", **common), first_poll)
        self.observe(
            detail("1", estRestoreTime="10/08/2026 10:30", **common),
            first_poll + timedelta(hours=1),
        )
        self.observe(detail("2", estRestoreTime="", **common), first_poll + timedelta(hours=1))
        self.poll(first_poll + timedelta(hours=1), n_listed=2)
        outages, _, _ = self.load()
        outage = outages[0]
        self.assertTrue(outage.ongoing)
        self.assertEqual(outage.end_src, "listed")
        self.assertEqual(outage.est, datetime(2026, 8, 10, 9, 30, tzinfo=UTC))
        self.assertEqual(render.case_record(outage).est, "2026-08-10T09:30")

    def test_different_locations_are_not_merged(self):
        first_poll = datetime(2026, 8, 10, 9, 0, tzinfo=UTC)
        self.observe(detail("1", location="Glasnevin"), first_poll)
        self.observe(detail("2", location="Santry"), first_poll)
        outages, _, _ = self.load()
        self.assertEqual(len(outages), 2)

    def test_a_fault_and_a_planned_outage_are_never_merged(self):
        first_poll = datetime(2026, 8, 10, 9, 0, tzinfo=UTC)
        self.observe(detail("1", outageType="Fault"), first_poll)
        self.observe(detail("2", outageType="Planned"), first_poll)
        outages, _, _ = self.load()
        self.assertEqual(len(outages), 2)

    def test_planned_sections_listed_before_they_begin_still_merge(self):
        # A staged job announced in advance: neither record has a segment yet,
        # and the envelope over nothing crashed the whole build.
        first_poll = datetime(2026, 8, 10, 9, 0, tzinfo=UTC)
        common = {"outageType": "Planned", "startTime": "12/08/2026 09:00"}
        self.observe(detail("1", **common), first_poll)
        self.observe(detail("2", **common), first_poll)
        self.poll(first_poll, n_listed=2)
        outages, _, _ = self.load()
        self.assertEqual(len(outages), 1)
        self.assertEqual(outages[0].customers, 0)

    def test_the_envelope_is_not_bridged_across_an_hour_nobody_was_off(self):
        first_poll = datetime(2026, 8, 10, 10, 0, tzinfo=UTC)
        common = {"location": "Glasnevin", "startTime": "10/08/2026 11:00"}
        self.observe(detail("1", numCustAffected=100, **common), first_poll)
        self.observe(
            detail(
                "1",
                numCustAffected=100,
                outageType="Restored",
                restoreTime="10/08/2026 12:00",
                **common,
            ),
            first_poll + timedelta(hours=1),
        )
        self.observe(detail("2", numCustAffected=0, **common), first_poll)
        self.observe(detail("2", numCustAffected=100, **common), first_poll + timedelta(hours=2))
        self.observe(
            detail(
                "2",
                numCustAffected=100,
                outageType="Restored",
                restoreTime="10/08/2026 14:00",
                **common,
            ),
            first_poll + timedelta(hours=3),
        )
        outages, _, _ = self.load()
        self.assertEqual(len(outages), 1)
        day = (first_poll, first_poll + timedelta(days=1))
        self.assertEqual(outages[0].customer_minutes_lost(*day), 100 * 120)

    def test_the_merged_timeline_reports_customers_still_off(self):
        """Not one line per restored section, which says nothing to a reader."""
        self.split_fault()
        outages, _, _ = self.load()
        outage = outages[0]
        rows = model.timeline(outage.start, outage.end, outage.end_src, outage.segments)
        self.assertEqual(
            [(k, n) for k, _, n in rows],
            [("began", 900), ("update", 400), ("restored", None)],
        )

    def test_a_repeat_fault_is_not_a_split(self):
        """Supply restored, then lost again at the same spot minutes later.

        These share a location and sit a minute apart, exactly like the split
        records, but they are separate interruptions - the same customers lost
        supply twice - and ESB's own CI index counts each. Only overlap tells
        the two patterns apart, which is why the merge key is the start time
        rather than a tolerance around it. See notes/grading.md.
        """
        first_poll = datetime(2026, 8, 10, 9, 0, tzinfo=UTC)
        self.observe(
            detail(
                "1",
                numCustAffected=150,
                startTime="10/08/2026 10:00",
                outageType="Restored",
                restoreTime="10/08/2026 11:00",
            ),
            first_poll + timedelta(hours=2),
        )
        self.observe(
            detail(
                "2",
                numCustAffected=150,
                startTime="10/08/2026 11:01",
                outageType="Restored",
                restoreTime="10/08/2026 11:30",
            ),
            first_poll + timedelta(hours=3),
        )
        outages, _, _ = self.load()
        self.assertEqual(len(outages), 2)
        self.assertEqual([outage.minutes for outage in outages], [60.0, 29.0])

    def test_sections_in_different_counties_stay_apart(self):
        """One fault straddling a county boundary is one row per county.

        Merging would hand one county's customers to its neighbour, and each
        county's page has to carry the customers actually in it.
        """
        first_poll = datetime(2026, 8, 10, 9, 0, tzinfo=UTC)
        common = {"location": "Little Bray", "startTime": "10/08/2026 10:00"}
        self.observe(detail("1", point={"c": "53.20873,-6.12507"}, **common), first_poll)
        self.observe(detail("2", point={"c": "53.22514,-6.13477"}, **common), first_poll)
        outages, _, _ = self.load()
        self.assertEqual({outage.county for outage in outages}, {"Wicklow", "Dublin"})
        self.assertEqual(len(outages), 2)

    def test_the_national_row_counts_a_county_line_event_once(self):
        first_poll = datetime(2026, 8, 10, 9, 0, tzinfo=UTC)
        common = {"location": "Little Bray", "startTime": "10/08/2026 10:00"}
        self.observe(detail("1", point={"c": "53.20873,-6.12507"}, **common), first_poll)
        self.observe(detail("2", point={"c": "53.22514,-6.13477"}, **common), first_poll)
        self.poll(first_poll + timedelta(days=2))
        outages, _, index = self.load()
        data = render.build(outages, index, NOW, self.until)[0]
        faults, planned = data["national"]["2026-08"][1:3]
        self.assertEqual((faults, planned), (1, 0))

    def test_namesakes_in_distant_counties_are_two_events(self):
        first_poll = datetime(2026, 8, 10, 9, 0, tzinfo=UTC)
        common = {"location": "Newtown", "startTime": "10/08/2026 10:00"}
        self.observe(detail("1", point={"c": "53.36858,-6.27098"}, **common), first_poll)
        self.observe(detail("2", point={"c": "51.89851,-8.47561"}, **common), first_poll)
        self.poll(first_poll + timedelta(days=2))
        outages, _, index = self.load()
        self.assertEqual({outage.county for outage in outages}, {"Dublin", "Cork"})
        data = render.build(outages, index, NOW, self.until)[0]
        self.assertEqual(data["national"]["2026-08"].faults, 2)

    def test_an_outage_seen_only_after_it_ended(self):
        """6.4% of events are first seen already Restored: a short outage that
        began and ended between two polls. It still has a real duration."""
        self.observe(
            detail(
                "1",
                outageType="Restored",
                startTime="10/08/2026 10:00",
                restoreTime="10/08/2026 10:30",
            ),
            datetime(2026, 8, 10, 10, 0, tzinfo=UTC),
        )
        outages, _, _ = self.load()
        outage = outages[0]
        self.assertEqual(outage.end_src, "restored")
        self.assertEqual(outage.minutes, 30.0)
        self.assertFalse(outage.planned)


class TestRepeatChains(SiteModelCase):
    """Same spot, failing again shortly after being restored."""

    def chain_of(self, *windows):
        first_poll = datetime(2026, 8, 10, 6, 0, tzinfo=UTC)
        for i, (start, end) in enumerate(windows):
            self.observe(
                detail(
                    str(i),
                    numCustAffected=150,
                    startTime=start,
                    outageType="Restored",
                    restoreTime=end,
                ),
                first_poll + timedelta(hours=6 + i),
            )
        return self.load()[0]

    def test_consecutive_faults_are_tagged_in_order(self):
        outages = self.chain_of(
            ("10/08/2026 10:00", "10/08/2026 11:00"),
            ("10/08/2026 11:01", "10/08/2026 11:20"),
            ("10/08/2026 11:25", "10/08/2026 11:40"),
        )
        self.assertEqual(len(outages), 3)
        self.assertEqual([outage.chain for outage in outages], [(1, 3), (2, 3), (3, 3)])

    def test_a_gap_longer_than_the_window_breaks_the_chain(self):
        outages = self.chain_of(
            ("10/08/2026 10:00", "10/08/2026 11:00"),
            ("10/08/2026 11:30", "10/08/2026 11:40"),  # 30 minutes later
        )
        self.assertEqual([outage.chain for outage in outages], [(), ()])

    def test_an_isolated_fault_is_not_a_chain(self):
        outages = self.chain_of(("10/08/2026 10:00", "10/08/2026 11:00"))
        self.assertEqual(outages[0].chain, ())

    def test_planned_works_are_never_chained(self):
        first_poll = datetime(2026, 8, 10, 12, tzinfo=UTC)
        self.observe(
            detail(
                "1",
                outageType="Planned",
                startTime="10/08/2026 10:00",
                estRestoreTime="10/08/2026 11:00",
            ),
            first_poll,
        )
        self.observe(
            detail(
                "2",
                outageType="Planned",
                startTime="10/08/2026 11:01",
                estRestoreTime="10/08/2026 12:00",
            ),
            first_poll,
        )
        outages, _, _ = self.load()
        self.assertTrue(all(outage.chain == () for outage in outages))

    def test_the_same_town_far_apart_is_not_a_chain(self):
        """Two faults in one big town are not the same spot failing twice."""
        first_poll = datetime(2026, 8, 10, 12, tzinfo=UTC)
        self.observe(
            detail(
                "1",
                startTime="10/08/2026 10:00",
                outageType="Restored",
                restoreTime="10/08/2026 11:00",
            ),
            first_poll,
        )
        self.observe(
            detail(
                "2",
                point={"c": "53.40858,-6.27098"},  # ~4.5 km north
                startTime="10/08/2026 11:01",
                outageType="Restored",
                restoreTime="10/08/2026 11:20",
            ),
            first_poll,
        )
        outages, _, _ = self.load()
        self.assertTrue(all(outage.chain == () for outage in outages))


class TestTimeline(SiteModelCase):
    """The story of the outage, anchored on the times ESB reports."""

    def test_an_outage_seen_only_after_it_ended_still_reads_correctly(self):
        """The bug this fixes: a 3-hour outage rendered as one late event.

        Roosky began 15:15 and was restored 18:17, but was first seen at 21:02.
        Rendering the observation log directly showed a single 21:02 row.
        """
        self.observe(
            detail(
                "1",
                numCustAffected=31,
                outageType="Restored",
                startTime="10/08/2026 15:15",
                restoreTime="10/08/2026 18:17",
            ),
            datetime(2026, 8, 10, 20, 2, tzinfo=UTC),  # 21:02 Dublin
        )
        outages, _, _ = self.load()
        outage = outages[0]
        rows = model.timeline(outage.start, outage.end, outage.end_src, outage.segments)
        kinds = [r[0] for r in rows]
        self.assertEqual(kinds, ["began", "restored"])
        # 15:15 and 18:17 Dublin are 14:15 and 17:17 UTC.
        self.assertEqual(rows[0][1], datetime(2026, 8, 10, 14, 15, tzinfo=UTC))
        self.assertEqual(rows[-1][1], datetime(2026, 8, 10, 17, 17, tzinfo=UTC))
        self.assertEqual(rows[0][2], 31)

    def test_the_first_and_last_rows_are_always_the_reported_anchors(self):
        first_poll = datetime(2026, 8, 10, 9, tzinfo=UTC)
        self.observe(detail("1"), first_poll)
        outages, _, _ = self.load()
        outage = outages[0]
        rows = model.timeline(outage.start, outage.end, outage.end_src, outage.segments)
        self.assertEqual(rows[0][0], "began")
        self.assertEqual(rows[0][1], outage.start)
        self.assertEqual(rows[-1][0], outage.end_src)
        self.assertEqual(rows[-1][1], outage.end)

    def test_an_unchanged_count_adds_no_rows(self):
        """Polling the same figure eight times is not eight updates."""
        first_poll = datetime(2026, 8, 10, 9, tzinfo=UTC)
        for i in range(8):
            self.observe(detail("1"), first_poll + timedelta(minutes=30 * i))
        outages, _, _ = self.load()
        outage = outages[0]
        self.assertEqual(len(model.timeline(outage.start, outage.end, outage.end_src, outage.segments)), 2)


class TestCountyMonth(SiteModelCase):
    def test_planned_works_are_kept_out_of_the_grade(self):
        first_poll = datetime(2026, 8, 10, 9, 0, tzinfo=UTC)
        self.observe(detail("1", outageType="Planned", numCustAffected=5000), first_poll)
        outages, _, index = self.load()
        month_stats = model.county_month(outages, "Dublin", index.customers["Dublin"], "2026-08", NOW, self.until)
        self.assertEqual(month_stats["planned"], 1)
        self.assertEqual(month_stats["faults"], 0)
        self.assertEqual(month_stats["minutes_lost_annualised"], 0.0)
        self.assertEqual(month_stats["customers_hit"], 0)

    def test_faults_and_planned_works_are_counted_apart(self):
        first_poll = datetime(2026, 8, 10, 9, 0, tzinfo=UTC)
        self.observe(detail("1", outageType="Planned", startTime="10/08/2026 08:00"), first_poll)
        self.observe(detail("2", startTime="10/08/2026 09:00"), first_poll)
        outages, _, index = self.load()
        month_stats = model.county_month(outages, "Dublin", index.customers["Dublin"], "2026-08", NOW, self.until)
        self.assertEqual((month_stats["planned"], month_stats["faults"]), (1, 1))

    def test_cells_cover_the_whole_month_and_mark_the_unobserved(self):
        outages, _, index = self.load()
        month_stats = model.county_month(outages, "Dublin", index.customers["Dublin"], "2026-08", NOW, self.until)
        self.assertEqual(len(month_stats["cells"]), 31)
        # NOW is the 20th, so the 21st onward is still to come.
        self.assertEqual(set(month_stats["cells"][20:]), {str(model.DAY_FUTURE)})

    def test_a_month_with_a_clock_change_still_has_a_cell_per_day(self):
        # Dublin's March is 23 hours short and October 25 long; the cells
        # count calendar days, not the hours between the bounds.
        outages, _, index = self.load()
        for ym, days in (("2027-03", 31), ("2026-10", 31), ("2027-02", 28)):
            month_stats = model.county_month(outages, "Dublin", index.customers["Dublin"], ym, NOW, self.until)
            self.assertEqual(len(month_stats["cells"]), days, ym)

    def test_days_before_collection_started_are_not_days_without_outages(self):
        outages, _, index = self.load()
        month_stats = model.county_month(outages, "Dublin", index.customers["Dublin"], "2026-07", NOW, self.until)
        self.assertEqual(set(month_stats["cells"][:30]), {str(model.DAY_NO_DATA)})

    def test_the_row_shows_the_month_and_not_the_year(self):
        """Every number on a month's row is that month's, CML included.

        `minutes_lost_annualised` is the same figure annualised - a year's clock - and the page has
        no room to say which of the two a reader is looking at, so the payload
        carries the month's own minutes per customer.
        """
        first_poll = datetime(2026, 8, 10, 9, 0, tzinfo=UTC)
        self.observe(detail("1", numCustAffected=50000), first_poll)
        outages, _, index = self.load()
        month_stats = model.county_month(outages, "Dublin", index.customers["Dublin"], "2026-08", NOW, self.until)
        self.assertGreater(month_stats["minutes_lost_month"], 0)
        self.assertGreater(month_stats["minutes_lost_annualised"], month_stats["minutes_lost_month"])
        row = render.build(outages, index, NOW, self.until)[0]["stats"]["Dublin"]
        self.assertEqual(row["2026-08"].minutes_lost, round(month_stats["minutes_lost_month"], 1))

    def test_a_month_too_short_to_judge_is_left_ungraded(self):
        outages, _, index = self.load()
        month_stats = model.county_month(outages, "Dublin", index.customers["Dublin"], "2026-07", NOW, self.until)
        self.assertLess(month_stats["observed_days"], model.MIN_GRADED_DAYS)
        self.assertIsNone(month_stats["grade"])


if __name__ == "__main__":
    unittest.main()


class TestPlacementGrid(unittest.TestCase):
    """The grid is an index, not a model: it must agree with brute force."""

    def test_the_nearest_centroid_wins_west_of_greenwich(self):
        """Ireland is entirely at negative longitude.

        `int()` truncates towards zero and `math.floor()` does not, so building
        the bins with one and reading them with the other files every centroid
        one bin east of where it is looked up, and the ring search can then
        settle for a centroid across a county line.
        """
        index = model.SmallAreaIndex.load()
        rows = [
            (lat, lon, county, code, town) for cell in index._bins.values() for (lat, lon, county, code, town) in cell
        ]

        def nearest(lat, lon):
            return min(
                rows,
                key=lambda r: math.hypot(
                    (r[0] - lat) * 111.0,
                    (r[1] - lon) * 111.0 * math.cos(math.radians(lat)),
                ),
            )[2:]

        # Points either side of a county line, where a one-bin shift shows up.
        for lat, lon in [
            (53.38763, -6.46575),  # Macetown: Dublin, a shade off the Meath line
            (53.55878, -7.65083),
            (53.5254, -8.29095),
            (53.43591, -7.99234),
            (53.59973, -9.54275),
            (53.48538, -9.25047),
        ]:
            self.assertEqual(index.place(lat, lon), nearest(lat, lon), f"{lat},{lon}")


class TestCollectionHorizon(SiteModelCase):
    """`now` says what is in the future; the data says what is known."""

    def test_the_horizon_is_the_last_run_that_reached_the_feed(self):
        self.observe(detail("1"), datetime(2026, 8, 10, 9, tzinfo=UTC))
        self.poll(datetime(2026, 8, 12, 6, tzinfo=UTC))
        self.load()
        self.assertEqual(self.until, datetime(2026, 8, 12, 6, tzinfo=UTC))

    def test_a_run_that_never_reached_the_feed_does_not_extend_it(self):
        """An auth failure or a dead connection observed nothing."""
        self.observe(detail("1"), datetime(2026, 8, 10, 9, tzinfo=UTC))
        self.poll(datetime(2026, 8, 12, 6, tzinfo=UTC))
        self.store.record_run(
            run_id="dead",
            started_at_utc=iso(datetime(2026, 8, 15, 6, tzinfo=UTC)),
            status="unreachable",
        )
        self.load()
        self.assertEqual(self.until, datetime(2026, 8, 12, 6, tzinfo=UTC))

    def test_days_past_the_horizon_are_not_days_without_outages(self):
        """The failure this exists to stop: silence published as calm."""
        self.observe(detail("1"), datetime(2026, 8, 10, 9, tzinfo=UTC))
        self.poll(datetime(2026, 8, 12, 6, tzinfo=UTC), n_listed=1)
        outages, _, index = self.load()
        month_stats = model.county_month(outages, "Dublin", index.customers["Dublin"], "2026-08", NOW, self.until)
        # Collection stopped on the 12th and NOW is 01:00 on the 20th in
        # Dublin: the 13th to the 20th are unwatched, and the 21st onward is
        # still to come.
        self.assertEqual(set(month_stats["cells"][12:20]), {str(model.DAY_NO_DATA)})
        self.assertEqual(set(month_stats["cells"][20:]), {str(model.DAY_FUTURE)})

    def test_the_measured_window_stops_at_the_horizon(self):
        """Time the collector was down is not time this site watched."""
        self.observe(detail("1"), datetime(2026, 8, 10, 9, tzinfo=UTC))
        self.poll(datetime(2026, 8, 12, 6, tzinfo=UTC), n_listed=1)
        outages, _, index = self.load()
        month_stats = model.county_month(outages, "Dublin", index.customers["Dublin"], "2026-08", NOW, self.until)
        # Dublin's August began at 23:00 UTC on 31 July: 11 days and 7 hours
        self.assertAlmostEqual(month_stats["observed_days"], 11 + 7 / 24, places=4)


class TestOngoingOutages(SiteModelCase):
    """An outage still out has no restoration to judge it on."""

    def judged(self, outages, index):
        return model.county_month(outages, "Dublin", index.customers["Dublin"], "2026-08", NOW, self.until)

    def test_an_outage_still_listed_at_the_last_poll_is_not_judged(self):
        # Out for 30 minutes and still going when collection stopped. Scoring
        # that as a restoration inside 4 hours is how a live fault flatters the
        # grade on every build.
        first_poll = datetime(2026, 8, 10, 9, 30, tzinfo=UTC)
        self.observe(detail("1", startTime="10/08/2026 10:00"), first_poll)
        self.poll(first_poll, n_listed=1)
        outages, _, index = self.load()
        self.assertTrue(outages[0].ongoing)
        judged = self.judged(outages, index)
        self.assertEqual(judged["faults"], 1)
        self.assertIsNone(judged["within"])

    def test_a_restored_outage_is_judged_however_recent(self):
        first_poll = datetime(2026, 8, 10, 9, 30, tzinfo=UTC)
        self.observe(detail("1", outageType="Restored", restoreTime="10/08/2026 10:20"), first_poll)
        self.poll(first_poll, n_listed=1)
        outages, _, index = self.load()
        self.assertFalse(outages[0].ongoing)
        self.assertEqual(self.judged(outages, index)["within"], 100.0)

    def test_one_stopped_being_listed_before_the_horizon_is_judged(self):
        """Gone from the feed is an ending, even without a restore time."""
        self.observe(detail("1"), datetime(2026, 8, 10, 9, 30, tzinfo=UTC))
        self.poll(datetime(2026, 8, 12, 6, tzinfo=UTC), n_listed=0)
        outages, _, index = self.load()
        self.assertFalse(outages[0].ongoing)
        self.assertIsNotNone(self.judged(outages, index)["within"])

    def test_a_live_outage_past_its_estimate_runs_to_the_horizon(self):
        # Estimated back at 13:00 Dublin on the 9th and still listed the next
        # morning: out for 25.5 hours, not the 5 its estimate would say.
        self.observe(
            detail("1", startTime="09/08/2026 08:00", estRestoreTime="09/08/2026 13:00"),
            datetime(2026, 8, 9, 7, 30, tzinfo=UTC),
        )
        horizon = datetime(2026, 8, 10, 8, 30, tzinfo=UTC)
        self.observe(
            detail("1", startTime="09/08/2026 08:00", estRestoreTime="09/08/2026 13:00"),
            horizon,
        )
        self.poll(horizon, n_listed=1)
        outages, _, index = self.load()
        outage = outages[0]
        self.assertTrue(outage.ongoing)
        self.assertEqual((outage.end, outage.end_src), (horizon, "listed"))
        self.assertEqual(outage.minutes, 25.5 * 60)
        self.assertEqual(self.judged(outages, index)["over_compensation"], 1)

    def test_a_live_fault_missed_by_the_last_run_ends_at_its_sighting(self):
        # Listed at 09:30, absent from the 10:00 run: still inside the ongoing
        # grace, but nobody saw it out at 10:00.
        seen = datetime(2026, 8, 10, 9, 30, tzinfo=UTC)
        self.observe(
            detail("1", startTime="10/08/2026 08:00", estRestoreTime="10/08/2026 09:00"),
            seen,
        )
        self.poll(seen, n_listed=1)
        self.poll(seen + timedelta(minutes=30), n_listed=0)
        outage = self.load()[0][0]
        self.assertTrue(outage.ongoing)
        self.assertEqual((outage.end, outage.end_src), (seen, "listed"))

    def test_a_long_live_outage_still_counts_against_compensation(self):
        """Past 24 hours is true of an outage that has not ended yet."""
        self.observe(
            detail("1", startTime="09/08/2026 08:00"),
            datetime(2026, 8, 10, 9, 30, tzinfo=UTC),
        )
        self.poll(datetime(2026, 8, 10, 9, 30, tzinfo=UTC), n_listed=1)
        outages, _, index = self.load()
        self.assertTrue(outages[0].ongoing)
        self.assertEqual(self.judged(outages, index)["over_compensation"], 1)


class TestJudgedInTheMonthItStarted(SiteModelCase):
    def month(self, outages, index, ym, now):
        return model.county_month(outages, "Dublin", index.customers["Dublin"], ym, now, self.until)

    def test_a_fault_across_the_month_end_is_judged_in_the_month_it_began(self):
        # 7 hours across midnight into September: a miss, and it was judged in
        # neither month, which flattered the grade with exactly the long ones.
        self.observe(
            detail(
                "1",
                outageType="Restored",
                startTime="31/08/2026 23:00",
                estRestoreTime="01/09/2026 02:00",
                restoreTime="01/09/2026 06:00",
            ),
            datetime(2026, 9, 1, 5, 30, tzinfo=UTC),
        )
        now = datetime(2026, 9, 10, 6, tzinfo=UTC)
        self.poll(now)
        outages, _, index = self.load(now)
        august = self.month(outages, index, "2026-08", now)
        september = self.month(outages, index, "2026-09", now)
        self.assertEqual(august["within"], 0.0)
        self.assertEqual(august["est_kept"], None)
        self.assertEqual(august["estimates"], 1)
        self.assertEqual((september["faults"], september["within"]), (1, None))
        national = render.build(outages, index, now, self.until)[0]["national"]
        self.assertEqual(national["2026-08"].within, 0.0)
        self.assertIsNone(national["2026-09"].within)

    def test_a_fault_past_24_hours_counts_in_the_month_it_began(self):
        self.observe(
            detail("1", outageType="Restored", startTime="31/08/2026 10:00", restoreTime="01/09/2026 16:00"),
            datetime(2026, 9, 1, 15, 30, tzinfo=UTC),
        )
        now = datetime(2026, 9, 10, 6, tzinfo=UTC)
        self.poll(now)
        outages, _, index = self.load(now)
        august = self.month(outages, index, "2026-08", now)
        september = self.month(outages, index, "2026-09", now)
        self.assertEqual((august["over_compensation"], september["over_compensation"]), (1, 0))

    def test_the_national_share_is_rounded_to_one_decimal(self):
        restores = (
            ("1", "10/08/2026 08:00", "10/08/2026 09:00"),
            ("2", "10/08/2026 12:00", "10/08/2026 13:00"),
            ("3", "11/08/2026 08:00", "11/08/2026 20:00"),
        )
        now = datetime(2026, 8, 12, 6, tzinfo=UTC)
        for outage_id, start, restore in restores:
            body = detail(outage_id, outageType="Restored", numCustAffected=100, startTime=start, restoreTime=restore)
            self.observe(body, now)
        self.poll(now)
        outages, _, index = self.load(now)
        self.assertAlmostEqual(self.month(outages, index, "2026-08", now)["within"], 200 / 3)
        national = render.build(outages, index, now, self.until)[0]["national"]
        self.assertEqual(national["2026-08"].within, 66.7)


class TestShardMonths(SiteModelCase):
    """The list under a month and the tiles above it count the same outages."""

    def test_an_outage_crossing_midnight_on_the_last_is_listed_in_both(self):
        # 23:30 to 01:00 across Dublin's midnight into September, so this one
        # is counted in both months. Filed by its start month alone it went
        # missing from September's list while September's fault tile still
        # counted it, and a reader could count the rows and come up one short.
        self.observe(
            detail("1", startTime="31/08/2026 23:30"),
            datetime(2026, 8, 31, 23, 0, tzinfo=UTC),
        )
        self.observe(
            detail(
                "1",
                startTime="31/08/2026 23:30",
                outageType="Restored",
                restoreTime="01/09/2026 01:00",
            ),
            datetime(2026, 9, 1, 0, 30, tzinfo=UTC),
        )
        self.poll(datetime(2026, 9, 1, 0, 30, tzinfo=UTC), n_listed=1)
        outages, _, index = self.load()
        months = ["2026-08", "2026-09"]

        by_month = render.shard(outages, months, self.until)
        self.assertEqual(len(by_month["2026-08"]), 1)
        self.assertEqual(len(by_month["2026-09"]), 1)

        for ym in months:
            counted = model.county_month(outages, "Dublin", index.customers["Dublin"], ym, NOW, self.until)["faults"]
            self.assertEqual(counted, len(by_month[ym]), ym)

    def test_a_month_the_outage_never_touches_does_not_list_it(self):
        self.observe(detail("1"), datetime(2026, 8, 10, 9, tzinfo=UTC))
        self.poll(datetime(2026, 8, 10, 9, tzinfo=UTC), n_listed=1)
        outages, _, _ = self.load()
        by_month = render.shard(outages, ["2026-07", "2026-08"], self.until)
        self.assertEqual(by_month["2026-07"], [])
        self.assertEqual(len(by_month["2026-08"]), 1)


class TestSegmentWindow(SiteModelCase):
    """The peak is the highest count reported while the outage was live."""

    def test_a_count_revised_after_the_restore_is_not_the_peak(self):
        # Restored at 11:00 Dublin, then left sitting in the feed for another
        # two polls with the count revised upward - which happens because ESB
        # does not drop restored outages straight away. Those observations
        # describe an outage that was already over.
        self.observe(detail("1"), datetime(2026, 8, 10, 9, 30, tzinfo=UTC))
        for at, customers in [
            (datetime(2026, 8, 10, 10, 30, tzinfo=UTC), 250),
            (datetime(2026, 8, 10, 11, 30, tzinfo=UTC), 300),
        ]:
            self.observe(
                detail(
                    "1",
                    outageType="Restored",
                    restoreTime="10/08/2026 11:00",
                    numCustAffected=customers,
                ),
                at,
            )
        outages, _, _ = self.load()
        outage = outages[0]
        self.assertEqual(outage.end, datetime(2026, 8, 10, 10, 0, tzinfo=UTC))
        # Every segment lies inside the outage, and none of them is inverted.
        for seg_start, seg_end, _ in outage.segments:
            self.assertLess(seg_start, seg_end)
            self.assertGreaterEqual(seg_start, outage.start)
            self.assertLessEqual(seg_end, outage.end)
        self.assertEqual(outage.customers, 100)


class TestPartialDays(SiteModelCase):
    """A day watched for six hours is not a quiet day."""

    def test_the_first_and_last_days_of_collection_are_short(self):
        self.observe(detail("1"), datetime(2026, 8, 10, 9, tzinfo=UTC))
        self.poll(datetime(2026, 8, 12, 6, tzinfo=UTC), n_listed=1)
        self.load()
        self.assertEqual(
            model.partial_days(self.until),
            [model.local(model.COLLECTION_START).date().isoformat(), "2026-08-12"],
        )

    def test_a_horizon_on_the_stroke_of_midnight_leaves_a_whole_day(self):
        """[lo, hi) - a window ending at 00:00 covers the previous day fully."""
        until = datetime(2026, 8, 12, 23, 0, tzinfo=UTC)  # Dublin's midnight
        self.assertEqual(model.partial_days(until)[-1], "2026-08-12")

    def test_the_last_day_is_dublins(self):
        # 23:30 UTC on the 12th is half past midnight on the 13th in Dublin
        until = datetime(2026, 8, 12, 23, 30, tzinfo=UTC)
        self.assertEqual(model.partial_days(until)[-1], "2026-08-13")


class TestStormDays(unittest.TestCase):
    def test_a_day_with_the_threshold_of_faults_is_a_storm(self):
        def faults(day, count, planned=False):
            start = model.midnight(day) + timedelta(hours=12)
            return [SimpleNamespace(start=start, planned=planned)] * count

        storm_faults = model.STORM_FAULTS
        outages = (
            faults(date(2026, 9, 29), storm_faults)
            + faults(date(2026, 9, 30), storm_faults - 1)
            + faults(date(2026, 10, 1), storm_faults, planned=True)
        )
        self.assertEqual(model.storm_days(outages), ["2026-09-29"])


class TestMonthList(unittest.TestCase):
    """A month reaches the strip on its first day, not on its first evening."""

    # The site builds at 05:40 and 12:40 UTC (.github/workflows/pages.yml), so a
    # month list that only turned over at COLLECTION_START's 21:02 clock time
    # lost the whole of the 1st: no tab, no stats row, and the month's outages
    # filed under no window at all in render.shard.
    FIRST_BUILD_OF_SEPTEMBER = datetime(2026, 9, 1, 5, 40, tzinfo=UTC)

    def test_the_new_month_is_listed_from_its_first_instant(self):
        self.assertEqual(
            model.month_list(model.COLLECTION_START, datetime(2026, 9, 1, tzinfo=UTC)),
            ["2026-07", "2026-08", "2026-09"],
        )

    def test_the_month_turns_over_at_dublins_midnight(self):
        # 23:30 UTC on 31 August is already September in Dublin
        self.assertEqual(
            model.month_list(model.COLLECTION_START, datetime(2026, 8, 31, 23, 30, tzinfo=UTC))[-1],
            "2026-09",
        )

    def test_the_first_build_of_the_month_already_has_it(self):
        self.assertEqual(
            model.month_list(model.COLLECTION_START, self.FIRST_BUILD_OF_SEPTEMBER)[-1],
            "2026-09",
        )

    def test_the_payload_carries_the_month_the_build_runs_in(self):
        now = self.FIRST_BUILD_OF_SEPTEMBER
        data, _, months, _ = render.build([], model.SmallAreaIndex.load(), now, now)
        self.assertEqual(data["months"][-1], "2026-09")
        self.assertEqual(months, data["months"])

    def test_the_list_spans_a_year_boundary(self):
        self.assertEqual(
            model.month_list(datetime(2026, 12, 5, tzinfo=UTC), datetime(2027, 2, 1, tzinfo=UTC)),
            ["2026-12", "2027-01", "2027-02"],
        )


class TestEstimatePlumbing(SiteModelCase):
    """ESB's restore estimate reaches the page beside the actual restore."""

    def test_the_estimate_survives_beside_a_confirmed_restore(self):
        self.observe(
            detail("1", restoreTime="10/08/2026 11:00"),
            datetime(2026, 8, 10, 11, 30, tzinfo=UTC),
        )
        self.poll(datetime(2026, 8, 12, 6, tzinfo=UTC))
        outages, _, _ = self.load()
        outage = outages[0]
        self.assertEqual(outage.end_src, "restored")
        # estRestoreTime 13:00 Dublin is 12:00 UTC in August.
        self.assertEqual(outage.est, datetime(2026, 8, 10, 12, 0, tzinfo=UTC))
        self.assertEqual(render.case_record(outage).est, "2026-08-10T12:00")

    def test_a_merged_event_keeps_the_estimate_of_the_record_that_ended_it(self):
        # A sibling that closed early still carries ESB's old 18:00 estimate;
        # the record that ended the event had it revised down to 12:00. max()
        # over the group would resurrect the stale 18:00.
        at = datetime(2026, 8, 10, 11, 45, tzinfo=UTC)
        self.observe(
            detail(
                "1",
                restoreTime="10/08/2026 11:00",
                estRestoreTime="10/08/2026 18:00",
            ),
            at,
        )
        self.observe(
            detail(
                "2",
                restoreTime="10/08/2026 11:30",
                estRestoreTime="10/08/2026 12:00",
            ),
            at,
        )
        self.poll(datetime(2026, 8, 12, 6, tzinfo=UTC))
        outages, _, _ = self.load()
        self.assertEqual(len(outages), 1)
        self.assertEqual(outages[0].end, datetime(2026, 8, 10, 10, 30, tzinfo=UTC))
        self.assertEqual(outages[0].est, datetime(2026, 8, 10, 11, 0, tzinfo=UTC))

    def test_an_estimate_the_page_cannot_show_is_not_serialized(self):
        # Matching the restore exactly would render "restored 12:00 · ESB's
        # estimate was 12:00"; a delisted outage never renders the estimate
        # at all. Neither belongs in the shard.
        self.observe(
            detail("1", restoreTime="10/08/2026 13:00"),
            datetime(2026, 8, 10, 12, 30, tzinfo=UTC),
        )
        self.observe(detail("2", location="Marino"), datetime(2026, 8, 10, 11, 30, tzinfo=UTC))
        self.poll(datetime(2026, 8, 12, 6, tzinfo=UTC))
        outages, _, _ = self.load()
        by_loc = {outage.location: outage for outage in outages}
        self.assertEqual(by_loc["Glasnevin"].est, by_loc["Glasnevin"].end)
        self.assertIsNone(render.case_record(by_loc["Glasnevin"]).est)
        self.assertNotEqual(by_loc["Marino"].end_src, "restored")
        self.assertIsNone(render.case_record(by_loc["Marino"]).est)


class TestOngoingRecord(SiteModelCase):
    """An outage still listed at the last poll is flagged, and carries the
    estimate the row will need; one that left the feed carries neither."""

    def test_an_ongoing_outage_ships_its_flag_and_its_estimate(self):
        first_poll = datetime(2026, 8, 10, 9, 30, tzinfo=UTC)
        self.observe(detail("1", estRestoreTime="10/08/2026 15:00"), first_poll)
        self.poll(first_poll, n_listed=1)
        outages, _, _ = self.load()
        record = render.case_record(outages[0])
        self.assertEqual(record.ongoing, 1)
        self.assertEqual(record.est, "2026-08-10T14:00")

    def test_a_delisted_outage_ships_neither(self):
        self.observe(detail("1"), datetime(2026, 8, 10, 9, 30, tzinfo=UTC))
        self.poll(datetime(2026, 8, 12, 6, tzinfo=UTC), n_listed=0)
        outages, _, _ = self.load()
        record = render.case_record(outages[0])
        self.assertEqual(record.ongoing, 0)
        self.assertIsNone(record.est)


class TestKeptEstimate(SiteModelCase):
    """Whether ESB's first restore estimate held, on the row's own five-minute line."""

    def kept(self, **over):
        body = {"outageType": "Restored", "restoreTime": "10/08/2026 13:00", **over}
        self.observe(detail("1", **body), datetime(2026, 8, 10, 14, 0, tzinfo=UTC))
        self.poll(datetime(2026, 8, 12, 6, tzinfo=UTC))
        return self.load()[0][0].kept_estimate()

    def test_on_time_or_early_is_kept(self):
        self.assertTrue(self.kept())
        self.assertTrue(self.kept(restoreTime="10/08/2026 11:00"))

    def test_inside_the_grace_is_kept_and_at_it_is_not(self):
        # the row says nothing about a 4-minute miss and "5 min later" of a
        # 5-minute one, so the share draws its line where the row does
        self.assertTrue(self.kept(restoreTime="10/08/2026 13:04"))
        self.assertFalse(self.kept(restoreTime="10/08/2026 13:05"))

    def test_an_estimate_pushed_back_after_it_passed_is_a_miss(self):
        # Named 13:00, moved to 17:00 half an hour after 13:00 had gone, and
        # restored ahead of the new time. The row compares against ESB's last
        # word; the share holds ESB to its first.
        first_poll = datetime(2026, 8, 10, 9, 30, tzinfo=UTC)
        self.observe(detail("1"), first_poll)
        self.observe(
            detail(
                "1",
                outageType="Restored",
                estRestoreTime="10/08/2026 17:00",
                restoreTime="10/08/2026 16:50",
            ),
            first_poll + timedelta(hours=4),
        )
        self.poll(datetime(2026, 8, 12, 6, tzinfo=UTC))
        outage = self.load()[0][0]
        self.assertEqual(outage.first_est, datetime(2026, 8, 10, 12, 0, tzinfo=UTC))
        self.assertEqual(outage.est, datetime(2026, 8, 10, 16, 0, tzinfo=UTC))
        self.assertFalse(outage.kept_estimate())

    def test_an_estimate_brought_forward_is_not_the_first(self):
        # Named 18:00, brought forward to 15:00, back at 16:00: the first held.
        first_poll = datetime(2026, 8, 10, 9, 30, tzinfo=UTC)
        self.observe(detail("1", estRestoreTime="10/08/2026 18:00"), first_poll)
        self.observe(detail("1", estRestoreTime="10/08/2026 15:00"), first_poll + timedelta(hours=1))
        self.observe(
            detail(
                "1",
                outageType="Restored",
                estRestoreTime="10/08/2026 15:00",
                restoreTime="10/08/2026 16:00",
            ),
            first_poll + timedelta(hours=6),
        )
        self.poll(datetime(2026, 8, 12, 6, tzinfo=UTC))
        outage = self.load()[0][0]
        self.assertEqual(outage.first_est, datetime(2026, 8, 10, 17, 0, tzinfo=UTC))
        self.assertTrue(outage.kept_estimate())

    def test_an_estimate_revised_within_one_update_is_still_the_first(self):
        # A hand-run poll ten minutes later: one update, two estimates.
        first_poll = datetime(2026, 8, 10, 9, 30, tzinfo=UTC)
        self.observe(detail("1", estRestoreTime="10/08/2026 18:00"), first_poll)
        self.observe(detail("1", estRestoreTime="10/08/2026 15:00"), first_poll + timedelta(minutes=10))
        self.observe(
            detail(
                "1",
                outageType="Restored",
                estRestoreTime="10/08/2026 15:00",
                restoreTime="10/08/2026 16:00",
            ),
            first_poll + timedelta(hours=6),
        )
        self.poll(datetime(2026, 8, 12, 6, tzinfo=UTC))
        outage = self.load()[0][0]
        self.assertEqual(outage.first_est, datetime(2026, 8, 10, 17, 0, tzinfo=UTC))
        self.assertTrue(outage.kept_estimate())

    def test_a_merged_event_holds_esb_to_the_first_estimate_it_saw(self):
        # The later section carries the smaller figure; ESB named 18:00 first.
        first_poll = datetime(2026, 8, 10, 9, 30, tzinfo=UTC)
        self.observe(detail("1", estRestoreTime="10/08/2026 18:00"), first_poll)
        self.observe(
            detail("2", numCustAffected=40, estRestoreTime="10/08/2026 15:00"),
            first_poll + timedelta(hours=1),
        )
        for i in ("1", "2"):
            self.observe(
                detail(i, outageType="Restored", restoreTime="10/08/2026 16:00"),
                first_poll + timedelta(hours=6),
            )
        self.poll(datetime(2026, 8, 12, 6, tzinfo=UTC))
        outages = self.load()[0]
        self.assertEqual(len(outages), 1)
        self.assertEqual(outages[0].first_est, datetime(2026, 8, 10, 17, 0, tzinfo=UTC))

    def test_nothing_to_hold_it_to(self):
        self.assertIsNone(self.kept(estRestoreTime=""))
        self.observe(detail("2", location="Marino"), datetime(2026, 8, 10, 14, tzinfo=UTC))
        self.poll(datetime(2026, 8, 12, 6, tzinfo=UTC))
        by_loc = {outage.location: outage for outage in self.load()[0]}
        self.assertNotEqual(by_loc["Marino"].end_src, "restored")
        self.assertIsNone(by_loc["Marino"].kept_estimate())

    def test_the_share_is_withheld_under_the_floor(self):
        for i in range(model.MIN_ESTIMATES):
            self.observe(
                detail(
                    str(i),
                    outageType="Restored",
                    location=f"Place{i}",
                    point={"c": f"53.3{i}858,-6.27098"},
                    startTime=f"1{i}/08/2026 09:00",
                    estRestoreTime=f"1{i}/08/2026 13:00",
                    restoreTime=f"1{i}/08/2026 {'15:00' if i == 0 else '12:00'}",
                ),
                datetime(2026, 8, 10 + i, 14, 0, tzinfo=UTC),
            )
        self.poll(datetime(2026, 8, 20, 6, tzinfo=UTC))
        outages = self.load()[0]
        share, estimates = model.estimate_share(outages)
        self.assertEqual((estimates, share), (model.MIN_ESTIMATES, 80.0))
        share, estimates = model.estimate_share(outages[1:])
        self.assertEqual((share, estimates), (None, model.MIN_ESTIMATES - 1))


class TestCaseCopy(unittest.TestCase):
    """The outage card's summary line, in the words the page shows.

    Records are hand-made render.Case values. Their times are UTC and the row
    prints Dublin's, an hour ahead through the summer.
    """

    # The horizon every row here is read against, well past each record's end
    HORIZON = "2026-09-05T05:00"

    def html(self, record):
        return render._case_html(record, self.HORIZON)

    @staticmethod
    def record(**over):
        return render.Case(
            id="1",
            location="Glasnevin",
            planned=0,
            customers=17,
            start="2026-08-24T10:46",
            end="2026-08-24T14:32",
            end_src="restored",
            reason="",
            chain=[],
            updates=[],
            est="2026-08-24T15:00",
            ongoing=0,
        )._replace(**over)

    def test_a_confirmed_restore_says_how_long_and_how_it_landed(self):
        html = self.html(self.record())
        self.assertIn(
            "17 customers affected · began Mon 24 Aug, 11:46 · "
            "restored 15:32 (3 h 46 min) · 28 min earlier than ESB estimated",
            html,
        )
        # the duration belongs to the phrase naming the end it measures
        self.assertNotIn('class="when"', html)

    def test_a_restore_past_the_estimate_says_later(self):
        html = self.html(self.record(est="2026-08-24T13:00"))
        self.assertIn("restored 15:32 (3 h 46 min) · 1 h 32 min later than ESB estimated", html)

    def test_an_estimate_all_but_met_is_not_worth_a_clause(self):
        # Inside five minutes either way, "3 min earlier" is noise dressed as
        # a finding. 5% of restored faults land there.
        html = self.html(self.record(est="2026-08-24T14:35"))
        self.assertIn("restored 15:32 (3 h 46 min)", html)
        self.assertNotIn("than ESB estimated", html)

    def test_an_end_on_a_later_day_names_the_day(self):
        html = self.html(self.record(end="2026-08-25T01:10", est=None))
        self.assertIn("restored Tue 25 Aug, 02:10", html)

    def test_the_day_is_dublins_not_utcs(self):
        # 23:30 UTC is 00:30 the next morning in Dublin in August.
        html = self.html(self.record(end="2026-08-24T23:30", est=None))
        self.assertIn("restored Tue 25 Aug, 00:30", html)

    def test_winter_times_are_utc_already(self):
        html = self.html(self.record(start="2026-12-01T10:46", end="2026-12-01T14:32", est=None))
        self.assertIn("began Tue 1 Dec, 10:46 · restored 14:32 (3 h 46 min)", html)

    def test_a_span_across_the_clock_change_is_the_real_one(self):
        # Clocks go back at 02:00 on 25 October: 00:30 to 03:30 on the wall is
        # four hours, and the span says so because it is taken in UTC.
        html = self.html(self.record(start="2026-10-24T23:30", end="2026-10-25T03:30", est=None))
        self.assertIn("began Sun 25 Oct, 00:30 · restored 03:30 (4 h)", html)

    def test_an_unconfirmed_fault_end_says_what_is_missing(self):
        # "not confirmed" left a reader guessing whether the estimate or the
        # outage was the unconfirmed thing. Name the missing record instead.
        html = self.html(self.record(end="2026-08-24T15:00", end_src="estimated", est=None))
        self.assertIn("expected back by 16:00 (about 4 h) · no restore time published", html)
        self.assertNotIn("not confirmed", html)

    def test_a_last_sighting_reads_as_a_span_not_a_timestamp(self):
        # "last seen out at 14:32" made a reader subtract two clock times
        html = self.html(self.record(end="2026-08-24T14:32", end_src="listed", est=None))
        self.assertIn("off for about 4 h · no restore time published", html)
        self.assertNotIn("last seen out", html)

    def test_a_very_short_unconfirmed_span_reads_as_a_bound(self):
        # A listed end 5 minutes after the start is a lower bound; "about
        # 30 min" would contradict the timestamps on the same card.
        html = self.html(self.record(end="2026-08-24T10:51", end_src="listed", est=None))
        self.assertIn("off for under 30 min", html)

    def test_a_planned_outage_wears_its_reason_in_the_tag(self):
        html = self.html(self.record(planned=1, end_src="listed", est=None, reason="new connections"))
        self.assertIn('<span class="tag tag-p">Planned · new connections</span>', html)

    def test_a_planned_outage_with_no_reason_just_says_planned(self):
        # 15% of them, and nothing in the record distinguishes one: the status
        # message is the same apology on every planned outage ESB publishes.
        html = self.html(self.record(planned=1, end_src="listed", est=None))
        self.assertIn('<span class="tag tag-p">Planned</span>', html)

    def test_planned_works_delisted_early_are_not_seen_out(self):
        # 928 of 1,318 planned events end this way, and what was measured is
        # time on ESB's list, not time off supply
        html = self.html(self.record(planned=1, end_src="listed", est=None))
        self.assertIn("listed for about 4 h · no end time published", html)
        self.assertNotIn("seen out", html)
        self.assertNotIn("off for", html)

    def test_planned_works_read_as_a_schedule_not_a_failed_promise(self):
        html = self.html(self.record(planned=1, end="2026-08-24T15:00", end_src="estimated", est=None))
        self.assertIn("scheduled until 16:00 (4 h 14 min)", html)
        self.assertNotIn("not confirmed", html)

    # Still listed at the last poll: the delisted wording read as an ending.

    def test_a_live_fault_says_it_is_still_out_not_how_long_it_was(self):
        html = self.html(self.record(end="2026-09-05T05:00", end_src="listed", est=None, ongoing=1))
        self.assertIn("still out when last checked · no estimate published", html)
        self.assertNotIn("off for", html)
        self.assertNotIn("no restore time published", html)

    def test_a_live_fault_with_an_estimate_ahead_says_when(self):
        html = self.html(
            self.record(
                start="2026-09-05T03:25",
                end="2026-09-05T05:00",
                end_src="listed",
                est="2026-09-05T07:30",
                ongoing=1,
            )
        )
        self.assertIn("still out when last checked · expected back by 08:30", html)

    def test_an_estimate_between_the_sighting_and_the_horizon_has_passed(self):
        # Last seen 04:30 UTC, estimate 04:45, data to 05:00: the time has passed.
        html = self.html(
            self.record(
                start="2026-09-05T03:25",
                end="2026-09-05T04:30",
                end_src="listed",
                est="2026-09-05T04:45",
                ongoing=1,
            )
        )
        self.assertIn("past ESB's estimate of 05:45", html)
        self.assertNotIn("expected back", html)

    def test_a_live_fault_past_its_estimate_says_so(self):
        # the estimate passed while it was still listed, so the model ended it there
        html = self.html(
            self.record(
                start="2026-09-04T22:06",
                end="2026-09-05T00:15",
                end_src="estimated",
                est="2026-09-05T00:15",
                ongoing=1,
            )
        )
        self.assertIn(
            "still out when last checked · past ESB's estimate of Sat 5 Sep, 01:15",
            html,
        )
        self.assertNotIn("expected back", html)

    def test_live_planned_works_keep_their_schedule(self):
        # A listing is not an observed outage, so "still out" would overclaim.
        html = self.html(
            self.record(
                planned=1,
                start="2026-09-02T08:22",
                end="2026-09-05T05:00",
                end_src="listed",
                est="2026-09-09T17:00",
                ongoing=1,
            )
        )
        self.assertIn(
            "scheduled until Wed 9 Sep, 18:00 (7 days) · still listed when last checked",
            html,
        )
        self.assertNotIn("listed for", html)

    def test_live_planned_works_with_no_schedule_say_they_are_listed(self):
        html = self.html(self.record(planned=1, end_src="listed", est=None, ongoing=1))
        self.assertIn("still listed when last checked · no end time published", html)

    def test_esbs_shouted_reasons_come_out_readable(self):
        self.assertEqual(model.reason_label("IMPROVE QUALITY OF SUPPLY"), "supply quality")
        self.assertEqual(model.reason_label("DIVERT AN OVERHEAD LINE"), "line diversion")
        self.assertEqual(model.reason_label(""), "")
        # a seventh reason renders as itself rather than vanishing
        self.assertEqual(model.reason_label("REPLACE A POLE"), "replace a pole")

    def test_planned_timeline_rows_match_the_schedule_wording(self):
        rows = [
            ["began", "2026-08-24T10:46", 40],
            ["update", "2026-08-24T12:00", 12],
            ["estimated", "2026-08-24T15:00", None],
        ]
        html = render._updates_html(rows, planned=True)
        self.assertIn("<b>Scheduled end</b>", html)
        self.assertNotIn("Estimated restore", html)
        rows[-1][0] = "listed"
        self.assertIn("<b>Last listed</b>", render._updates_html(rows, planned=True))
        # Fault timelines keep the fault wording.
        self.assertIn("<b>Last seen still out</b>", render._updates_html(rows))

    def test_span_hm_never_shows_a_decimal(self):
        self.assertEqual(render._span_hm(0.5), "30 min")
        self.assertEqual(render._span_hm(3 + 46 / 60), "3 h 46 min")
        self.assertEqual(render._span_hm(4.0), "4 h")
        self.assertEqual(render._span_hm(4.24, about=True), "about 4 h")
        self.assertEqual(render._span_hm(0.1, about=True), "under 30 min")
        self.assertEqual(render._span_hm(0.4, about=True), "about 30 min")
        self.assertEqual(render._span_hm(72), "3 days")

    def test_span_hm_switches_to_days_on_the_rounded_value(self):
        self.assertEqual(render._span_hm(47.999), render._span_hm(48))
        self.assertEqual(render._span_hm(47.8, about=True), "about 2 days")
        self.assertEqual(render._span_hm(47 + 59 / 60), "47 h 59 min")

    def test_customer_figures_round_to_their_real_precision(self):
        self.assertEqual(render._approx(32069), 32000)
        self.assertEqual(render._approx(9432), 9400)
        self.assertEqual(render._approx(151678), 152000)


class TestTheFiveDayGate(unittest.TestCase):
    """The gate that empties the whole site for the first five days of a month.
    It takes no county, which is the property the page leans on when it says so
    once above the list instead of in 26 chips."""

    def test_it_measures_calendar_coverage_not_days_with_faults(self):
        """Nothing in it counts an outage. A quiet county and a battered one
        clear it on the same date."""
        # Dublin's midnight on the 6th, which is 23:00 UTC on the 5th
        self.assertIsNotNone(model.days_gate("2026-09", datetime(2026, 9, 5, 22, 59, tzinfo=UTC)))
        self.assertIsNone(model.days_gate("2026-09", datetime(2026, 9, 5, 23, 0, tzinfo=UTC)))

    def test_it_opens_five_days_after_the_window_not_the_month(self):
        """A month the collector joined part-way through is judged from where it
        started watching, not from the 1st."""
        self.assertEqual(
            model.days_gate("2026-07", datetime(2026, 8, 1, tzinfo=UTC)),
            model.COLLECTION_START + timedelta(days=model.MIN_GRADED_DAYS),
        )

    def test_a_month_caught_too_late_never_opens(self):
        """July holds two hours and is over. The caller has to check the date
        against the month, or it promises a grade that can never arrive."""
        when = model.days_gate("2026-07", datetime(2026, 9, 1, tzinfo=UTC))
        self.assertGreater(when, model.month_end("2026-07"))


class TestDublinDisplay(SiteModelCase):
    """Stored in UTC, cut and printed on Dublin's clock."""

    def test_a_fault_just_after_dublins_midnight_colours_that_day(self):
        # 23:10-23:50 UTC on the 12th is 00:10-00:50 on the 13th in Dublin
        self.observe(
            detail(
                "1",
                numCustAffected=200000,
                outageType="Restored",
                startTime="13/08/2026 00:10",
                restoreTime="13/08/2026 00:50",
            ),
            datetime(2026, 8, 12, 23, 30, tzinfo=UTC),
        )
        self.poll(datetime(2026, 8, 14, 6, tzinfo=UTC))
        outages, _, index = self.load()
        cells = model.county_month(outages, "Dublin", index.customers["Dublin"], "2026-08", NOW, self.until)["cells"]
        self.assertEqual(cells[11], "0")
        self.assertNotEqual(cells[12], "0")

    def test_a_timeline_row_prints_dublins_time(self):
        line = render._update_line(["update", "2026-08-24T14:15", 40], False)
        self.assertIn("<time>24 Aug, 15:15</time>", line)

    def test_a_fault_spot_of_one_customer_is_singular(self):
        card = render._spots_html([render.Spot("Skerries Road", 2, 1)], "31 July 2026")
        self.assertIn("up to 1 customer<", card)

    def test_one_customer_still_off_is_singular(self):
        line = render._update_line(["update", "2026-08-24T14:15", 1], False)
        self.assertIn("1 customer still off", line)

    def test_the_caveat_names_dublins_day(self):
        until = datetime(2026, 9, 9, 23, 30, tzinfo=UTC)
        self.assertEqual(render._month_watched("2026-09", until), "to 10 Sep")

    def test_a_month_the_data_has_not_reached_says_so(self):
        # built at 00:20 on 1 October in Dublin, from data to 23:45 the night before
        until = datetime(2026, 9, 30, 22, 45, tzinfo=UTC)
        self.assertEqual(render._month_watched("2026-10", until), "no data yet")
        self.assertEqual(render._month_watched("2026-09", until), "to 30 Sep")

    def test_the_app_reads_no_data_yet_from_the_payload_everywhere(self):
        page = (Path(model.__file__).parent / "site.html").read_text()
        self.assertIn("function noDataYet(ym) { return D.nodata.indexOf(ym) >= 0; }", page)
        # "so far" belongs to the newest listed month only, and only once data reaches it
        self.assertIn("var partial = curMonth === D.months[D.months.length - 1] && !noDataYet(curMonth)", page)
        for surface in (
            '(isAwaitingData ? "no data yet" :',  # national headline
            'esc(noDataYet(curMonth) ? "–" : value)',  # national and county tiles
            '(isAwaitingData ? "–" : monthStats ? monthStats.faults : 0)',  # county rows
            '"No data yet for " + monthLabelLong(curMonth)',  # county list
            'if (noDataYet(ym)) return "There is no data yet for "',  # gate sentence
        ):
            self.assertIn(surface, page)

    def test_a_horizon_on_the_stroke_of_midnight_has_watched_none_of_the_month(self):
        until = datetime(2026, 9, 30, 23, 0, tzinfo=UTC)  # 00:00 on 1 October in Dublin
        data = render.build([], model.SmallAreaIndex.load(), until, until)[0]
        self.assertEqual((data["observed_month"], data["nodata"]), ("2026-09", ["2026-10"]))
        self.assertEqual(render._month_watched("2026-10", until), "no data yet")
        self.assertEqual(render.ungraded_reason("2026-10", until), "There is no data yet for October 2026")

    def test_the_horizon_is_shown_and_filed_in_dublin(self):
        until = datetime(2026, 8, 31, 23, 30, tzinfo=UTC)
        data = render.build([], model.SmallAreaIndex.load(), until, until)[0]
        self.assertEqual(data["observed_month"], "2026-09")
        self.assertEqual(data["observed"], "Tue 1 Sep, 00:30")

    def test_the_app_prints_through_the_same_conversion(self):
        # the JS mirror has no runner in CI, so its call sites are held here
        page = (Path(model.__file__).parent / "site.html").read_text()

        def body(name):
            return page.split(f"function {name}(", 1)[1].split("\nfunction ", 1)[0]

        self.assertIn("ts = local(ts); ref = local(ref);", body("whenAt"))
        self.assertIn("local(record.start)", body("caseHtml"))
        self.assertIn("when(local(update.when))", body("updateLine"))
        self.assertIn('timeZone: "Europe/Dublin"', page)
        self.assertIn("D.observed_month === curMonth", page)


class TestAMonthTheDataHasNotReached(SiteModelCase):
    def test_a_restore_published_past_the_horizon_is_not_counted_in_it(self):
        # listed at 22:45 UTC on 30 Sep, with ESB naming a restore at 00:30 on
        # 1 October, which is after the data stops
        seen = datetime(2026, 9, 30, 22, 45, tzinfo=UTC)
        self.observe(
            detail(
                "1",
                outageType="Restored",
                startTime="30/09/2026 21:00",
                restoreTime="01/10/2026 00:30",
            ),
            seen,
        )
        self.poll(seen)
        outages, _, index = self.load(datetime(2026, 10, 1, 0, 20, tzinfo=UTC))
        now = datetime(2026, 10, 1, 0, 20, tzinfo=UTC)
        month_stats = model.county_month(outages, "Dublin", index.customers["Dublin"], "2026-10", now, self.until)
        self.assertEqual((month_stats["faults"], month_stats["planned"]), (0, 0))
        data = render.build(outages, index, now, self.until)[0]
        national = data["national"]["2026-10"]
        self.assertEqual((national.faults, national.planned), (0, 0))
        self.assertNotIn("2026-10", render.shard(outages, ["2026-09", "2026-10"], self.until))


class TestTheCountyTableForAMonthWithNoData(unittest.TestCase):
    def test_the_row_has_a_cell_per_column_and_shows_no_zeros(self):
        import re

        until = datetime(2026, 9, 30, 22, 45, tzinfo=UTC)
        now = datetime(2026, 9, 30, 23, 20, tzinfo=UTC)  # 00:20 on 1 October
        index = model.SmallAreaIndex.load()
        data, _, months, _ = render.build([], index, now, until)
        table = render._county_months_html("Dublin", data, months, until)
        heads = len(re.findall(r'<th scope="col"', table))
        rows = re.findall(r"<tr>(.*?)</tr>", table.split("</thead>")[1])
        october = next(r for r in rows if "October 2026" in r)
        for row in rows:
            self.assertEqual(row.count("<th") + row.count("<td"), heads, row[:60])
        self.assertIn("no data yet", october)
        self.assertIn("gradechip", october)
        self.assertNotIn(">0<", october)
        self.assertNotIn("2026-10", data["daygate"])


class TestTheBuildClock(unittest.TestCase):
    def test_an_offset_is_converted_not_dropped(self):
        from esb_site.__main__ import parse_now

        expect = datetime(2026, 9, 24, 9, 0, tzinfo=UTC)
        self.assertEqual(parse_now("2026-09-24T10:00:00+01:00"), expect)
        self.assertEqual(parse_now("2026-09-24T09:00:00Z"), expect)
        self.assertEqual(parse_now("2026-09-24T09:00:00"), expect)


class TestTheAppScript(unittest.TestCase):
    """CI runs no JS, so what matters about these call sites is held as text."""

    page = (Path(model.__file__).parent / "site.html").read_text()

    def test_no_name_is_spliced_into_an_inline_handler(self):
        self.assertNotIn("onclick=\"go(\\''", self.page)
        self.assertIn("data-county=\"' + esc(row.name)", self.page)
        # and something still listens, or no row opens its county
        self.assertIn('getElementById("list").addEventListener("click"', self.page)
        self.assertIn('go(row.getAttribute("data-county"))', self.page)

    def test_a_malformed_link_cannot_throw_out_of_route(self):
        route = self.page.split("function route(", 1)[1].split("\nfunction ", 1)[0]
        self.assertIn("try { curCounty = match ? decodeURIComponent(match[1])", route)

    def test_storm_days_are_hatched_and_the_prose_states_the_cut(self):
        self.assertIn('(storm ? " storm" : "")', self.page)
        self.assertIn(f"a day with {model.STORM_FAULTS} or more faults", self.page)
