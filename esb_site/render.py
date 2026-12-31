"""Emit the static site.

The payload split is the thing this file exists to get right. The payload
inlined into index.html carries only what the front page needs - one row per
county per month, with the day bars packed into a string - while the individual
outages live in a per-county shard that is never fetched until a reader opens
that county. Everything the reader first downloads has to fit inside 500 KB and
keep fitting for years, and the only way to hold that line is to never put a
per-outage record in it.
"""

from __future__ import annotations

import csv
import html
import io
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import NamedTuple
from urllib.parse import quote

import statusui

from . import model
from .privacy import PRIVACY_WORDS

BASE_URL = "https://baz8080.github.io/esb"

TEMPLATES = Path(__file__).parent
SITE_HTML = TEMPLATES / "site.html"
COUNTY_HTML = TEMPLATES / "county.html"
AREAS_HTML = TEMPLATES / "areas.html"
AREA_HTML = TEMPLATES / "area.html"
SITE_CSS = TEMPLATES / "site.css"

# How many folders below index.html a template's pages are written.
TEMPLATE_DEPTH = {COUNTY_HTML: 1, AREA_HTML: 2}

BEACON_MARKER = "<!--BEACON-->"
# Public: it is in the source of every live page.
ANALYTICS_TOKEN = "38aafde3cd5b407fbeda43cd3fc4a66c"

# Neighbour links per area page: the reader's check of where else an outage
# may be filed, since the pin is the fault and not everyone it cut off. Five
# covers a plausible substation catchment without becoming a gazetteer.
NEARBY_AREAS = 5

# The spots card: this many faults makes a spot, and this many rows is the
# card. Mayo's ten cover 83% of its faults; Dublin's cover 32%, over 51 spots.
SPOT_MIN_FAULTS = 2
SPOTS = 10

# One row per merged event, oldest first. Times are UTC, `esb_ids` is every id
# folded into the event, `location` is ESB's own string and empty where it gave
# none, and the end carries its source because the three are not equally
# trustworthy.
CSV_COLUMNS = (
    "esb_ids",
    "county",
    "area",
    "location",
    "type",
    "planned_reason",
    "customers",
    "start_utc",
    "end_utc",
    "end_source",
    "estimate_utc",
    "first_estimate_utc",
    "ongoing",
    "customer_minutes",
    "repeat_leg",
    "repeat_chain",
    "lat",
    "lon",
)

# How far the data may lag the build before the page says so. Pushes land every
# six hours, so with the timer's jitter and one poll interval the newest data can
# legitimately be ~7h old; a single missed push shows 13h+.
STALE_AFTER = timedelta(hours=10)


# The payload's rows and the shards' records. Each is written as a JSON array,
# so site.html reads these same fields by position and must keep their order.
class MonthRow(NamedTuple):
    cells: str
    grade: str | None
    within: float | None
    minutes_lost: float
    faults: int
    planned: int
    customers_hit: int
    over_compensation: int
    est_kept: float | None
    estimates: int


class NationalMonth(NamedTuple):
    minutes_lost: float
    faults: int
    planned: int
    customers_hit: int
    customer_hours: float
    within: float | None
    est_kept: float | None
    estimates: int


class Case(NamedTuple):
    id: str
    location: str
    planned: int
    customers: int
    start: str | None
    end: str | None
    end_src: str
    reason: str | None
    chain: list
    updates: list  # of CaseUpdate
    est: str | None
    ongoing: int


class CaseUpdate(NamedTuple):
    kind: str
    when: str
    customers: int | None


class Spot(NamedTuple):
    location: str
    faults: int
    peak: int


class Area(NamedTuple):
    code: str
    name: str
    pop: int
    events: list


slug = statusui.slug
month_label = statusui.month_label
_dumps = statusui.dumps
_stamp = statusui.stamp
_when = statusui.when
_hours = statusui.hours
_fmt_day = statusui.fmt_day


def _short(moment):
    """Record timestamps are UTC to the minute; see _local for printing them."""
    return moment.strftime("%Y-%m-%dT%H:%M") if moment else None


def _local(ts):
    """A record timestamp on the Dublin wall clock. Mirrored in site.html."""
    moment = datetime.fromisoformat(ts).replace(tzinfo=UTC)
    return model.local(moment).strftime("%Y-%m-%dT%H:%M")


def _when_at(ts, ref):
    """A timestamp against the outage's start day: the clock time alone when it
    falls on the same day, the full day otherwise. Mirrored in site.html."""
    ts, ref = _local(ts), _local(ref)
    if ts[:10] == ref[:10]:
        return ts[11:16]
    return f"{_fmt_day(ts)}, {ts[11:16]}"


def _span_hm(hours, about=False):
    """A duration in hours and minutes, never a decimal a reader has to work
    out. `about` rounds to the nearest half hour - an unconfirmed end does not
    support minute precision - and owns its hedging words, so a caller cannot
    pair them wrongly. Mirrored in site.html (spanHM)."""
    minutes = statusui.half_up(hours * 60)
    if about:
        minutes = statusui.half_up(minutes / 30.0) * 30
        if not minutes:
            # An unconfirmed span this short is a lower bound; rounding it up
            # to 30 min would contradict the card's own timestamps.
            return "under 30 min"
    prefix = "about " if about else ""
    if minutes < 60:
        return f"{prefix}{minutes} min"
    # on the rounded minutes, or 47.999 h reads "48 h" where 48 h reads "2 days"
    if minutes >= 48 * 60:
        return prefix + _hours(minutes / 60.0)
    whole_hours, spare_minutes = divmod(minutes, 60)
    return prefix + f"{whole_hours} h" + (f" {spare_minutes} min" if spare_minutes else "")


def _approx(value):
    """Nearest 1,000 (nearest 100 under 10,000). The county figure is ESB's
    ~2.5m national meter count split by Census population share, which carries
    no more precision than this."""
    step = 1000 if value >= 10000 else 100
    return int(statusui.half_up(value / step)) * step


