"""Cross-checks against ESB Networks' own published figures, on the real corpus.

This is the most valuable file in the site's test suite. Everything else checks
that the arithmetic does what it was told; this checks that what it was told
bears any relation to reality, by comparing the numbers this pipeline derives
against the ones ESB reports to the regulator.

It needs the collected data, which lives in a separate repository. Locally,
point ESB_DATA_DIR at a checkout of it and run `esb_outages rebuild` first; CI
checks it out and always runs these.
"""

from __future__ import annotations

import calendar
import os
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path

import statusui

from esb_site import model, render

DATA_DIR = Path(os.environ.get("ESB_DATA_DIR", "data"))
DB_PATH = DATA_DIR / "esb.db"

# Published by ESB Networks for 2024, unplanned and excluding storm days.
ESB_CI = model.ESB_NATIONAL_CI
ESB_CAIDI = model.ESB_NATIONAL_MINUTES_LOST / ESB_CI  # 85 minutes per interrupted customer


@unittest.skipUnless(
    DB_PATH.exists(),
    f"no database at {DB_PATH}; set ESB_DATA_DIR and run `esb_outages rebuild`",
)
class NationalCase(unittest.TestCase):
    """Loaded once: replaying the corpus for each test would dominate the run."""

    @classmethod
    def setUpClass(cls):
        cls.index = model.SmallAreaIndex.load()
        # The clock is pinned so the assertions do not drift as the corpus grows
        # past them; it moves forward when the reference window is widened.
        cls.now = datetime(2026, 8, 17, 9, 0, tzinfo=UTC)
        cls.outages, cls.unplaced, cls.until = model.load_outages(DB_PATH, cls.index, cls.now)
        # The window ends where the data does, not where the clock is, which is
        # the window the site publishes against.
        cls.lo, cls.hi = model.COLLECTION_START, cls.until
        cls.faults = [o for o in cls.outages if not o.planned]
        # ESB's published figures leave storm days out, so the comparisons do too.
        cls.storms = model.storm_days(cls.outages)
        cls.calm = model.off_storm_days(cls.faults, cls.storms)
        # Only outages that began inside the window can be counted as
        # interruptions, or the rate is inflated by ones already under way.
        cls.started = [o for o in cls.calm if o.start >= cls.lo]

    @property
    def years(self):
        return (self.hi - self.lo).total_seconds() / (365 * 86400)

    def national_minutes_lost(self):
        return model.national_minutes_lost(self.calm, self.until)

    def national_ci(self):
        return sum(o.customers for o in self.started) / model.NATIONAL_CUSTOMERS / self.years

    def test_every_outage_is_placed_in_a_county(self):
        self.assertEqual(self.unplaced, 0)
        self.assertEqual(len({o.county for o in self.outages}), 26)

    def test_the_storm_is_found_and_no_calm_day_is(self):
        settled = {d for d in self.storms if d <= "2026-10-01"}
        self.assertEqual(settled, {"2026-09-29", "2026-09-30"})

    def test_duration_per_interrupted_customer_matches_esb(self):
        """The strongest evidence that the timing model is right.

        CAIDI is CML divided by CI, so it cancels the customer-count bias
        entirely and leaves only the clock. Landing inside this bound of ESB's
        own figure is what licenses this site to talk about durations.
        """
        customer_minutes_lost = sum(o.customer_minutes_lost(self.lo, self.hi) for o in self.calm)
        caidi = customer_minutes_lost / sum(o.customers for o in self.started)
        self.assertAlmostEqual(caidi, ESB_CAIDI, delta=25.0, msg=f"CAIDI {caidi:.1f} min")

    def test_the_customer_count_bias_is_where_we_left_it(self):
        """PowerCheck reports more interrupted customers than ESB settles on.

        Nothing here can fix that - it is the feed's own figure - which is why
        the grade is a share of customers rather than a count of them, so the
        bias appears above and below the line and cancels. This test exists to
        notice if the bias moves, because the CML figure the page reports beside
        the grade is not immune to it. See notes/grading.md.
        """
        ratio = self.national_ci() / ESB_CI
        self.assertGreater(ratio, 1.0, f"CI ratio {ratio:.2f}")
        self.assertLess(ratio, 2.0, f"CI ratio {ratio:.2f}")

    def test_one_esb_event_is_one_row(self):
        """ESB opens a new id per scope change; unmerged they inflate everything."""
        merged = [o for o in self.outages if len(o.ids) > 1]
        self.assertGreater(len(merged), 0)
        ids = sum(len(o.ids) for o in self.outages)
        self.assertGreater(ids, len(self.outages))
        # Faults only: 12 is tight against a maximum of 7, and this is the half
        # where an over-merge moves the grade. A planned ceiling loose enough to
        # hold a staged job (21 ids at Ramstown) would catch nothing, and the
        # merge key is one rule for both kinds. See notes/grading.md.
        self.assertLess(max(len(o.ids) for o in self.faults), 12)

    def test_national_restoration_is_near_but_under_esbs_aim(self):
        """The grade's own scale, sanity-checked against lived experience.

        Ireland's supply is good: nearly every fault is cleared the same day. If
        this ever reads far below the band, suspect the duration model before
        concluding the network fell over.
        """
        judged = [o for o in self.faults if self.lo <= o.start < self.hi and not o.ongoing]
        judged_customers = sum(o.customers for o in judged)
        within_customers = sum(o.customers for o in judged if o.minutes / 60.0 <= model.CHARTER_TARGET_HOURS)
        share = 100.0 * within_customers / judged_customers
        self.assertGreater(share, 75.0, f"{share:.1f}% back inside 4h")
        self.assertLessEqual(share, 100.0)

    def test_esb_keeps_most_of_its_estimates(self):
        """ESB names a restore time on nearly every fault and keeps most of
        them. A share far outside this band means the estimate or the restore
        time is being read wrongly, not that ESB changed overnight."""
        judged = [o for o in self.faults if o.start >= self.lo and not o.ongoing]
        share, estimates = model.estimate_share(judged)
        restored = sum(1 for o in judged if o.end_src == "restored")
        self.assertGreater(estimates / restored, 0.9, "most restored faults carry an estimate")
        self.assertGreater(share, 50.0, f"{share:.1f}% of estimates kept")
        self.assertLess(share, 95.0, f"{share:.1f}% of estimates kept")

    def test_almost_nothing_reaches_the_compensation_threshold(self):
        """24 hours is where the charter starts paying out, storms exempt. It
        should be rare."""
        over = [o for o in self.calm if o.minutes / 60.0 > model.CHARTER_COMPENSATION_HOURS]
        self.assertLess(len(over) / len(self.calm), 0.01)

    def test_national_minutes_lost_tracks_the_bias_and_nothing_else(self):
        """CML should be off by the same factor CI is, and no more.

        If CML drifts away from CI's ratio, the durations have moved - which is
        a real finding, not a rounding error.
        """
        minutes_lost_ratio = self.national_minutes_lost() / model.ESB_NATIONAL_MINUTES_LOST
        ci_ratio = self.national_ci() / ESB_CI
        self.assertAlmostEqual(
            minutes_lost_ratio,
            ci_ratio,
            delta=0.35,
            msg=f"CML {minutes_lost_ratio:.2f}x vs CI {ci_ratio:.2f}x",
        )

    def test_grades_are_spread_across_the_bands(self):
        """A scale on which every county scores the same is not a scale."""
        grades = {
            model.county_month(self.outages, c, self.index.customers[c], "2026-08", self.now, self.until)["grade"]
            for c in self.index.counties
        }
        self.assertGreaterEqual(len(grades - {None}), 4, f"grades seen: {sorted(grades - {None})}")

    def test_the_payload_row_matches_what_the_model_produces(self):
        """Guards the positional stats row the templates index into."""
        row = render.build(self.outages, self.index, self.now, self.until)[0]["stats"]["Dublin"]["2026-08"]
        cells, grade, within, minutes_lost, faults, planned, hit, over, est_kept, estimates = row
        month = model.county_month(
            self.outages,
            "Dublin",
            self.index.customers["Dublin"],
            "2026-08",
            self.now,
            self.until,
        )
        # A month's row is on a month's clock: `minutes_lost_month`, not the annualised
        # rate, which the page only quotes where it names ESB's yearly figure.
        self.assertEqual(minutes_lost, round(month["minutes_lost_month"], 1))
        self.assertGreater(month["minutes_lost_annualised"], minutes_lost)
        self.assertEqual(len(cells), 31)
        self.assertIn(grade, set("ABCDEF") | {None})
        self.assertTrue(within is None or 0 <= within <= 100)
        self.assertGreater(faults, 0)
        self.assertEqual(estimates, month["estimates"])
        self.assertTrue(est_kept is None or 0 <= est_kept <= 100)

    def test_the_page_quotes_the_figures_this_suite_derives(self):
        """The CML explainer argues from four numbers; they have to be true.

        This class computes CI and CAIDI independently of the model, which is
        the point: if the paragraph and this suite ever disagree, the page is
        making a claim the tests do not support.
        """
        compare = render.build(self.outages, self.index, self.now, self.until)[0]["compare"]
        customer_minutes_lost = sum(o.customer_minutes_lost(self.lo, self.hi) for o in self.calm)
        caidi = customer_minutes_lost / sum(o.customers for o in self.started)
        window = (self.hi - self.lo).total_seconds() / 60.0
        minutes_lost = customer_minutes_lost / model.NATIONAL_CUSTOMERS * model.MINUTES_PER_YEAR / window
        self.assertEqual(compare["minutes_lost"], round(minutes_lost, 1))
        self.assertEqual(compare["caidi"], round(caidi))
        self.assertEqual(compare["esb_caidi"], round(ESB_CAIDI))
        self.assertEqual(compare["bias"], round((self.national_ci() / ESB_CI - 1) * 100))
        # The sentence reads "counts about N% more", so the sign has to hold.
        self.assertGreater(compare["bias"], 0)

    def test_the_disclosure_stays_the_exception(self):
        """The whole design rests on most outages being short enough to show."""
        timelines = [model.timeline(o.start, o.end, o.end_src, o.segments) for o in self.outages]
        inline = sum(1 for rows in timelines if len(rows) <= model.INLINE_UPDATES)
        self.assertGreater(inline / len(self.outages), 0.90)


