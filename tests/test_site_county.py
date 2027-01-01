"""What a county page publishes, on synthetic outages.

The county page is the site's indexable surface: a reader arriving from a search
result is handed this and nothing else, and unlike the app it has to say
everything without a payload. These guard what it carries.

Built through the same Store the collector writes, so the page is exercised
against the pipeline rather than against a hand-made shard - except where a
hand-made one is the clearer statement of the rule, which is the cap.
"""

from __future__ import annotations

import csv
import io
import re
import unittest
from datetime import UTC, datetime

import statusui

from esb_site import model, render
from tests.helpers import text_of
from tests.test_site_model import SiteModelCase, detail

# Late enough that July, August and September are all in the month list, and
# past the horizon a September poll sets.
SEPT = datetime(2026, 9, 20, 0, 0, 0, tzinfo=UTC)


class CountyPageCase(SiteModelCase):
    """Renders Dublin, which is where `detail()`'s coordinates land."""

    def render_county(self, now=SEPT, county="Dublin"):
        outages, _, index = self.load(now)
        data, by_county, months, _ = render.build(outages, index, now, self.until)
        by_month = render.shard(by_county.get(county, []), months, self.until)
        self.months = months
        return render.county_page(county, data, by_month, months, self.until, index.counties)

    def column(self, page, month, heading):
        """One cell of the month table, found by its heading rather than its
        position, so a column added beside it cannot silently shift this one."""
        heads = re.findall(r'<th scope="col"[^>]*>([^<]*)</th>', page)
        row = re.search(rf'<th scope="row">{month}.*?</th>(.*?)</tr>', page).group(1)
        cells = re.findall(r"<td>(.*?)</td>", row)
        # the first heading is the row's own <th>, which is not a <td>
        return cells[heads.index(heading) - 1]


class TestTheSubjectIsACounty(CountyPageCase):
    def test_the_title_names_the_county_and_never_a_month(self):
        """The whole reason the page grew past one month. A title carrying
        "August 2026" made the URL's subject change under it every time the
        month rolled over, which is the one thing a permalink must not do."""
        self.observe(detail("1"), datetime(2026, 8, 10, 10, 0, tzinfo=UTC))
        self.poll(datetime(2026, 9, 1, 0, 0, tzinfo=UTC), n_listed=1)
        page = self.render_county()
        title = re.search(r"<title>([^<]*)</title>", page).group(1)
        self.assertEqual(title, "Power outages in County Dublin")
        for name in statusui.MONTH_NAMES:
            self.assertNotIn(name, title)

    def test_the_description_counts_the_whole_archive(self):
        """A search snippet that describes one month describes the wrong thing."""
        self.observe(detail("1"), datetime(2026, 8, 10, 10, 0, tzinfo=UTC))
        self.observe(
            detail(
                "2",
                outageType="Planned",
                startTime="02/09/2026 09:00",
                estRestoreTime="02/09/2026 17:00",
            ),
            datetime(2026, 9, 2, 10, 0, tzinfo=UTC),
        )
        self.poll(datetime(2026, 9, 3, 0, 0, tzinfo=UTC), n_listed=2)
        desc = re.search(r'name="description" content="([^"]*)"', self.render_county())
        self.assertIn("1 fault and 1 planned power cut", desc.group(1))
        self.assertIn("since", desc.group(1))