def _county_stats(sa_index, months, by_county, now, until):
    """{county: {ym: row}}, each row in the order site.html and county.html index it."""
    stats = {}
    for county in sa_index.counties:
        rows = by_county.get(county, [])
        per_month = {}
        for ym in months:
            month_stats = model.county_month(rows, county, sa_index.customers[county], ym, now, until)
            per_month[ym] = MonthRow(
                month_stats["cells"],
                month_stats["grade"],
                None if month_stats["within"] is None else round(month_stats["within"], 1),
                # a month's row on a month's clock; `minutes_lost_annualised` is the annual rate
                round(month_stats["minutes_lost_month"], 1),
                month_stats["faults"],
                month_stats["planned"],
                month_stats["customers_hit"],
                month_stats["over_compensation"],
                None if month_stats["est_kept"] is None else round(month_stats["est_kept"], 1),
                month_stats["estimates"],
            )
        stats[county] = per_month
    return stats


def _national_stats(months, until, outages):
    """{ym: row} for the whole country, judged by the same gates as a county."""
    national = {}
    for ym in months:
        lo, hi = model.observed_window(ym, until)
        live = [outage for outage in outages if outage.start and outage.end and model.overlaps(outage, lo, hi)]
        faults = [outage for outage in live if not outage.planned]
        # Same gate as county_month: an outage still out has no restoration to
        # judge, and its elapsed time would score as a fast one.
        judged = [outage for outage in faults if lo <= outage.start < hi and not outage.ongoing]
        judged_customers = sum(outage.customers for outage in judged)
        within_customers = sum(
            outage.customers for outage in judged if outage.minutes / 60.0 <= model.CHARTER_TARGET_HOURS
        )
        est_kept, estimates = model.estimate_share(judged)
        national[ym] = NationalMonth(
            round(model.national_minutes_lost(outages, until, ym, annualised=False), 1),
            model.event_count(faults),
            model.event_count(live) - model.event_count(faults),
            sum(outage.customers for outage in faults),
            round(sum(outage.customer_minutes_lost(lo, hi) for outage in faults) / 60.0, 1),
            None if not judged_customers else round(100.0 * within_customers / judged_customers, 1),
            None if est_kept is None else round(est_kept, 1),
            estimates,
        )
    return national


def _search_index(outages):
    # Names a reader might type, grouped by county so the county name is stored
    # once instead of beside every place in it. This is the only part of the
    # payload that grows with the number of distinct place names rather than
    # with time, which is why it is loaded on demand rather than up front.
    #
    # A Census settlement with a page is stored as `[name, slug]` so the hit can
    # link straight to it; ESB's own location strings, which name no area, stay
    # bare. Keyed on the name because `location` falls back to `town`, and the
    # slug is right for that name either way. Every page these address is
    # written from the same outages by write(), so a slug here always has a file.
    #
    # A name that is its county's enters only with a slug: paged, it is one of
    # the fourteen towns named for their county and its page is somewhere the
    # county row cannot go; bare, it is ESB writing "Sligo" for a fault
    # somewhere in the county, and would be a second row to the same view.
    paged = {}
    search = {}
    for outage in outages:
        if model.area_has_page(outage.town_code):
            paged.setdefault(outage.county, {})[outage.town] = slug(outage.town)
        names = search.setdefault(outage.county, set())
        names.update(n for n in (outage.town, outage.location) if n)

    def entries(county, names):
        county_pages = paged.get(county, {})
        return [
            [n, county_pages[n]] if n in county_pages else n for n in sorted(names) if n != county or n in county_pages
        ]

    search = {c: entries(c, names) for c, names in sorted(search.items())}
    return search


def build(outages, sa_index, now, until):
    """Assemble every value the templates need, and nothing they do not.

    `now` fixes only what is still in the future; `until` is where the collected
    data stops, and every measured window ends there.
    """
    months = model.month_list(model.COLLECTION_START, now)

    by_county = defaultdict(list)
    for outage in outages:
        by_county[outage.county].append(outage)

    stats = _county_stats(sa_index, months, by_county, now, until)

    national = _national_stats(months, until, outages)

    search = _search_index(outages)

    storms = model.storm_days(outages)
    # ESB's figures leave storm days out, so the paragraph that argues with them does too
    calm = model.off_storm_days(outages, storms)

    data = {
        "generated": _stamp(now),
        # What the build knows, as distinct from when it ran. Without this the
        # page dates itself by the clock and a reader cannot tell a quiet week
        # from a collector that stopped. Formatted for display here - it is
        # only ever shown, and the footer says "Data to {observed}".
        "observed": (
            f"{statusui.fmt_date(model.local(until).date().isoformat(), model.local(now).date())},"
            f" {model.local(until):%H:%M}"
        ),
        # The same instant for freshness(), which dates the page against the
        # reader's clock rather than the build's. STALE_AFTER travels with it,
        # so a page served from cache can still go stale.
        "observed_iso": f"{until:%Y-%m-%dT%H:%M:00Z}",
        # the Dublin month the data last reaches, for the "so far" wording;
        # a horizon on the stroke of midnight watched none of the new month
        "observed_month": f"{model.local(until - timedelta(microseconds=1)):%Y-%m}",
        "nodata": [ym for ym in months if not model.month_watched(ym, until)],
        "stale_hours": round(STALE_AFTER.total_seconds() / 3600),
        # Two dates at most, and the same for every county, so they sit here
        # rather than on every month of every county's row.
        "partial": model.partial_days(until),
        "daygate": _daygate(months, until),
        "storms": storms,
        # The three figures the CML explainer quotes about itself. They move
        # with every rebuild, and hard-coding them into the prose meant the
        # paragraph making the site's credibility argument quietly went wrong.
        "compare": {
            # the one annual figure left, for the paragraph that argues with
            # ESB's own yearly number; every other figure on the site is a month
            "minutes_lost": round(model.national_minutes_lost(calm, until), 1),
            "caidi": round(model.national_caidi(calm, until) or 0),
            "esb_caidi": round(model.ESB_NATIONAL_MINUTES_LOST / model.ESB_NATIONAL_CI),
            "bias": round((model.national_ci(calm, until) / model.ESB_NATIONAL_CI - 1) * 100),
        },
        "start": model.local(model.COLLECTION_START).strftime("%-d %B %Y"),
        "months": months,
        "esb": {
            "national": model.ESB_NATIONAL_MINUTES_LOST,
            "target": model.ESB_CRU_TARGET_MINUTES_LOST,
            "hours": model.CHARTER_TARGET_HOURS,
            "share": model.CHARTER_TARGET_SHARE,
        },
        "counties": sa_index.counties,
        "customers": {c: _approx(sa_index.customers[c]) for c in sa_index.counties},
        "stats": stats,
        "national": national,
    }
    return data, by_county, months, search