@unittest.skipUnless(DB_PATH.exists(), f"no database at {DB_PATH}")
class PayloadCase(unittest.TestCase):
    """The 500 KB budget, enforced rather than hoped for."""

    @classmethod
    def setUpClass(cls):
        index = model.SmallAreaIndex.load()
        now = datetime(2026, 8, 17, 9, 0, tzinfo=UTC)
        outages, _, until = model.load_outages(DB_PATH, index, now)
        cls._tmp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls._tmp.name)
        (cls.dir / "data.js").write_text("window.ESB_DATA = {};")  # a build from before
        cls.data = render.write(cls.dir, outages, index, now, until)

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def test_initial_load_is_inside_the_budget(self):
        total, report = render.size_report(self.dir)
        self.assertLess(total, statusui.INITIAL_BUDGET, f"\n{report}")

    def test_the_budget_counts_the_payload_because_it_is_in_the_page(self):
        self.assertFalse((self.dir / "data.js").exists())
        page = (self.dir / "index.html").read_text(encoding="utf-8")
        self.assertIn(render._inline_data(self.data), page)

    def test_the_payload_carries_no_per_outage_records(self):
        """The budget holds only because individual outages live in the shards.

        A failure here means something started copying cases into the payload, which
        is the one change that would put the front page on a path to breaking
        the budget as the archive grows.
        """
        self.assertEqual(
            set(self.data),
            {
                "generated",
                "observed",
                "observed_iso",
                "observed_month",
                "nodata",
                "stale_hours",
                "partial",
                "daygate",
                "storms",
                "compare",
                "start",
                "months",
                "esb",
                "counties",
                "customers",
                "stats",
                "national",
            },
        )

    def test_every_county_has_a_page_and_a_shard(self):
        for county in self.data["counties"]:
            slug = render.slug(county)
            self.assertTrue((self.dir / "c" / f"{slug}.csv").exists(), county)
            self.assertTrue((self.dir / "c" / f"{slug}.html").exists(), county)
            # Written even for a county with nothing in it, so the loader never
            # has to tell a 404 apart from a quiet county.
            self.assertTrue((self.dir / "h" / f"{slug}.js").exists(), county)

    def test_day_cells_are_one_character_per_day(self):
        for county, months in self.data["stats"].items():
            for ym, row in months.items():
                _, days = calendar.monthrange(int(ym[:4]), int(ym[5:7]))
                self.assertEqual(len(row.cells), days, f"{county} {ym}")
                self.assertTrue(set(row.cells) <= set("01234589"), f"{county} {ym}: {row.cells}")


if __name__ == "__main__":
    unittest.main()