class TestTheMonthBoundary(CountyPageCase):
    def test_an_outage_spanning_two_months_is_listed_once(self):
        """A shard files an outage under every month it overlaps - that is what
        keeps the app's row count matching its tiles. Flattening one for the
        page without folding those back would print the same fault twice."""
        self.observe(
            detail(
                "1",
                startTime="31/08/2026 22:00",
                estRestoreTime="01/09/2026 02:00",
                restoreTime="01/09/2026 02:00",
            ),
            datetime(2026, 9, 1, 3, 0, tzinfo=UTC),
        )
        self.poll(datetime(2026, 9, 2, 0, 0, tzinfo=UTC), n_listed=1)
        outages, _, index = self.load(SEPT)
        data, by_county, months, _ = render.build(outages, index, SEPT, self.until)
        by_month = render.shard(by_county.get("Dublin", []), months, self.until)

        listings = sum(len(v) for v in by_month.values())
        self.assertEqual(listings, 2, "the fixture must actually straddle the boundary")

        page = render.county_page("Dublin", data, by_month, months, self.until, index.counties)
        self.assertEqual(page.count('<div class="case" id="o1"'), 1)

    def test_cases_are_ordered_by_when_they_began(self):
        """Newest first across the whole archive, not month block by month block:
        a boundary spanner is filed under the later month but began in the
        earlier one, and it belongs where its start puts it."""
        self.observe(
            detail(
                "old",
                startTime="31/08/2026 22:00",
                estRestoreTime="01/09/2026 02:00",
                restoreTime="01/09/2026 02:00",
                location="Spanner",
            ),
            datetime(2026, 9, 1, 3, 0, tzinfo=UTC),
        )
        self.observe(
            detail(
                "new",
                startTime="05/09/2026 09:00",
                estRestoreTime="05/09/2026 11:00",
                restoreTime="05/09/2026 11:00",
                location="Later",
            ),
            datetime(2026, 9, 5, 12, 0, tzinfo=UTC),
        )
        self.poll(datetime(2026, 9, 6, 0, 0, tzinfo=UTC), n_listed=2)
        page = self.render_county()
        self.assertLess(page.index("Later"), page.index("Spanner"))


class TestTheMonthTable(CountyPageCase):
    def setUp(self):
        super().setUp()
        self.observe(detail("1"), datetime(2026, 8, 10, 10, 0, tzinfo=UTC))
        self.poll(datetime(2026, 9, 10, 0, 0, tzinfo=UTC), n_listed=1)
        self.page = self.render_county()

    def test_a_grade_chip_carries_its_band(self):
        """The footer used to spell the bands out. It does not any more, so the
        chip has to, and the two copies of the wording - here and in the app's
        JS - have to agree."""
        # this fixture county is ungraded every month, which is the chip the
        # page can show; the lettered ones come off the helper
        self.assertIn("Too few faults from September 2026 have been restored to grade fairly", self.page)
        self.assertIn('title="Grade A: meets ESB', render._grade_chip("A"))
        # the heading chip is one month's letter and the card that named that
        # month is gone, so the title has to name it
        self.assertIn("Grade A in August 2026:", render._grade_chip("A", "August 2026"))
        self.assertRegex(self.page, r'<div class="chead"><span[^>]*title="Too few faults from \w+ 2026')
        app = render.SITE_HTML.read_text()
        for grade, band in render.GRADES.items():
            self.assertIn(band, app, f"site.html has drifted from GRADES[{grade}]")
        # and the row's "later than ESB estimated" line, which the share counts on
        self.assertIn(
            f"var EST_GRACE_MIN = {int(model.ESTIMATE_GRACE.total_seconds() // 60)};",
            app,
            "site.html's EST_GRACE_MIN has drifted from model.ESTIMATE_GRACE",
        )

    def test_every_band_the_model_grades_has_wording(self):
        """The wording is what a chip's title says, so a band with none is a
        letter a reader meets with no way to find out what it means."""
        self.assertEqual(list(render.GRADES), [letter for letter, _ in model.GRADE_BANDS] + ["F"])

    def test_every_month_gets_a_row_newest_first(self):
        rows = re.findall(r'<th scope="row">([A-Z][a-z]+ \d{4})', self.page)
        self.assertEqual(rows, [render.month_label(ym) for ym in reversed(self.months)])

    def test_a_month_watched_end_to_end_carries_no_caveat(self):
        """August is whole here, so a note on it would be noise."""
        august = re.search(r'<th scope="row">August 2026(.*?)</th>', self.page).group(1)
        self.assertEqual(august, "")

    def test_a_part_watched_month_says_which_part(self):
        """Collection began on 31 July and the horizon stops mid-September, so
        those two rows are built from less time than the months beside them. A
        row of zeros for two hours of July reads as a quiet month otherwise."""
        july = re.search(r'<th scope="row">July 2026(.*?)</th>', self.page).group(1)
        self.assertIn("from 31 Jul", july)
        sept = re.search(r'<th scope="row">September 2026(.*?)</th>', self.page).group(1)
        self.assertIn("to 10 Sep", sept)