def case_record(outage):
    """One outage, as compact as it can be while staying readable in the file."""
    return Case(
        outage.id,
        outage.location,
        1 if outage.planned else 0,
        outage.customers,
        _short(outage.start),
        _short(outage.end),
        outage.end_src,
        model.reason_label(outage.reason),
        list(outage.chain),
        [
            CaseUpdate(kind, _short(when), customers)
            for kind, when, customers in model.timeline(outage.start, outage.end, outage.end_src, outage.segments)
        ],
        # Shipped only where the row shows it: beside a confirmed restore it
        # differs from, or on an outage still out.
        _short(outage.est)
        if outage.est and (outage.ongoing or (outage.end_src == "restored" and outage.est != outage.end))
        else None,
        # Still listed at the last poll, so the end above is the horizon
        # rather than an ending.
        1 if outage.ongoing else 0,
    )


def shard(outages, months, until):
    """Every outage in one county, grouped by month.

    An outage is listed under every month it overlaps, which is exactly the set
    of months `county_month` counts it in. Filing it by its start month instead
    left one that ran past midnight on the 31st counted in the later month's
    tiles and missing from that month's list, so a reader could count the rows
    and come up one short of the headline.
    """
    windows = [(ym,) + model.observed_window(ym, until) for ym in months]
    by_month = defaultdict(list)
    for outage in sorted(outages, key=lambda outage: outage.start, reverse=True):
        record = None
        for ym, lo, hi in windows:
            if model.overlaps(outage, lo, hi):
                record = case_record(outage) if record is None else record
                by_month[ym].append(record)
    return by_month


def _vs_estimate(end, est):
    """Restored earlier or later than ESB said, when the gap is worth saying.

    69% of restored faults beat the estimate and 25% miss it, which is worth
    more than the estimate's clock time. Inside five minutes it is noise.
    """
    delta = (datetime.fromisoformat(end) - datetime.fromisoformat(est)).total_seconds() / 60.0
    if abs(delta) < model.ESTIMATE_GRACE.total_seconds() / 60.0:
        return ""
    return f"{_span_hm(abs(delta) / 60.0)} {'later' if delta > 0 else 'earlier'} than ESB estimated"


def _horizon(data):
    """The horizon as a record timestamp, so a row can compare an estimate to it."""
    return data["observed_iso"][:16]


def _end_bits(record, hours, horizon):
    """How the outage ended and how long it ran, as one phrase per shape.

    Only a "restored" end is something ESB confirmed; the rest name the missing
    record rather than hedging. Mirrored in site.html (endBits).
    """
    planned, src = record.planned, record.end_src
    if record.ongoing:
        return _ongoing_bits(record, horizon)
    ended = _when_at(record.end, record.start)
    if src == "restored":
        bits = [f"restored {ended} ({_span_hm(hours)})"]
        if record.est:
            bits.append(_vs_estimate(record.end, record.est))
        return [b for b in bits if b]
    if src == "estimated":
        # Planned works never report a restore, so their estimate is simply
        # the schedule and needs no caveat; a fault's is a guess nobody stood
        # over, and the caveat says which guess.
        if planned:
            return [f"scheduled until {ended} ({_span_hm(hours)})"]
        return [
            f"expected back by {ended} ({_span_hm(hours, about=True)})",
            "no restore time published",
        ]
    # Delisted: state the span that was measured - time off, or time on ESB's
    # list - rather than the sighting's clock time, which told a reader nothing.
    if planned:
        return [f"listed for {_span_hm(hours, about=True)}", "no end time published"]
    return [f"off for {_span_hm(hours, about=True)}", "no restore time published"]


def _ongoing_bits(record, horizon):
    """An outage still listed at the last poll.

    No span, because its end is the horizon. The row says whether ESB named a
    time and whether that time has passed. Planned works keep their schedule
    wording. Mirrored in site.html (ongoingBits).
    """
    planned, start, est = record.planned, record.start, record.est
    if planned:
        if not est:
            return ["still listed when last checked", "no end time published"]
        hours = (datetime.fromisoformat(est) - datetime.fromisoformat(start)).total_seconds() / 3600.0
        return [
            f"scheduled until {_when_at(est, start)} ({_span_hm(hours)})",
            "still listed when last checked",
        ]
    if not est:
        return ["still out when last checked", "no estimate published"]
    # against the horizon, not record.end: that is a sighting up to a poll cycle earlier
    if est > horizon:
        return ["still out when last checked", f"expected back by {_when_at(est, start)}"]
    return ["still out when last checked", f"past ESB's estimate of {_when_at(est, start)}"]


