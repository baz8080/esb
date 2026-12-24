"""The area pages: what gets one, what it says, and what still does not.

The interesting half is the exclusions - the "Around ..." EDs would be a
thousand near-identical pages, so the predicate is guarded rather than
trusted - and honesty about attribution: the pin is the fault, not everyone
it cut power to, and every page has to say so and point at its neighbours.
"""

from __future__ import annotations

import csv
import json
import re
import shutil
import subprocess
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path

from esb_site import model, render
from esb_site.model import SA_TOWNS_PATH
from tests.helpers import text_of
from tests.test_site_model import SiteModelCase, detail

# Late enough that July, August and September are all in the month list.
SEPT = datetime(2026, 9, 20, 0, 0, 0, tzinfo=UTC)

# Where the fixture coordinates land, resolved by the real index: a city LEA,
# a settlement in the same county, and countryside that only an ED covers.
GLASNEVIN = {"c": "53.36858,-6.27098"}  # Dublin, "Cabra-Glasnevin"
SKERRIES = {"c": "53.5793,-6.1083"}  # Dublin, "Skerries"
RURAL_SLIGO = {"c": "54.1226,-8.1921"}  # Sligo, "Around Ballynashee"
SLIGO_TOWN = {"c": "54.2697,-8.4771"}  # Sligo, "Sligo": the town named for its county


class TestBeforeCollection(SiteModelCase):
    def test_an_outage_over_before_the_first_poll_is_counted_nowhere(self):
        # restored at 18:00 on 31 July and still in the feed at the first poll
        self.observe(
            detail(
                "1",
                location="Rathfarnham",
                outageType="Restored",
                startTime="31/07/2026 15:00",
                restoreTime="31/07/2026 18:00",
            ),
            datetime(2026, 7, 31, 21, 5, tzinfo=UTC),
        )
        # and a repeat at the same spot after it, which must not read as leg 2
        self.observe(
            detail(
                "2",
                location="Rathfarnham",
                outageType="Restored",
                startTime="31/07/2026 18:05",
                restoreTime="31/07/2026 23:00",
            ),
            datetime(2026, 7, 31, 21, 5, tzinfo=UTC),
        )
        now = datetime(2026, 8, 20, tzinfo=UTC)
        self.poll(now)
        outages, _, index = self.load(now)
        self.assertEqual([o.id for o in outages], ["2"])
        self.assertEqual(outages[0].chain, ())
        self.assertEqual([c for c, _ in render.area_index(outages, index)], ["Dublin"])
        self.assertEqual(
            [len(events) for _, areas in render.area_index(outages, index) for _, _, _, events in areas],
            [1],
        )


class TestWhichAreasGetOne(unittest.TestCase):
    def test_a_named_place_gets_a_page(self):
        for code in ("19848", "01626", "02341-Cabra-Glasnevin", "04345"):
            self.assertTrue(model.area_has_page(code), code)

    def test_a_bucket_that_is_not_a_place_does_not(self):
        for code in (
            "ed:Carlow:Agha",
            "ed:Cavan:Dunmakeever/Benbrack/Derrynananta",
            "02341-rest",
            "17364-rest",
        ):
            self.assertFalse(model.area_has_page(code), code)

    def test_the_split_over_the_real_csv_is_where_we_left_it(self):
        """The numbers the decision to exclude the EDs was made on. If the CSO
        file changes shape these move, and the choice deserves re-making rather
        than inheriting."""
        codes = {}
        with open(SA_TOWNS_PATH, newline="", encoding="utf-8") as towns_file:
            for row in csv.DictReader(towns_file):
                codes.setdefault(row["town_code"], (row["town_name"], row["town_county"]))
        self.assertEqual(len(codes), 3717)
        self.assertEqual(sum(1 for c in codes if model.area_has_page(c)), 904)
        self.assertEqual(sum(1 for c in codes if c.startswith("ed:")), 2808)
        # every ED is "Around somewhere", which is why none of them is a page
        self.assertTrue(all(n.startswith("Around ") for c, (n, _) in codes.items() if c.startswith("ed:")))

    def test_the_path_is_unique_over_every_area_in_the_file(self):
        """A code is not a filename, so the path is keyed on county and name;
        name alone repeats across counties."""
        codes = {}
        with open(SA_TOWNS_PATH, newline="", encoding="utf-8") as towns_file:
            for row in csv.DictReader(towns_file):
                codes.setdefault(row["town_code"], (row["town_name"], row["town_county"]))
        paths = [render.area_path(county, name) for code, (name, county) in codes.items() if model.area_has_page(code)]
        self.assertEqual(len(set(paths)), 904)
        self.assertTrue(all(p.startswith("a/") and p.endswith(".html") for p in paths))

    def test_the_slug_folds_a_fada_rather_than_dropping_it(self):
        self.assertEqual(render.area_path("Dublin", "Dún Laoghaire"), "a/dublin/dun-laoghaire.html")