class TestTheCompensationColumn(CountyPageCase):
    """The footer has said since the tiles were settled that faults past the
    charter's 24-hour mark are "counted separately on each county page". The
    payload carried the count on every row and nothing read it."""

    def test_a_fault_past_24_hours_is_counted_in_its_month(self):
        self.observe(
            detail(
                "1",
                outageType="Restored",
                startTime="09/08/2026 08:00",
                restoreTime="10/08/2026 09:00",
            ),
            datetime(2026, 8, 10, 9, 30, tzinfo=UTC),
        )
        self.observe(detail("2", location="Drumcondra"), datetime(2026, 8, 12, 9, 30, tzinfo=UTC))
        self.poll(datetime(2026, 9, 10, 0, 0, tzinfo=UTC), n_listed=1)
        page = self.render_county()
        self.assertEqual(self.column(page, "August 2026", "Over 24 h"), "1")
        self.assertEqual(self.column(page, "August 2026", "Faults"), "2")
        self.assertEqual(self.column(page, "September 2026", "Over 24 h"), "0")

    def test_the_heading_says_what_the_mark_is(self):
        """A bare "Over 24 h" beside "Faults" could be read as a duration
        column; the hover names the charter, the way "Minutes lost" does."""
        self.observe(detail("1"), datetime(2026, 8, 10, 10, 0, tzinfo=UTC))
        self.poll(datetime(2026, 9, 1, 0, 0, tzinfo=UTC), n_listed=1)
        head = re.search(r'<th scope="col" title="([^"]*)">Over 24 h</th>', self.render_county())
        self.assertIn("compensation", head.group(1))


class TestTheEstimateColumn(CountyPageCase):
    """The share of ESB's first estimates kept, beside the share back in four hours."""

    def restored(self, number, restore):
        # distinct places and starts, or the merge folds them into one event
        self.observe(
            detail(
                str(number),
                outageType="Restored",
                location=f"Place{number}",
                point={"c": f"53.3{number}858,-6.27098"},
                startTime=f"1{number}/08/2026 09:00",
                estRestoreTime=f"1{number}/08/2026 13:00",
                restoreTime=f"1{number}/08/2026 {restore}",
            ),
            datetime(2026, 8, 10 + number, 14, 0, tzinfo=UTC),
        )

    def test_the_share_is_per_outage_and_five_is_enough_to_show(self):
        for i in range(4):
            self.restored(i, "12:30")
        self.restored(4, "15:00")
        self.poll(datetime(2026, 9, 10, 0, 0, tzinfo=UTC), n_listed=0)
        page = self.render_county()
        self.assertEqual(self.column(page, "August 2026", "Restored by first estimate"), "80%")
        self.assertEqual(self.column(page, "September 2026", "Restored by first estimate"), "–")

    def test_under_five_estimates_the_cell_is_blank(self):
        for i in range(4):
            self.restored(i, "12:30")
        self.poll(datetime(2026, 9, 10, 0, 0, tzinfo=UTC), n_listed=0)
        page = self.render_county()
        self.assertEqual(self.column(page, "August 2026", "Restored by first estimate"), "–")

    def test_the_heading_says_what_counts(self):
        self.observe(detail("1"), datetime(2026, 8, 10, 10, 0, tzinfo=UTC))
        self.poll(datetime(2026, 9, 1, 0, 0, tzinfo=UTC), n_listed=1)
        head = re.search(r'<th scope="col" title="([^"]*)">Restored by first estimate</th>', self.render_county())
        self.assertIn("no later than five minutes after", head.group(1))
        self.assertIn("Blank under five", head.group(1))