def _case_html(record, horizon):
    planned = record.planned
    customers = record.customers
    bits = [f"{customers:,} customer" + ("" if customers == 1 else "s") + " affected"]
    if record.start:
        began = _local(record.start)
        bits.append(f"began {_fmt_day(began)}, {began[11:16]}")
    if record.start and record.end:
        hours = (datetime.fromisoformat(record.end) - datetime.fromisoformat(record.start)).total_seconds() / 3600.0
        bits.extend(_end_bits(record, hours, horizon))
    # in the chip rather than trailing the timings: it is the row's most human
    # fact and it was in its least-read position
    tag = "Planned" if planned else "Fault"
    if planned and record.reason:
        tag += f" · {record.reason}"
    return "".join(
        [
            # Anchored on the ESB outage id, so a single outage can be linked to.
            f'<div class="case" id="o{html.escape(record.id)}"><div class="top">',
            f'<span class="where">{html.escape(record.location)}</span>',
            f'<span class="tag {"tag-p" if planned else "tag-f"}">{html.escape(tag)}</span></div>',
            f'<div class="sum">{" · ".join(bits)}</div>',
            _chain_html(record.chain),
            _updates_html(record.updates, planned),
            "</div>",
        ]
    )


def _chain_html(chain):
    """A repeat fault is a separate interruption, but the reader wants the run."""
    if not chain:
        return ""
    position, total = chain
    return f'<div class="repeat">Repeat fault - outage {position} of {total} at this location in quick succession</div>'


ROW_LABEL = {
    "began": "Outage began",
    "restored": "Supply restored",
    "estimated": "Estimated restore, from ESB",
    "listed": "Last seen still out",
}

# Planned works get their own end-row words, matching the summary line: their
# "estimate" is a schedule, and their listing is not an observed outage.
PLANNED_ROW_LABEL = {"estimated": "Scheduled end", "listed": "Last listed"}


def _update_line(row, key, planned=False):
    kind, when, customers = row
    bits = []
    label = (PLANNED_ROW_LABEL.get(kind) if planned else None) or ROW_LABEL.get(kind)
    if label:
        bits.append(f"<b>{label}</b>")
    if customers is not None:
        bits.append(
            f"{customers:,} customer{'' if customers == 1 else 's'}" + (" still off" if kind == "update" else "")
        )
    cls = ' class="key"' if key else ""
    return f"<li{cls}><time>{_when(_local(when))}</time>{' · '.join(bits)}</li>"


def _updates_html(rows, planned=False):
    # Two rows are the reported start and end, which the summary line above
    # already states; repeating them as a timeline is noise on the 93% of
    # outages whose customer count never changed. The timeline earns its place
    # only when there is something between the anchors.
    if len(rows) <= 2:
        return ""
    if len(rows) <= model.INLINE_UPDATES:
        body = "".join(_update_line(r, i in (0, len(rows) - 1), planned) for i, r in enumerate(rows))
        return f'<ul class="tl">{body}</ul>'
    mid = rows[1:-1]
    inner = "".join(_update_line(r, False, planned) for r in mid)
    return (
        '<ul class="tl">'
        + _update_line(rows[0], True, planned)
        + f"<li><details><summary>{len(mid)} further update"
        + ("" if len(mid) == 1 else "s")
        + f"</summary><ul>{inner}</ul></details></li>"
        + _update_line(rows[-1], True, planned)
        + "</ul>"
    )


GRADES = {
    "A": "meets ESB's aim of 95% restored within 4 hours",
    "B": "90% or more restored within 4 hours",
    "C": "80% or more restored within 4 hours",
    "D": "70% or more restored within 4 hours",
    "E": "60% or more restored within 4 hours",
    "F": "fewer than 60% restored within 4 hours",
}


def _daygate(months, until):
    """Months the five-day gate still holds shut, against the date each opens.

    Absent means graded on days; "" means a month that can never reach five.
    """
    gates = ((ym, model.days_gate(ym, until)) for ym in months if model.month_watched(ym, until))
    return {
        ym: "" if when >= model.month_end(ym) else f"{model.local(when):%-d %B}"
        for ym, when in gates
        if when is not None
    }


def ungraded_reason(ym, faults, until):
    """Why a county-month carries no letter. Call only for an ungraded one.

    Three gates withhold it and naming the wrong one sends a reader after
    outages that are not the reason. Mirrored in site.html (ungradedReason).
    """
    if not model.month_watched(ym, until):
        return f"There is no data yet for {month_label(ym)}"
    when = model.days_gate(ym, until)
    if when is not None:
        # past the month's end: it can never reach five days, so promise no date
        if when >= model.month_end(ym):
            return f"Only part of {month_label(ym)} was watched, so it is not graded"
        return f"{month_label(ym)} is too new to grade. Grades appear from {model.local(when):%-d %B}"
    if faults < model.MIN_GRADED_FAULTS:
        return f"Too few faults in {month_label(ym)} to grade fairly"
    # Past both gates, nothing was judged: every fault that started in the month
    # is still out at the horizon, or every one counted began before it. Blaming
    # the count here would contradict the Faults column beside it.
    return f"No fault that started in {month_label(ym)} has been restored yet, so there is nothing to grade"


def _grade_chip(grade, month=None, reason=None):
    """The letter, with the band it stands for on hover.

    The county page's footer used to spell the bands out. `month` names the
    month the letter is for: on the heading the card that used to scope it is
    gone, so a bare "F" would read as the county's standing for all time.
    Mirrored in site.html (GRADES, gradeChip).
    """
    when = f" in {month}" if month else ""
    title = (
        f"Grade {grade}{when}: {GRADES[grade]}"
        if grade
        # bare, never the faults wording: guessing at a gate is what went wrong
        else reason or f"Not graded{when or ' this month'}"
    )
    return f'<span class="gradechip g-{grade or "none"}" title="{html.escape(title)}">{grade or "–"}</span>'