class TestKmLabel(unittest.TestCase):
    def test_it_never_claims_zero_kilometres(self):
        self.assertEqual(render._km_label(0.3), "under 1 km")
        self.assertEqual(render._km_label(4.4), "4 km")


class TestTheDirectoryHeading(unittest.TestCase):
    def test_one_area_is_not_one_areas(self):
        """A from-scratch dataset can leave a county with a single area, and
        the rows two lines down already do the n == 1 dance."""
        one = [("19848", "Testtown", 100, [object()])]
        two = one + [("01626", "Othertown", 200, [object()])]
        self.assertIn("· 1 area ·", render._areas_index_html([("Carlow", one)]))
        self.assertIn("· 2 areas ·", render._areas_index_html([("Carlow", two)]))


class TestCentroids(unittest.TestCase):
    def test_an_uninhabited_area_falls_back_to_the_plain_mean(self):
        """The shipped CSV has no zero-population code, but a regenerated CSO
        extract carrying one must degrade to an unweighted centroid rather
        than crash every esb_site command."""
        index = model.SmallAreaIndex(
            [
                (53.0, -8.0, "Clare", "z1", "Ghosttown", 0),
                (53.2, -8.2, "Clare", "z1", "Ghosttown", 0),
                (52.0, -9.0, "Clare", "z2", "Realtown", 100),
            ]
        )
        lat, lon = index.centroids["z1"]
        self.assertAlmostEqual(lat, 53.1)
        self.assertAlmostEqual(lon, -8.1)
        self.assertEqual(index.centroids["z2"], (52.0, -9.0))


class AreaSiteCase(SiteModelCase):
    """One whole-site build per test: the assertions are about files agreeing
    with each other, which a single page render cannot show."""

    def setUp(self):
        super().setUp()
        self.observe(detail("1"), datetime(2026, 8, 10, 10, 0, tzinfo=UTC))
        # Two ESB ids sharing a location and start: one event, and the row
        # count on the directory has to say so.
        for oid in ("2", "22"):
            self.observe(
                detail(
                    oid,
                    point=SKERRIES,
                    location="Skerries Road",
                    startTime="11/08/2026 09:00",
                    estRestoreTime="11/08/2026 12:00",
                    restoreTime="11/08/2026 11:00",
                ),
                datetime(2026, 8, 11, 10, 0, tzinfo=UTC),
            )
        self.observe(
            detail(
                "3",
                point=RURAL_SLIGO,
                location="Ballynashee",
                startTime="12/08/2026 09:00",
                estRestoreTime="12/08/2026 12:00",
                restoreTime="12/08/2026 11:00",
            ),
            datetime(2026, 8, 12, 12, 0, tzinfo=UTC),
        )
        self.more()
        self.poll(datetime(2026, 9, 1, 0, 0, tzinfo=UTC), n_listed=1)
        outages, _, index = self.load(SEPT)
        self._out = tempfile.TemporaryDirectory()
        self.addCleanup(self._out.cleanup)
        self.out = Path(self._out.name)
        self.data = render.write(self.out, outages, index, SEPT, self.until)

    def more(self):
        """Observations a subclass adds before the site is built."""

    def page(self, rel):
        return (self.out / rel).read_text()

    def index(self):
        body = self.page("search.js")
        self.assertTrue(body.startswith("window.ESB_PLACES = "))
        return json.loads(body.split(" = ", 1)[1].rstrip(";\n"))