class TestWhereFaultsKeepHappening(CountyPageCase):
    """The county page ranks ESB's fault locations; nothing else on the site does."""

    def fault(self, number, location, **over):
        self.observe(
            detail(
                str(number),
                location=location,
                point={"c": f"53.3{number % 10}858,-6.27098"},
                startTime=f"{1 + number:02d}/08/2026 09:00",
                **over,
            ),
            datetime(2026, 8, 1 + number, 10, 0, tzinfo=UTC),
        )

    def spots(self):
        outages, _, _ = self.load()
        return render.fault_spots([o for o in outages if o.county == "Dublin"])

    def test_ranked_by_faults_with_planned_and_one_offs_left_out(self):
        for i in range(3):
            self.fault(i, "Glasnevin", numCustAffected=50 + i)
        self.fault(3, "Marino")
        self.fault(4, "Marino")
        self.fault(5, "Santry")
        self.fault(6, "Santry", outageType="Planned")
        self.poll(datetime(2026, 9, 1, tzinfo=UTC))
        self.assertEqual(self.spots(), [("Glasnevin", 3, 52), ("Marino", 2, 100)])

    def test_the_card_caps_at_ten(self):
        for i in range(2 * (render.SPOTS + 1)):
            self.fault(i, f"Place{i // 2}")
        self.poll(datetime(2026, 9, 1, tzinfo=UTC))
        self.assertEqual(len(self.spots()), render.SPOTS)

    def test_the_card_names_spots_without_linking_them(self):
        """ESB's location names straddle Census areas, so a row must not
        pretend to be an area page."""
        for i in range(2):
            self.fault(i, "Glasnevin")
        self.poll(datetime(2026, 9, 1, tzinfo=UTC))
        outages, _, index = self.load()
        data, by_county, months, _ = render.build(outages, index, SEPT, self.until)
        page = render.county_page(
            "Dublin",
            data,
            render.shard(by_county["Dublin"], months, self.until),
            months,
            self.until,
            index.counties,
            spots=render.fault_spots(outages),
        )
        card = re.search(r"<h2>Where faults keep happening.*?</ul>", page, re.S).group(0)
        self.assertIn("<li>Glasnevin<span", card)
        self.assertIn("2 faults", card)
        self.assertNotIn("<a ", card)

    def test_esbs_bare_county_name_and_a_missing_name_are_not_spots(self):
        """ "Dublin" is ESB's string for a fault out in the country, and an
        empty location falls back to the Census area for display; ranking
        either would put an area under a heading that says these are not
        areas."""
        for i in range(2):
            self.fault(i, "Dublin")
        for i in range(2, 4):
            self.fault(i, "")
        for i in range(4, 6):
            self.fault(i, "Glasnevin")
        self.poll(datetime(2026, 9, 1, tzinfo=UTC))
        self.assertEqual([s[0] for s in self.spots()], ["Glasnevin"])

    def test_an_outage_restored_before_the_first_poll_is_not_counted(self):
        """The page lists nothing that ended before collection began, so the
        card and the CSV built from the same county list must not either."""
        self.fault(0, "Glasnevin")
        self.fault(1, "Glasnevin")
        self.observe(
            detail(
                "9",
                location="Glasnevin",
                outageType="Restored",
                startTime="31/07/2026 09:00",
                restoreTime="31/07/2026 12:00",
            ),
            datetime(2026, 7, 31, 21, 30, tzinfo=UTC),
        )
        self.poll(datetime(2026, 9, 1, tzinfo=UTC))
        outages, _, index = self.load()
        _, by_county, _, _ = render.build(outages, index, SEPT, self.until)
        self.assertEqual(len(by_county["Dublin"]), 2)
        self.assertEqual(render.fault_spots(by_county["Dublin"])[0][1], 2)
        rows = list(csv.DictReader(io.StringIO(render.county_csv(by_county["Dublin"]))))
        self.assertEqual(len(rows), 2)

    def test_no_spot_no_card(self):
        self.fault(0, "Glasnevin")
        self.poll(datetime(2026, 9, 1, tzinfo=UTC))
        self.assertEqual(self.spots(), [])
        self.assertNotIn("Where faults keep happening", self.render_county())


class TestTheCountyCsv(CountyPageCase):
    def test_one_row_per_merged_event_with_every_id(self):
        common = {"location": "Glasnevin", "startTime": "10/08/2026 10:00"}
        at = datetime(2026, 8, 10, 11, 45, tzinfo=UTC)
        self.observe(detail("1", outageType="Restored", restoreTime="10/08/2026 11:00", **common), at)
        self.observe(detail("2", outageType="Restored", restoreTime="10/08/2026 11:30", **common), at)
        self.observe(
            detail("3", location="Marino", startTime="12/08/2026 09:00"),
            datetime(2026, 8, 12, 9, tzinfo=UTC),
        )
        self.poll(datetime(2026, 9, 1, tzinfo=UTC))
        outages, _, _ = self.load()
        rows = list(csv.DictReader(io.StringIO(render.county_csv(outages))))
        self.assertEqual([r["esb_ids"] for r in rows], ["1 2", "3"])
        self.assertEqual(rows[0]["end_utc"], "2026-08-10T10:30:00Z")
        self.assertEqual(rows[0]["end_source"], "restored")
        self.assertEqual(rows[1]["type"], "fault")
        self.assertEqual(rows[1]["location"], "Marino")
        self.assertEqual(tuple(rows[0]), render.CSV_COLUMNS)

    def test_a_location_that_reads_as_a_formula_is_published_as_text(self):
        self.observe(
            detail(
                "1",
                location='=HYPERLINK("http://x","Ballina")',
                outageType="Planned",
                plannedOutageReason=" @SUM(1)",
            ),
            datetime(2026, 8, 10, 10, 0, tzinfo=UTC),
        )
        outages, _, _ = self.load(datetime(2026, 8, 20, tzinfo=UTC))
        row = next(csv.DictReader(io.StringIO(render.county_csv(outages))))
        self.assertEqual(row["location"], '\'=HYPERLINK("http://x","Ballina")')
        # an unmapped reason, behind a space a spreadsheet would trim
        self.assertTrue(row["planned_reason"].startswith("'"), row["planned_reason"])

    def test_a_formula_behind_whitespace_is_defused_too(self):
        for text in (" =1+1", "\n=1+1", "\t@x"):
            self.assertTrue(render._cell(text).startswith("'"), repr(text))
        self.assertEqual(render._cell("Ballina"), "Ballina")

    def test_the_page_links_its_csv(self):
        self.observe(detail("1"), datetime(2026, 8, 10, 10, 0, tzinfo=UTC))
        self.poll(datetime(2026, 9, 1, tzinfo=UTC), n_listed=1)
        self.assertIn('<a href="dublin.csv">', self.render_county())