def _county_cases(by_month, months):
    """Every outage in one county, newest first, once each.

    A shard files an outage under every month it overlaps, so flattening one
    without this would list a fault that ran past midnight on the 31st twice.
    """
    listed_ids, cases = set(), []
    for ym in reversed(months):
        for record in by_month.get(ym, []):
            if record.id not in listed_ids:
                listed_ids.add(record.id)
                cases.append(record)
    # by start rather than by the month it was filed under, so the boundary
    # spanners sit where a reader looking for them expects
    cases.sort(key=lambda record: record.start or "", reverse=True)
    return cases


def _month_watched(ym, until):
    """ "from 31 Jul" - the part of a month the collector actually saw.

    The same reason `partial_days` exists, one level up: the first and last
    months are short, and a row of zeros for three hours of July reads as a
    quiet month rather than an absent collector.
    """
    if not model.month_watched(ym, until):
        return "no data yet"
    lo, hi = model.month_bounds(ym)
    olo, ohi = model.observed_window(ym, until)
    bits = []
    if olo > lo:
        bits.append(f"from {model.local(olo):%-d %b}")
    if ohi < hi:
        bits.append(f"to {model.local(ohi):%-d %b}")
    return " ".join(bits)


def _reason_for(month_stats, ym, until):
    """The ungraded sentence for a payload row, or None where it has a letter."""
    if month_stats.grade:
        return None
    return ungraded_reason(ym, month_stats.faults, until)


def _ungraded_note(county, data, months, until):
    """The dashes the sentence under the county's name does not reach.

    Every month is a row here, and beside an ungraded one sits a Faults count,
    which is the number two of the three gates are not about. The newest month
    is left out because the chip at the top of the page has already said it.
    """
    said = [
        ungraded_reason(ym, data["stats"][county][ym].faults, until)
        for ym in reversed(months[:-1])
        if data["stats"][county][ym].grade is None
    ]
    return f'<p class="note">{html.escape(". ".join(said))}.</p>' if said else ""


def _percent(share):
    return "–" if share is None else f"{share:g}%"


def _county_months_html(county, data, months, until):
    """One row per month, newest first.

    Read straight off the payload the app charts, so the page and the county
    view cannot come to disagree about a month.
    """
    rows = []
    for ym in reversed(months):
        month_stats = data["stats"][county][ym]
        watched = _month_watched(ym, until)
        if not model.month_watched(ym, until):
            rows.append(
                f'<tr><th scope="row">{month_label(ym)}<span class="part">{watched}</span></th>'
                f"<td>{_grade_chip(None, reason=ungraded_reason(ym, 0, until))}</td>" + "<td>–</td>" * 7 + "</tr>"
            )
            continue
        rows.append(
            f'<tr><th scope="row">{month_label(ym)}'
            + (f'<span class="part">{watched}</span>' if watched else "")
            + "</th>"
            f"<td>{_grade_chip(month_stats.grade, reason=_reason_for(month_stats, ym, until))}</td>"
            f"<td>{_percent(month_stats.within)}</td>"
            f"<td>{_percent(month_stats.est_kept)}</td>"
            f"<td>{month_stats.faults:,}</td><td>{month_stats.over_compensation:,}</td>"
            f"<td>{month_stats.planned:,}</td><td>{month_stats.customers_hit:,}</td>"
            f"<td>{month_stats.minutes_lost:,.1f}</td></tr>"
        )
    return (
        '<div class="card"><h2>Month by month</h2><div class="scroll">'
        '<table class="mtable"><thead><tr>'
        '<th scope="col">Month</th><th scope="col">Grade</th>'
        '<th scope="col">Restored in 4h</th>'
        '<th scope="col" title="Faults back no later than five minutes after the '
        "first restore time ESB named for them, of those with a confirmed restore "
        'and an estimate. Blank under five estimates">Restored by first estimate</th>'
        '<th scope="col">Faults</th>'
        # The charter's other number. Counted here and nowhere else: the
        # footer has promised it on the county page since the tiles were
        # settled, and the payload carried it unread.
        '<th scope="col" title="Faults lasting more than 24 hours, the point at '
        "which the Customer Charter pays compensation. One still out past that "
        'mark counts too">Over 24 h</th>'
        '<th scope="col">Planned</th>'
        '<th scope="col">Customers hit</th>'
        '<th scope="col" title="Customer Minutes Lost: minutes off supply for '
        'the average customer that month, faults only">Minutes lost</th>'
        f"</tr></thead><tbody>{''.join(rows)}</tbody></table></div>"
        f"{_ungraded_note(county, data, months, until)}</div>"
    )