class TestTheSearchIndex(AreaSiteCase):
    """search.js is what the box fetches on the first keystroke. A name with a
    page carries its slug so the hit can link straight to it; ESB's own location
    strings name no Census area and stay bare, which is also what the annotation
    beside the hit is reading."""

    def test_a_place_with_a_page_carries_its_slug(self):
        self.assertIn(["Skerries", "skerries"], self.index()["Dublin"])

    def test_an_area_without_a_page_stays_a_bare_name(self):
        # "Around Ballynashee" is an ED, and "Ballynashee" is ESB's own string
        self.assertEqual(sorted(self.index()["Sligo"]), ["Around Ballynashee", "Ballynashee"])

    def test_every_slug_it_emits_has_a_page_behind_it(self):
        """The one thing this index must not do is offer a 404."""
        found = 0
        for county, names in self.index().items():
            for entry in names:
                if isinstance(entry, str):
                    continue
                found += 1
                path = self.out / "a" / render.slug(county) / f"{entry[1]}.html"
                self.assertTrue(path.exists(), path)
        self.assertTrue(found, "no slugs emitted, so nothing was proved")


def _sligo(point):
    return detail(
        "4",
        point=point,
        location="Sligo",
        startTime="13/08/2026 09:00",
        estRestoreTime="13/08/2026 12:00",
        restoreTime="13/08/2026 11:00",
    )


class TestATownNamedForItsCounty(AreaSiteCase):
    """Fourteen settlements share their county's name. The town's page is a
    destination the county row cannot offer, so the name goes into the index
    with its slug and the box can reach it (#28)."""

    def more(self):
        self.observe(_sligo(SLIGO_TOWN), datetime(2026, 8, 13, 12, 0, tzinfo=UTC))

    def test_the_town_carries_its_slug_and_has_its_page(self):
        self.assertIn(["Sligo", "sligo"], self.index()["Sligo"])
        self.assertTrue((self.out / "a" / "sligo" / "sligo.html").exists())


class TestACountyNameWithNoTownBehindIt(AreaSiteCase):
    """ESB writing "Sligo" for a fault out in an ED is not the town: bare, the
    name would be a second row to the county view the county row already
    reaches, which is the guard's original purpose."""

    def more(self):
        self.observe(_sligo(RURAL_SLIGO), datetime(2026, 8, 13, 12, 0, tzinfo=UTC))

    def test_the_bare_name_stays_out(self):
        self.assertNotIn("Sligo", self.index()["Sligo"])
        self.assertFalse((self.out / "a" / "sligo" / "sligo.html").exists())


class TestThePage(AreaSiteCase):
    def test_it_is_written_at_its_path_with_a_canonical(self):
        page = self.page("a/dublin/skerries.html")
        self.assertIn(
            f'<link rel="canonical" href="{render.BASE_URL}/a/dublin/skerries.html">',
            page,
        )

    def test_it_needs_no_javascript_to_say_anything(self):
        """The same bar the county pages meet: it must not pull the payload,
        and must carry text rather than a shell."""
        page = self.page("a/dublin/skerries.html")
        self.assertNotIn("data.js", page)
        self.assertNotIn("ESB_DATA", page)
        self.assertNotIn("ESB_CASES", page)
        self.assertGreater(len(text_of(page)), 400)

    def test_it_says_the_pin_is_the_fault_not_the_footprint(self):
        """The one thing this page must not overclaim. ESB publishes a point
        per outage - where the fault is, not who is off - so the page states
        the attribution rule instead of pretending it is exact."""
        page = self.page("a/dublin/skerries.html")
        self.assertIn("nearest the fault ESB reported", page)
        self.assertIn("pinned near", page)
        self.assertNotIn("outages in Skerries", page)

    def test_the_list_is_uncapped_and_the_ids_are_merged(self):
        """Two ESB ids sharing a location and start are one event everywhere
        else on the site; a page this small showing them twice would be the
        multi-id bug reintroduced at the one scale a reader would count."""
        page = self.page("a/dublin/skerries.html")
        self.assertEqual(page.count('<div class="case"'), 1)
        self.assertNotIn("not shown here", page)

    def test_it_points_at_its_nearest_neighbours_with_distances(self):
        """The disclaimer made actionable: the reader's one-click check of
        where else their outage may have been filed."""
        page = self.page("a/dublin/skerries.html")
        self.assertIn('href="../../a/dublin/cabra-glasnevin.html"', page)
        self.assertRegex(page, r'<span class="n">\d+ km</span>')

    def test_the_description_is_the_record_first(self):
        """Cut by pixel width, what survives is the front - so the counts and
        the window come first and the inventory claim last, the county pages'
        rule. "Every one of them" is true only while the list is uncapped."""
        desc = re.search(r'name="description" content="([^"]*)"', self.page("a/dublin/skerries.html")).group(1)
        head = desc.split(". ")[0]
        self.assertIn("pinned nearby since 31 July 2026", head)
        self.assertIn("Every one of them", desc)
        self.assertNotIn("Every one", head)

    def test_one_fault_is_not_one_faults(self):
        desc = re.search(r'name="description" content="([^"]*)"', self.page("a/dublin/skerries.html")).group(1)
        self.assertIn("1 fault and 0 planned power cuts", desc)