class TestAnUngradedMonthSaysWhy(CountyPageCase):
    """A month is ungraded for its days or for its faults, which are not the same
    fact. The chip blamed faults for both, so the first five days of every month
    told 26 counties' readers to go looking for outages that were not the
    reason."""

    def test_a_month_under_five_days_old_names_the_date_it_is_graded_from(self):
        self.observe(detail("1"), datetime(2026, 8, 10, 10, 0, tzinfo=UTC))
        self.poll(datetime(2026, 9, 2, 20, 0, tzinfo=UTC), n_listed=1)
        page = self.render_county(now=datetime(2026, 9, 2, 20, 0, tzinfo=UTC))
        self.assertIn("September 2026 is too new to grade", page)
        self.assertIn("Grades appear from 6 September", page)
        self.assertNotIn("Too few faults from September", page)

    def test_the_reason_is_on_the_page_not_only_in_a_hover(self):
        """`title` does not exist on a touch screen, and the dash it explains is
        the first thing on the page. The five-day gate is national, so one
        sentence under the chip covers every county."""
        self.observe(detail("1"), datetime(2026, 8, 10, 10, 0, tzinfo=UTC))
        self.poll(datetime(2026, 9, 2, 20, 0, tzinfo=UTC), n_listed=1)
        page = self.render_county(now=datetime(2026, 9, 2, 20, 0, tzinfo=UTC))
        self.assertIn('<div class="ungraded">September 2026 is too new to grade.', page)
        self.assertIn("September 2026 is too new to grade", text_of(page))

    def test_a_month_that_can_never_reach_five_days_promises_no_date(self):
        """Collection opened at 21:02 on 31 July, so July holds two hours and
        the month is over. "Grades appear from 5 August" would be a lie."""
        self.observe(detail("1"), datetime(2026, 8, 10, 10, 0, tzinfo=UTC))
        self.poll(datetime(2026, 9, 10, 0, 0, tzinfo=UTC), n_listed=1)
        page = self.render_county()
        self.assertIn("Only part of July 2026 was watched, so it is not graded", page)
        self.assertNotIn("Grades appear from 5 August", page)

    def _august_with_restored(self, restored_count, still_out_count):
        horizon = datetime(2026, 8, 20, 12, 0, tzinfo=UTC)
        for i in range(restored_count + still_out_count):
            is_restored = i < restored_count
            self.observe(
                detail(
                    str(i),
                    outageType="Restored" if is_restored else "Fault",
                    point={"c": f"53.3{i}858,-6.27098"},
                    location=f"Place{i}",
                    startTime=f"1{i}/08/2026 09:00",
                    estRestoreTime=f"1{i}/08/2026 13:00",
                    restoreTime=f"1{i}/08/2026 11:00" if is_restored else "",
                ),
                horizon,
            )
        self.poll(horizon, n_listed=still_out_count)
        outages, _, index = self.load(horizon)
        rows = [outage for outage in outages if outage.county == "Dublin"]
        return model.county_month(rows, "Dublin", index.customers["Dublin"], "2026-08", horizon, self.until)

    def test_a_fault_still_out_does_not_count_towards_the_five(self):
        stats = self._august_with_restored(model.MIN_GRADED_FAULTS - 1, still_out_count=2)
        self.assertIsNone(model.days_gate("2026-08", self.until))
        self.assertEqual(stats["faults"], model.MIN_GRADED_FAULTS + 1)
        self.assertIsNotNone(stats["within"])
        self.assertIsNone(stats["grade"])
        # a bare "too few faults" would contradict the Faults column on the row
        said = render.ungraded_reason("2026-08", self.until)
        self.assertEqual(said, "Too few faults from August 2026 have been restored to grade fairly")

    def test_a_fault_from_the_month_before_does_not_count_towards_the_five(self):
        self.observe(
            detail("july", location="Elsewhere", startTime="31/07/2026 23:00", restoreTime="01/08/2026 02:00")
            | {"outageType": "Restored", "point": {"c": "53.39858,-6.27098"}},
            datetime(2026, 8, 1, 2, 0, tzinfo=UTC),
        )
        stats = self._august_with_restored(model.MIN_GRADED_FAULTS - 1, still_out_count=0)
        self.assertEqual(stats["faults"], model.MIN_GRADED_FAULTS)
        self.assertIsNone(stats["grade"])

    def test_five_restored_faults_earn_the_letter(self):
        stats = self._august_with_restored(model.MIN_GRADED_FAULTS, still_out_count=0)
        self.assertEqual(stats["grade"], "A")

    def test_a_watched_month_still_blames_its_faults(self):
        """Past five days, the county's own restored faults are the gate."""
        self.observe(detail("1"), datetime(2026, 8, 10, 10, 0, tzinfo=UTC))
        self.poll(datetime(2026, 9, 10, 0, 0, tzinfo=UTC), n_listed=1)
        page = self.render_county()
        self.assertIn(
            '<div class="ungraded">Too few faults from September 2026 have been restored to grade fairly.</div>',
            page,
        )

    def test_the_county_gates_say_so_in_the_open_too(self):
        """The day gate got this in September 2026 and the fault gate did not,
        which left eight counties on 7 September showing a dash a phone had no
        way to interrogate. Whichever gate shut, the sentence is on the page."""
        self.observe(detail("1"), datetime(2026, 8, 10, 10, 0, tzinfo=UTC))
        self.poll(datetime(2026, 9, 10, 0, 0, tzinfo=UTC), n_listed=1)
        page = self.render_county()
        self.assertIn("Too few faults from September 2026", text_of(page))

    def test_the_app_carries_the_same_sentences(self):
        """Three surfaces show the same dash - this page, the app's county view
        and its list of 26 - and the JS half writes its own copy of the wording.
        A drift leaves one of them blaming a gate the other rules out."""
        app = render.SITE_HTML.read_text()
        # one horizon per reason: inside the day gate, a month that can never
        # reach five days, and past the day gate. Read out of ungraded_reason
        # rather than written here, or the two halves can be reworded together
        # and still disagree.
        gates = (
            (datetime(2026, 9, 2, 20, 0, tzinfo=UTC), "2026-09"),
            (datetime(2026, 9, 10, tzinfo=UTC), "2026-07"),
            (datetime(2026, 9, 10, tzinfo=UTC), "2026-09"),
        )
        seen = set()
        for until, ym in gates:
            said = render.ungraded_reason(ym, until)
            seen.add(said)
            # the JS assembles the sentence around monthLabelLong(ym) and, for
            # the day gate, the date out of D.daygate, so only the fixed parts
            # between them are the same string in both halves
            fixed = re.split(rf"\d+ [A-Z][a-z]+|{re.escape(render.month_label(ym))}", said)
            # quoted, so a fragment that survives only inside some other JS
            # string does not stand in for the literal that has to be there
            for part in filter(None, fixed):
                self.assertIn(
                    f'"{part}"',
                    app,
                    f"site.html has drifted from ungraded_reason: {said}",
                )
        self.assertEqual(len(seen), len(gates), "a gate produced no sentence of its own")
        # only the app can see every county at once, so only it counts them, and
        # that one line is the site's only wording without a twin in render.py
        self.assertIn('" not graded in "', app)
        self.assertIn('": too few faults have been restored to grade fairly."', app)

    def test_the_older_months_dashes_are_explained_under_the_table(self):
        """Every month is a row, so the sentence under the county's name reaches
        only the newest of them. July's dash is a different gate's."""
        self.observe(detail("1"), datetime(2026, 8, 10, 10, 0, tzinfo=UTC))
        self.poll(datetime(2026, 9, 10, 0, 0, tzinfo=UTC), n_listed=1)
        page = self.render_county()
        table = page[page.index("Month by month") :]
        note = table[table.index("</table>") :]
        self.assertIn("Only part of July 2026 was watched", note)
        self.assertIn("Too few faults from August 2026", note)
        # said once: the chip at the top of the page already carries September
        self.assertNotIn("Too few faults from September 2026", note)