def county_page(county, data, by_month, months, until, all_counties, areas=(), spots=()):
    """The whole body of c/<slug>.html.

    Every month, not only the latest. The URL names a county, so what it
    publishes has to be that county's record; carrying one month made the page's
    subject - and its title - change under the same URL every time the month
    rolled over.
    """
    newest = data["stats"][county][months[-1]]
    grade = newest.grade
    reason = _reason_for(newest, months[-1], until)
    cases = _county_cases(by_month, months)
    faults = sum(1 for record in cases if not record.planned)
    planned = len(cases) - faults
    title = f"Power outages in County {county}"
    # The counts and the listing now agree, but the order still matters: the
    # record first, what the page holds after it, so a snippet cut by width
    # leaves a true sentence behind.
    desc = (
        f"County {county}: {faults:,} fault{'' if faults == 1 else 's'} and "
        f"{planned:,} planned power cut{'' if planned == 1 else 's'} since "
        f"{data['start']}. Month-by-month totals and every outage recorded, "
        f"from ESB Networks' PowerCheck feed."
    )
    body = [
        '<a class="back" href="../index.html">← All counties</a>',
        f'<div class="chead">{_grade_chip(grade, month_label(months[-1]), reason)}',
        f"<h1>County {html.escape(county)}</h1></div>",
        f'<div class="sub">About {data["customers"][county]:,} homes and businesses · estimated from Census 2022</div>',
    ]
    # A `title` does not open on a touch screen and a bare dash reads as a
    # verdict. Which gate shut is not the reader's problem: all three are said
    # in the open, and the older months' are under the table.
    if reason:
        body.append(f'<div class="ungraded">{html.escape(reason)}.</div>')
    # Straight to the months: the newest month's card duplicated the table's
    # first row (notes/design-alignment.md § The county page became an archive).
    body.append(_county_months_html(county, data, months, until))
    if spots:
        body.append(_spots_html(spots, data["start"]))
    if cases:
        body.append(
            f'<div class="card"><h2>Outage history <span class="n">'
            f"· {len(cases):,} outage{'' if len(cases) == 1 else 's'}</span></h2>"
            f'<p class="note"><a href="{slug(county)}.csv">This list as a CSV '
            "file</a>, one row per outage, times in UTC.</p>"
        )
        body.append("".join(_case_html(record, _horizon(data)) for record in cases))
        body.append("</div>")
    else:
        body.append(
            f'<div class="card"><p class="empty">No outages have been recorded in '
            f"{html.escape(county)} since {data['start']}.</p></div>"
        )
    if areas:
        body.append(
            f'<div class="card"><h2>Areas with an outage <span class="n">'
            f"· {len(areas):,} area{'' if len(areas) == 1 else 's'}</span></h2>"
            f'<ul class="areas">{_area_items(county, areas, "../")}</ul></div>'
        )
    body.append('<div class="card"><h2>Every county</h2><p class="nav">')
    body.append(" ".join(f'<a href="{slug(c)}.html">{html.escape(c)}</a>' for c in all_counties if c != county))
    body.append("</p></div>")

    return _page(
        COUNTY_HTML,
        {
            "TITLE": html.escape(title),
            "DESC": html.escape(desc),
            "CANONICAL": f"{BASE_URL}/c/{slug(county)}.html",
            "BODY": "".join(body),
        },
    )


def fault_spots(outages):
    """[(location, faults, peak customers)], most faults first.

    ESB's own location names: 222 of the 422 in the corpus straddle more than
    one Census area, so a spot is not an area and links to no page.
    """
    faults_at = defaultdict(list)
    for outage in outages:
        # ESB's bare county name is its string for a fault out in the country,
        # the same reading the search box gives it, and not a spot
        if not outage.planned and outage.esb_location and outage.esb_location != outage.county:
            faults_at[outage.esb_location].append(outage)
    spots = [
        Spot(location, len(faults), max(outage.customers for outage in faults))
        for location, faults in faults_at.items()
        if len(faults) >= SPOT_MIN_FAULTS
    ]
    spots.sort(key=lambda spot: (-spot.faults, -spot.peak, spot.location))
    return spots[:SPOTS]


def _spots_html(spots, since):
    rows = "".join(
        f"<li>{html.escape(spot.location)}"
        '<span class="fill"></span>'
        f'<span class="n">{spot.faults} faults</span>'
        f'<span class="p">up to {spot.peak:,} customer{"" if spot.peak == 1 else "s"}</span></li>'
        for spot in spots
    )
    return (
        '<div class="card"><h2>Where faults keep happening '
        f'<span class="n">· since {since}</span></h2>'
        '<p class="note">The places ESB names on its faults, counted over every '
        "month. A name can sit in more than one Census area, so these are not "
        "the areas listed below.</p>"
        f'<ul class="areas">{rows}</ul></div>'
    )


def _cell(text):
    """A text cell, defused: one opening with a formula character, even
    behind spaces a spreadsheet trims, runs as a formula when opened."""
    if text and (text[0] in "\t\r" or text.lstrip()[:1] in ("=", "+", "-", "@")):
        return "'" + text
    return text


def county_csv(outages):
    """One county's merged events as CSV, oldest first; the columns are
    CSV_COLUMNS. The site's own rows, so a reader gets what the page counts
    rather than raw ESB ids."""
    buf = io.StringIO()
    out = csv.writer(buf, lineterminator="\n")
    out.writerow(CSV_COLUMNS)
    for outage in sorted(outages, key=lambda outage: (outage.start, int(outage.id))):
        out.writerow(
            [
                " ".join(outage.ids),
                outage.county,
                _cell(outage.town),
                _cell(outage.esb_location),
                "planned" if outage.planned else "fault",
                _cell(model.reason_label(outage.reason)),
                outage.customers,
                model.fmt_utc(outage.start),
                model.fmt_utc(outage.end),
                outage.end_src,
                model.fmt_utc(outage.est),
                model.fmt_utc(outage.first_est),
                int(outage.ongoing),
                round(outage.customer_minutes_lost(outage.start, outage.end)),
                *(outage.chain or ("", "")),
                outage.lat,
                outage.lon,
            ]
        )
    return buf.getvalue()


def area_path(county, name):
    """`a/<county>/<area>.html`. Name, not code - a code is not a filename -
    and under the county because names repeat across counties; (county, name)
    is unique over the whole CSO file, asserted in the tests."""
    return f"a/{slug(county)}/{slug(name)}.html"


def area_index(outages, sa_index):
    """[(county, [(code, name, pop, events), ...]), ...], A-Z, events newest
    first. Grouped on the census assignment, never ESB's location string,
    which fragments (uisce measured 3,866 distinct values in its feed's)."""
    by_area = defaultdict(list)
    for outage in outages:
        by_area[(outage.county, outage.town_code)].append(outage)
    by_county = defaultdict(list)
    for (county, code), events in by_area.items():
        # id breaking ties so a rebuild is reproducible
        events.sort(key=lambda outage: (outage.start, outage.id), reverse=True)
        by_county[county].append(Area(code, events[0].town, sa_index.town_pop[code], events))
    return [
        (county, sorted(areas, key=lambda area: (area.name, area.code))) for county, areas in sorted(by_county.items())
    ]