# Enough of a page for the directory's search to run: one county and a row for each name.
# The search box is already filled in, because the script filters as it loads.
DIRECTORY_PAGE = """
const rows = NAMES.map(name => ({ firstChild: { textContent: name }, hidden: false }));
const county = { dataset: { county: "Dublin" }, querySelectorAll: () => rows };
const searchBox = { value: QUERY, addEventListener() {} };
global.document = {
  getElementById: id => (id === "q" ? searchBox : {}),
  querySelector: () => ({}),
  querySelectorAll: () => [county],
  body: { classList: { toggle() {} } },
};
"""
DIRECTORY_SHOWN = "\nconsole.log(JSON.stringify(NAMES.filter((_, i) => !rows[i].hidden)));"


@unittest.skipUnless(shutil.which("node"), "needs node on the PATH")
class TestTheDirectorySearch(unittest.TestCase):
    NAMES = ("Dún Laoghaire", "Skerries")

    def shown(self, query):
        script = re.findall(r"<script>(.*?)</script>", render.AREAS_HTML.read_text(encoding="utf-8"), re.S)[-1]
        values = f"const NAMES = {json.dumps(self.NAMES)}, QUERY = {json.dumps(query)};"
        program = values + DIRECTORY_PAGE + script + DIRECTORY_SHOWN
        run = subprocess.run(["node", "-e", program], capture_output=True, text=True, timeout=15)
        self.assertEqual(run.returncode, 0, run.stderr)
        return json.loads(run.stdout)

    def test_a_name_is_found_with_or_without_its_fada(self):
        for query in ("dun laoghaire", "dún laoghaire", "DÚN"):
            with self.subTest(query=query):
                self.assertEqual(self.shown(query), ["Dún Laoghaire"])

    def test_a_stray_fada_still_finds_the_name(self):
        self.assertEqual(self.shown("skérries"), ["Skerries"])