class TestThePageStandsAlone(CountyPageCase):
    def test_it_pulls_neither_the_payload_nor_a_shard(self):
        """The point of the page. It carries its own text; a crawler or a reader
        on a dead connection gets the county, not a shell for a script to fill."""
        self.observe(detail("1"), datetime(2026, 8, 10, 10, 0, tzinfo=UTC))
        self.poll(datetime(2026, 9, 1, 0, 0, tzinfo=UTC), n_listed=1)
        page = self.render_county()
        self.assertNotIn("data.js", page)
        self.assertNotIn("ESB_DATA", page)
        self.assertNotIn("ESB_CASES", page)
        self.assertGreater(len(text_of(page)), 600)

    def test_no_template_marker_survives(self):
        self.observe(detail("1"), datetime(2026, 8, 10, 10, 0, tzinfo=UTC))
        self.poll(datetime(2026, 9, 1, 0, 0, tzinfo=UTC), n_listed=1)
        self.assertNotRegex(self.render_county(), r"<!--(TITLE|DESC|CANONICAL|BODY)-->")

    def test_the_canonical_is_self_referential(self):
        self.observe(detail("1"), datetime(2026, 8, 10, 10, 0, tzinfo=UTC))
        self.poll(datetime(2026, 9, 1, 0, 0, tzinfo=UTC), n_listed=1)
        self.assertIn(
            f'<link rel="canonical" href="{render.BASE_URL}/c/dublin.html">',
            self.render_county(),
        )