def _area_items(county, areas, prefix="", county_fallback=False):
    """The <li> rows for one county's areas, shared by areas.html and c/*.html
    so the two cannot disagree about a count; `prefix` hops up from c/.

    `county_fallback` sends a row with no page of its own to the county's
    record, which is where those outages are listed - 876 of the directory's
    1,270 rows. The county page passes it off: there it would link at itself.
    """
    items = []
    for code, name, pop, events in areas:
        count = len(events)
        if model.area_has_page(code):
            where = f'<a href="{prefix}{area_path(county, name)}">{html.escape(name)}</a>'
        elif county_fallback:
            where = f'<a href="{prefix}c/{slug(county)}.html">{html.escape(name)}</a>'
        else:
            where = html.escape(name)
        # units on every row, not a column heading that scrolls away
        items.append(
            f"<li>{where}"
            '<span class="fill"></span>'
            f'<span class="n">{count} outage{"" if count == 1 else "s"}</span>'
            f'<span class="p">{pop:,} people</span></li>'
        )
    return "".join(items)


def _areas_index_html(index):
    """The directory's body: a jump nav and one section per county."""
    nav = " · ".join(f'<a href="#c-{slug(c)}">{html.escape(c)}</a>' for c, _ in index)
    sections = []
    for county, areas in index:
        # data-county is the bare name for the search: matching the heading
        # would make "page" select every county in the country
        sections.append(
            f'<section id="c-{slug(county)}" data-county="{html.escape(county)}" '
            f'style="--n:{len(areas)}">'
            f"<h2>County {html.escape(county)} <span>· {len(areas)} "
            f"area{'' if len(areas) == 1 else 's'} · "
            f'<a href="c/{slug(county)}.html">county page</a></span></h2>'
            f'<ul class="areas">{_area_items(county, areas, county_fallback=True)}'
            "</ul></section>"
        )
    # Once, where the rows start: a fallback row looks like every other and
    # lands somewhere else. "Around ..." is 874 of the 876; the other two are
    # the city remainders, which the wording has to cover as well.
    note = (
        '<p class="note"><em>Around&nbsp;…</em> and <em>Elsewhere&nbsp;in&nbsp;…</em> '
        "areas have no page of their own — those links go to the county page.</p>"
    )
    return f"<nav>{nav}</nav>\n{note}\n{''.join(sections)}"


def _km_label(distance):
    if distance < 1.0:
        return "under 1 km"
    return f"{statusui.half_up(distance)} km"


def nearby_areas(index, sa_index):
    """{code: [(km, county, name), ...]} - each page's NEARBY_AREAS nearest
    pages: the attribution disclaimer made actionable. County lines are
    deliberately not a fence, and only paged areas qualify - a link must
    have somewhere to go."""
    pages = [
        (county, code, name)
        for county, areas in index
        for code, name, _pop, _events in areas
        if model.area_has_page(code)
    ]
    out = {}
    for _county, code, _name in pages:
        centre = sa_index.centroids[code]
        out[code] = sorted(
            (model.km(*centre, *sa_index.centroids[other_code]), other_county, other_name)
            for other_county, other_code, other_name in pages
            if other_code != code
        )[:NEARBY_AREAS]
    return out


def area_page(county, name, pop, events, nearby, data):
    """The whole body of a/<county>/<area>.html.

    Uncapped, unlike the county page's list - an area accrues a handful of
    outages, and the description promises every one. No grade, day bar or
    CML: both are calibrated to county-scale denominators (notes/area-pages.md).
    """
    cases = [case_record(outage) for outage in events]
    faults = sum(1 for outage in events if not outage.planned)
    planned = len(events) - faults
    near = "".join(
        f'<li><a href="../../{area_path(c, n)}">{html.escape(n)}</a>'
        '<span class="fill"></span>'
        f'<span class="n">{_km_label(d)}</span>'
        f'<span class="p">{"" if c == county else f"County {html.escape(c)}"}</span></li>'
        for d, c, n in nearby
    )
    body = [
        f'<a class="back" href="../../c/{slug(county)}.html">← County {html.escape(county)}</a>',
        f'<div class="chead"><h1>{html.escape(name)}</h1></div>',
        f'<div class="sub">{pop:,} people · Census 2022 · County&nbsp;{html.escape(county)}</div>',
        f'<div class="card"><h2>Every outage pinned near {html.escape(name)} '
        f'<span class="n">· {len(cases):,} outage'
        f"{'' if len(cases) == 1 else 's'}</span></h2>",
        # the one thing this page must not overclaim
        '<p class="note">Outages are filed under the Census area nearest the '
        f"fault ESB reported. A cut that hit {html.escape(name)} may be listed "
        "under a neighbouring area, and one listed here may reach far beyond "
        f"it - which is why a row can count more customers than "
        f"{html.escape(name)} has people.</p>",
        "".join(_case_html(record, _horizon(data)) for record in cases),
        "</div>",
    ]
    if near:
        body.append(
            '<div class="card"><h2>Nearby areas</h2>'
            '<p class="note">The nearest areas with a page of their own - an '
            "outage close to the boundary may be filed under one of these.</p>"
            f'<ul class="areas">{near}</ul></div>'
        )
    body.append(
        '<div class="card"><h2>Elsewhere</h2><p class="nav">'
        f'<a href="../../c/{slug(county)}.html">County {html.escape(county)}’s '
        "whole record</a> "
        f'<a href="../../index.html#county/{html.escape(quote(county))}">County&nbsp;'
        f"{html.escape(county)}’s interactive view</a></p></div>"
    )
    # the record first, what the page holds last - truncation must not turn
    # the snippet into an inventory claim (the county pages' rule)
    desc = (
        f"{name}, County {county}: {faults:,} fault{'' if faults == 1 else 's'} and "
        f"{planned:,} planned power cut{'' if planned == 1 else 's'} pinned nearby "
        f"since {data['start']}. Every one of them, newest first, from ESB "
        f"Networks' PowerCheck feed."
    )
    return _page(
        AREA_HTML,
        {
            "TITLE": html.escape(f"Power outages near {name}, County {county}"),
            "DESC": html.escape(desc),
            "CANONICAL": f"{BASE_URL}/{area_path(county, name)}",
            "BODY": "".join(body),
        },
    )