class TestTheRestOfTheSite(AreaSiteCase):
    def test_the_directory_lists_and_links_an_area_with_a_page(self):
        page = self.page("areas.html")
        self.assertIn('href="a/dublin/skerries.html"', page)
        self.assertIn("1 outage<", page)

    def test_an_ed_gets_a_row_and_no_page_but_still_goes_somewhere(self):
        """The countryside is real and the directory says so. It gets no page -
        hundreds of near-identical "Around ..." pages is scaled thin content -
        but the row is a link to the county's record, which is where those
        outages are actually listed. Two thirds of the directory is these."""
        self.assertFalse((self.out / "a" / "sligo").exists())
        page = self.page("areas.html")
        self.assertIn('<a href="c/sligo.html">Around Ballynashee</a>', page)

    def test_the_directory_says_where_an_around_row_lands(self):
        """The fallback link is a surprise without it: the row looks like every
        other row and goes somewhere else. Placed with the rows rather than in
        the header, and in the page rather than in a title attribute."""
        page = self.page("areas.html")
        self.assertIn("those links go to the county page", page)
        self.assertLess(page.index("those links go"), page.index("<section"))

    def test_the_county_page_leaves_its_own_rows_unlinked(self):
        """The same row one directory up would link at the page it is on."""
        page = self.page("c/sligo.html")
        self.assertIn("<li>Around Ballynashee", page)
        self.assertNotRegex(page, r"<a[^>]*>Around Ballynashee")

    def test_the_county_page_carries_the_same_rows_one_directory_up(self):
        page = self.page("c/dublin.html")
        self.assertIn("Areas with an outage", page)
        self.assertIn('href="../a/dublin/skerries.html"', page)

    def test_the_payload_is_in_the_index_and_in_no_file_of_its_own(self):
        index = self.page("index.html")
        self.assertNotIn('src="data.js"', index)
        self.assertFalse((self.out / "data.js").exists())
        start = index.index("window.ESB_DATA = ") + len("window.ESB_DATA = ")
        script = index[start : index.index("</script>", start)]
        inline = json.loads(script.strip().rstrip(";"))
        self.assertEqual(inline, json.loads(render._dumps(self.data)))

    def test_nothing_else_the_site_ships_reads_data_js(self):
        for path in [*self.out.rglob("*.html"), *self.out.rglob("*.js")]:
            self.assertNotIn("data.js", path.read_text(), path.name)

    def test_a_name_cannot_end_the_inline_script_early(self):
        script = render._inline_data({"counties": ["a</script><!--b"]})
        self.assertNotIn("<", script)
        self.assertEqual(json.loads(script.split(" = ", 1)[1].rstrip(";")), {"counties": ["a</script><!--b"]})

    def test_the_app_footer_links_the_directory(self):
        self.assertIn('href="areas.html"', self.page("index.html"))

    def test_the_sitemap_carries_the_area_surface(self):
        sitemap = self.page("sitemap.xml")
        self.assertIn(f"{render.BASE_URL}/areas.html", sitemap)
        self.assertIn(f"{render.BASE_URL}/a/dublin/skerries.html", sitemap)
        self.assertNotIn("ballynashee", sitemap)

    def test_every_area_link_on_the_directory_resolves(self):
        """The build's own link check: a row pointing at a page that was never
        written is a 404 nobody would notice until a reader hit it."""
        for href in re.findall(r'href="(a/[^"]+)"', self.page("areas.html")):
            self.assertTrue((self.out / href).exists(), href)


class TestThePrivacyPage(AreaSiteCase):
    def test_it_is_written_and_in_the_sitemap(self):
        self.assertIn("<h1>Privacy</h1>", self.page("privacy.html"))
        self.assertIn(f"{render.BASE_URL}/privacy.html", self.page("sitemap.xml"))

    def test_every_page_links_it_where_it_resolves(self):
        for path in self.out.rglob("*.html"):
            hrefs = re.findall(r'href="([./]*privacy\.html)"', path.read_text())
            self.assertEqual(len(hrefs), 1, path)
            self.assertTrue((path.parent / hrefs[0]).resolve().exists(), path)


class TestTheVisitCounter(AreaSiteCase):
    BEACON = "static.cloudflareinsights.com/beacon.min.js"

    def pages(self):
        return {path: path.read_text(encoding="utf-8") for path in self.out.rglob("*.html")}

    def test_every_page_has_it_once_and_only_when_asked(self):
        self.assertEqual([path for path, text in self.pages().items() if self.BEACON in text], [])
        render.add_visit_counter(self.out)
        self.assertEqual([path for path, text in self.pages().items() if text.count(self.BEACON) != 1], [])

    def test_the_deploy_asks_for_it(self):
        """Without the flag the site would publish and stop counting visits, with nothing to say so."""
        workflow = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "pages.yml"
        self.assertRegex(workflow.read_text(encoding="utf-8"), r"run: .*esb_site .*--live\n")


if __name__ == "__main__":
    unittest.main()