class TestTheHistoryListing(unittest.TestCase):
    """A hand-made shard: the rule under test is a count, and building a
    thousand outages through the store would say nothing extra about it."""

    def shard_of(self, count):
        return {
            "2026-08": [
                render.Case(
                    id=f"o{i}",
                    location="Somewhere",
                    planned=0,
                    customers=10,
                    start=f"2026-08-{1 + i % 28:02d}T09:00",
                    end=f"2026-08-{1 + i % 28:02d}T11:00",
                    end_src="restored",
                    reason="",
                    chain=[],
                    updates=[],
                    est=None,
                    ongoing=0,
                )
                for i in range(count)
            ]
        }

    def page_for(self, count):
        index = model.SmallAreaIndex.load()
        now = datetime(2026, 8, 31, tzinfo=UTC)
        data, _, months, _ = render.build([], index, now, now)
        return render.county_page("Dublin", data, self.shard_of(count), months, now, index.counties)

    def test_a_short_county_shows_everything_and_says_nothing_about_more(self):
        page = self.page_for(3)
        self.assertEqual(page.count('<div class="case"'), 3)
        self.assertNotIn("older outages not shown", page)

    def test_a_long_county_is_listed_in_full(self):
        """The cap came off on 2026-08-27: this page presents itself as the
        county's whole record, and a "167 older outages not shown here" line
        underneath said otherwise."""
        page = self.page_for(167)
        self.assertEqual(page.count('<div class="case"'), 167)
        self.assertNotIn("not shown here", page)
        self.assertIn("Outage history", page)
        self.assertIn("· 167 outages", page)


if __name__ == "__main__":
    unittest.main()


class TestAppFieldNames(unittest.TestCase):
    def test_the_app_reads_each_array_in_the_order_render_writes_it(self):
        app = render.SITE_HTML.read_text()
        for name, row in (
            ("MONTH_ROW", render.MonthRow),
            ("NATIONAL_MONTH", render.NationalMonth),
            ("CASE", render.Case),
            ("CASE_UPDATE", render.CaseUpdate),
            ("CHAIN", model.Chain),
        ):
            listed = re.search(rf"var {name} = \[(.*?)\];", app, re.S).group(1)
            self.assertEqual(
                tuple(re.findall(r'"(\w+)"', listed)),
                row._fields,
                f"site.html's {name} has drifted from render.{row.__name__}",
            )