def _page(template, markers):
    """A template with the shared UI and this site's stylesheet inlined, then its markers."""
    shared = {
        "SITE-CSS": SITE_CSS.read_text(encoding="utf-8"),
        "FOOTER": _footer_line(TEMPLATE_DEPTH.get(template, 0)),
    }
    return statusui.assemble(template.read_text(encoding="utf-8"), markers | shared)


def _footer_line(depth=0):
    return statusui.footer_line("https://github.com/baz8080/esb", "not affiliated with ESB Networks or the CRU.", depth)


def _privacy_page():
    return statusui.privacy_page(
        PRIVACY_WORDS
        | {
            "CANONICAL": f"{BASE_URL}/privacy.html",
            "SITE-CSS": SITE_CSS.read_text(encoding="utf-8"),
            "BEACON": BEACON_MARKER,
            "FOOTER": _footer_line(),
        }
    )


def add_visit_counter(site_dir):
    """Only the live build calls this, so a local or test build never counts a visit."""
    for path in Path(site_dir).rglob("*.html"):
        page = path.read_text(encoding="utf-8")
        path.write_text(page.replace(BEACON_MARKER, statusui.beacon(ANALYTICS_TOKEN)), encoding="utf-8")


def _inline_data(data):
    # "<" cannot end the script or open a comment early if it never appears
    return "window.ESB_DATA = " + _dumps(data).replace("<", "\\u003c") + ";"


def write(site_dir, outages, sa_index, now, until):
    site_dir = Path(site_dir)
    (site_dir / "c").mkdir(parents=True, exist_ok=True)
    (site_dir / "h").mkdir(parents=True, exist_ok=True)

    data, by_county, months, search = build(outages, sa_index, now, until)
    index = area_index(outages, sa_index)
    county_areas = dict(index)
    nearby = nearby_areas(index, sa_index)

    (site_dir / "index.html").write_text(
        _page(SITE_HTML, {"CANONICAL": f"{BASE_URL}/", "DATA": _inline_data(data)}),
        encoding="utf-8",
    )
    # a data.js left by a build before the payload was inlined would be counted
    (site_dir / "data.js").unlink(missing_ok=True)
    # ESB_PLACES, not ESB_SEARCH: search.js is fetched lazily, so a tab opened
    # before a deploy pairs its own inlined ui.js with the current file. The
    # entries carry a slug now, and the old searchHits calls toLowerCase on
    # them - renaming with the shape means that reader gets the box's own
    # "unavailable, try reloading" instead of a dropdown stuck on "Searching".
    (site_dir / "search.js").write_text("window.ESB_PLACES = " + _dumps(search) + ";\n", encoding="utf-8")
    (site_dir / "areas.html").write_text(
        _page(
            AREAS_HTML,
            {"AREAS": _areas_index_html(index), "CANONICAL": f"{BASE_URL}/areas.html"},
        ),
        encoding="utf-8",
    )
    (site_dir / "privacy.html").write_text(_privacy_page(), encoding="utf-8")

    for county in sa_index.counties:
        by_month = shard(by_county.get(county, []), months, until)
        # A shard is written for every county, including one with nothing in it,
        # so the loader never has to tell a 404 apart from a quiet county.
        (site_dir / "h" / f"{slug(county)}.js").write_text(
            f"(window.ESB_CASES=window.ESB_CASES||{{}})[{_dumps(county)}] = " + _dumps(by_month) + ";\n",
            encoding="utf-8",
        )
        (site_dir / "c" / f"{slug(county)}.html").write_text(
            county_page(
                county,
                data,
                by_month,
                months,
                until,
                sa_index.counties,
                county_areas.get(county, ()),
                fault_spots(by_county.get(county, [])),
            ),
            encoding="utf-8",
        )
        # Every county, an empty one too: the URL is stable, like the shard's.
        (site_dir / "c" / f"{slug(county)}.csv").write_text(county_csv(by_county.get(county, [])), encoding="utf-8")

    area_paths = []
    for county, areas in index:
        for code, name, pop, events in areas:
            if not model.area_has_page(code):
                continue
            rel = area_path(county, name)
            path = site_dir / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                area_page(county, name, pop, events, nearby[code], data),
                encoding="utf-8",
            )
            area_paths.append(rel)

    lastmod = model.local(now).strftime("%Y-%m-%d")
    paths = [""] + [f"c/{slug(c)}.html" for c in sa_index.counties] + ["areas.html", "privacy.html"] + area_paths
    (site_dir / "sitemap.xml").write_text(statusui.sitemap(BASE_URL, paths, lastmod), encoding="utf-8")
    (site_dir / "robots.txt").write_text(statusui.robots(BASE_URL), encoding="utf-8")
    return data


def size_report(site_dir):
    """What a reader downloads before they touch anything; printed on every build."""
    total, report = statusui.size_report(
        site_dir, statusui.INITIAL_BUDGET, "c", "county pages", extra=[("search.js", "on first keystroke")]
    )
    # outside the initial load but printed: a crawl surface going quietly
    # empty is invisible from the field
    site_dir = Path(site_dir)
    pages = list((site_dir / "a").glob("*/*.html"))
    csvs = list((site_dir / "c").glob("*.csv"))
    report += (
        f"\n  {'county csv':<16}"
        f"{sum(p.stat().st_size for p in csvs) / 1024:8.1f} KB"
        f"   ({len(csvs)} files, on request)"
        f"\n  {'areas.html':<16}"
        f"{(site_dir / 'areas.html').stat().st_size / 1024:8.1f} KB   (standalone)"
        f"\n  {'area pages':<16}"
        f"{sum(p.stat().st_size for p in pages) / 1024:8.1f} KB"
        f"   ({len(pages)} files)"
    )
    return total, report
