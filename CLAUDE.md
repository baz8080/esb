# Working in this repository

<!-- house-style:begin - managed by baz8080/baz8080-house-style; change it there, not here -->
@.house/CLAUDE.md
<!-- house-style:end -->

Two things live here: `esb_outages`, a collector that snapshots ESB Networks'
PowerCheck API every 30 minutes, and `esb_site`, a static site generator that
turns the result into https://baz8080.github.io/esb. **Both run on the standard
library alone** — `pyproject.toml` declares no runtime dependencies and exists
only for ruff and the dev tooling, because the collector is installed on a
Raspberry Pi by copying files. Keep it that way.

```bash
uv run python -m esb_outages --data-dir <dir> poll      # one collection pass
uv run python -m esb_outages --data-dir <dir> rebuild   # replay JSONL into esb.db
uv run python -m esb_outages --data-dir <dir> stats
uv run python -m esb_site --data-dir <dir>              # build out/site/
uv run --group dev ruff check
uv run --group dev ruff format --check
python3 tools/style_check.py                          # house style on changed lines
uv run python -m unittest discover -s tests -t .
```

Plain `python3` works for all of these too; uv only pins the interpreter, to the
3.14 in `.python-version`. That pin is the dev and CI interpreter, not the floor:
`requires-python` says **3.11**, because that is what Raspberry Pi OS bookworm
ships and the collector has to run there. `scripts/install-native.sh` gates on
the same number, and ruff takes its target from it, so the linter will not
suggest syntax the Pi cannot run. One floor covers both halves — 3.11 already
allows everything the site uses, so splitting the two is not worth a second
config.

The collected data is a separate repository, `baz8080/esb-data`, normally
checked out at `../esb-data`. Set `ESB_DATA_DIR` to it, or pass `--data-dir`.
The site tests in `tests/test_site_national.py` skip without it, so run them
with it set before shipping anything that touches the numbers.

## The UI is shared — change it upstream

The tokens, base CSS, row/bar/card components and the JS helpers that uisce, esb and lifts
all use come from [`../statusui`](https://github.com/baz8080/statusui), a **uv git dependency
pinned in `uv.lock`** (the `site` dependency group — `dependencies` stays empty for the Pi
collector) and inlined into every page at build by `statusui.assemble()`. Edit it there,
push, then `../statusui/rollout.sh` bumps the pin in all three sites and opens the PRs. This
site's own rules are `esb_site/site.css`; the shared/per-site rule is in statusui's
CLAUDE.md.

## The invariant

**The raw JSONL logs are the source of truth. The database is disposable.**
Nothing is parsed before it is written to the log, and `rebuild` replays the
logs through the same code path a live run uses. If a parse is wrong, fix it and
rebuild; never edit the logs. `json.dumps(..., sort_keys=True)` in
`store.py:_append_raw` is load-bearing — it is what lets two machines' logs be
merged with `sort -u`.

## Data-shape traps

Every one of these has already cost someone an hour:

- **There is no county field**, no Eircode, no address. Only `point.c`, a
  `"lat,lon"` *string*, and `plannerGroup`, which is an ESB depot and not a
  county. County is derived by nearest Census Small Area centroid.
- **`restoreTime` is `""`, never null**, and is only ever set once an outage
  flips to `Restored` — 10,542 of 11,199 detail bodies have it empty.
- **`Restored` overwrites the original `outageType`.** The only record that
  something was a fault is the earliest non-`Restored` type it was seen with.
- **Planned outages never restore.** `Planned → Restored` does not occur; they
  stop being listed. Not one of 675 in the first month reported a restore time.
- **Timestamps in the body are `dd/mm/yyyy HH:MM` Europe/Dublin with no offset**;
  everything at the top level of a record is ISO UTC with a `Z`.
- **Run records may lack `status`** (86 early ones do), and an observation's
  `body` is `null` when `http_status` is 404.
- **`numCustAffected` is not constant** over an outage's life, and runs about
  1.3× the count ESB finally reports even after merging. See `notes/grading.md`.
- **One real outage is several ESB ids.** A new record is opened each time a
  fault's scope changes, sharing the location and start time of its siblings.
  `model.merge_events` folds them back; never count raw ids.

## Settled — don't re-litigate without reading the note

| Decision | Where |
|---|---|
| The grade is ESB's own 4-hour/95% charter aim, not Customer Minutes Lost | `notes/grading.md` § The grade |
| The scale runs A to F inclusive. E splits the old F band at **60%**, continuing the 10-point step; every A-D cut is unmoved. The bands are anchored to a published standard, so arithmetic sets the cut and the distribution is only checked for a band nobody can reach | `notes/grading.md` § The scale grew an E (2026-08-29) |
| Why CML was rejected as the basis (scale bias, and a relative scale mislabels a good network) | `notes/grading.md` § Why not Customer Minutes Lost |
| One ESB event is one row: ids sharing a location and start time are merged, per county. A county-line event is one row per county but one event in the national counts (`model.event_count`) | `notes/grading.md` § Settled; § Splits across a county boundary are deliberate |
| The merged-id ceiling covers faults alone (under 12, against a peak of 7). It guards the merge key, not ESB's data: an over-merge deflates the counts the grade is built on. A planned ceiling loose enough to hold a staged job (21 ids at Ramstown, one per feeder section) would catch nothing | `notes/grading.md` § The id ceiling is the fault side only (2026-09-20) |
| Planned works are excluded from the grade | `notes/grading.md` § Settled |
| The county page lists **every** outage; `COUNTY_PAGE_CASES` is gone (largest page 100.7 → 127.4 KB). A count was always a proxy for bytes — if a bound is needed again, make it a byte budget | `notes/design-alignment.md` § The copy and consistency pass (2026-08-27) |
| One name per thing: the directory is "every area with an outage", the app is "County X's interactive view", heading counts read `· N outages` (row counts stay bare) | `notes/design-alignment.md` § One name per thing (2026-08-27) |
| `base.css` resets margin, not padding, so a bare `<ul>` keeps the UA's 40px indent — `ul.areas` resets its own | `notes/design-alignment.md` § `ul.areas` was indented 40px (2026-08-27) |
| Every figure beside a month is on that month's clock: the CML tile and the county month table show `minutes_lost_month`, not the annualised rate, and say "customer minutes lost" / "Minutes lost". The annualised rate survives only in the footer paragraph that names ESB's yearly 117.47 (`compare.minutes_lost`) | `notes/design-alignment.md` § The tiles say what they mean (2026-08-28) |
| Faults past the charter's 24-hour compensation mark are the `Over 24 h` column of the county page's month table, read off the same payload row as the rest of it. Not a tile: the national tile was declined (2026-08-28) and a county tile would read 0 nearly everywhere | `notes/design-alignment.md` § The county table carries the 24-hour count the footer promised (2026-09-05) |
| An outage still listed at the last poll carries `ongoing` as the case record's twelfth field, ships its estimate, and reads "still out when last checked" plus what ESB has said (expected back by, past ESB's estimate of, no estimate published, judged against the horizon rather than the last sighting); no span, because its end is the horizon. Planned works keep their schedule wording. On a merged event `ongoing` and the estimate follow the record that ended it | `notes/design-alignment.md` § An outage still out says so (2026-09-05) |
| "Restored by ESB's first estimate" is the share of faults, per outage not per customer, back no later than five minutes (`ESTIMATE_GRACE`, one-sided, the row's own line) after the **first** time ESB named (`Outage.first_est`; four in five revisions come after a miss), blank under five estimates (`MIN_ESTIMATES`). The row keeps comparing against ESB's last word. A tile beside "restored within 4 hours" on both app views and a column in the county month table; no all-time figure in the footer | `notes/design-alignment.md` § The site says how good ESB's estimates are (2026-09-05) |
| The county page's "Where faults keep happening" card ranks ESB's own location names by faults over every month: ten rows, two faults or more, no links, because 222 of 422 names straddle more than one Census area | `notes/design-alignment.md` § The county page ranks its fault spots (2026-09-06) |
| Each county page links `c/<slug>.csv`: one row per merged event, oldest first, columns in `render.CSV_COLUMNS`, written for every county and kept out of the sitemap and the budget | `notes/design-alignment.md` § The CSV (2026-09-06) |
| The national tiles carry no jargon — no "CML", "annualised" or "unplanned" — and the customer-time total is always in **customer-hours**: rolled into days or years, a unit named after a calendar span collides with a page organised by months, whether or not a given reader misreads it | `notes/design-alignment.md` § The tiles say what they mean (2026-08-28) |
| `c/<slug>.html` is an archive: no single-month card (its tiles duplicated the table's first row), and **no JavaScript** — 1,840 → 1,349 KB across 26 pages. Day bars are the app's alone | `notes/design-alignment.md` § The county page became an archive (2026-08-28) |
| The outage row explains itself: no floating `span.when`, the span inside the phrase it measures, "no restore time published" instead of "not confirmed", a restore compared against ESB's estimate rather than printed beside it, and the planned reason in the tag as a label (`Planned · line diversion`) | `notes/design-alignment.md` § The outage row stopped reading like a database row (2026-08-28) |
| ESB's six planned reasons are labelled in `model.PLANNED_REASONS`, in the site and **not** as a column in `esb.db` — the database is disposable, the collector captures rather than interprets, and an unmapped reason must still render. 15% carry no reason and nothing in the record distinguishes them | `notes/design-alignment.md` § The reason moved into the tag |
| The footer explains the grade, not the pipeline: the build cadence and the merge/repeat rule are out of it. The merge rule lives in `notes/grading.md`, not on the page | `notes/design-alignment.md` § What the footer stopped saying (2026-08-28) |
| The grade has three gates and they are different facts: **five observed days** is national (`observed_window` takes no county) and about the calendar, **five faults** is the county's own, and **`within is None`** is a county that cleared both and still has no fault that started in the month and has been restored. A fault is judged in the month it started, however long it ran. None counts "days with faults". It stays at five days: measured, that is a floor against a day-1 F, not a settling point | `notes/grading.md` § The five-day gate had nobody to explain it (2026-09-03); § A fault is judged in the month it started (2026-09-24) |
| Whichever gate withheld the letter, the sentence is printed **in the open**, not only in a chip's `title` a touch screen cannot open: under the county's name on `c/<slug>.html` and in the app's county view, under the month table for the older months, and above the county list as a count ("8 counties are not graded in September 2026: too few faults to grade fairly") because only the app sees all 26 at once. Every wording comes from `render.ungraded_reason`, mirrored once in `site.html` | `notes/grading.md` § The other two gates were hover-only (2026-09-07) |
| uisce and lifts need no such gate because they divide by time, which accrues whether or not anything happens; this site divides by the customers a fault reached, which is a sample and is `None` at zero faults | `notes/grading.md` § Why this site needs the gate |
| Storm days are *not* excluded from the grade, and the page says so | `notes/grading.md` § Settled |
| The cross-check with ESB's own figures, and the explainer that quotes it, leave out faults started on a storm day: a Dublin day with **140** or more faults (`model.STORM_FAULTS`). Grades, tiles and day colours keep them; the bars hatch the day | `notes/grading.md` § The first storm moved the cross-check (2026-10-02) |
| Ending an outage on ESB's estimate rather than its last sighting | `notes/grading.md` § Settled (measured: 1.18× vs 2.26×) |
| Customer-minutes integrated over the count, not multiplied | `notes/grading.md` § Settled |
| Nearest-centroid placement, not the water site's radius footprint | `notes/grading.md` § Settled |
| Day cells coloured by magnitude, not by presence | `notes/grading.md` § Day cells |
| Updates inline to 3, disclosure at 4+ | `notes/grading.md` § The update disclosure |
| Coalescing changes within 15 minutes into one update | `notes/grading.md` § The update disclosure |
| Repeat faults stay separate rows but are tagged as a chain | `notes/grading.md` § Repeat faults are not splits |
| Poll interval stays at 30 min; 15 min was measured and is marginal | `notes/polling.md` |
| `startTime` is immutable and back-dated, so durations measure the outage | `notes/grading.md` § Does startTime drift |
| Every measured window ends at the collection horizon, not at the build clock | `notes/grading.md` § What the clock knows |
| The index holds back what its script has not drawn: `<!--UI-WAIT-->` in the head and `data-wait` on everything the first render fills and the footer (the banner stays), released by `pending()` in `render()` before `revealMonthTab()`, which would measure a held strip as zero. Reserving height and rendering the overview at build were rejected | `notes/design-alignment.md` § The index holds back what its script has not drawn (2026-10-02) |
| The payload is an inline script in `index.html` (`render._inline_data`, `<` escaped), not a `data.js`: one response fewer, LCP 584 to 388 ms on a phone. The 500 KB budget is `index.html` alone and a stray `data.js` fails `PayloadCase`. Preloading `data.js` and writing it one more deploy were rejected | `notes/design-alignment.md` § The payload rides in index.html (2026-10-02) |
| The directory's county sections and a long list's cases past the tenth skip layout until near the screen (`content-visibility: auto`): a section's estimate is `--n` rows, a case's is its shape (plain, repeat line, timeline), `overflow-clip-margin: 6px` keeps the focus rings and timeline dots (so all of it sits inside `@supports` for it: not Safari), the first ten stay laid out, and a directory search draws every section. A constant estimate, un-skipping on `:target` and a guarded tail were rejected | `notes/design-alignment.md` § Long static lists skip layout until they are near (2026-10-02) |
| A month listed before any of its data exists says **no data yet**, never zeros: decided once by `model.month_watched` and shipped as `D.nodata`, so the county page and the app cannot disagree; nothing is counted or filed in it. It stays listed, because the month list follows the calendar | `notes/design-alignment.md` § A month the data has not reached says "no data yet" (2026-09-24) |
| Stored and computed in UTC, shown in Dublin time: months, day cells and gate dates are cut at Dublin midnight (as UTC instants, never Dublin-zoned datetimes), and case records stay UTC with only what is printed converted (`render._local`, `local()` in site.html) | `notes/grading.md` § Months and days are Dublin's (2026-09-24) |
| An outage still listed at the last poll is not judged on the charter, and a live fault runs to its last sighting, not to a passed estimate (planned works keep their schedule, issue #49) | `notes/grading.md` § An outage still listed; § A live fault runs to its last sighting (2026-09-24) |
| Peak customers means the most off while the outage was live | `notes/grading.md` § The peak is the highest count |
| Part-observed days keep their colour and say so in the tooltip | `notes/grading.md` § Short days say so |
| 2.5M customer denominator, and which DAPR figures are comparable | `notes/grading.md` § The customer denominator |
| Each run logs two lines to `runs-*.jsonl`: the list before any detail is fetched, and an `"event": "end"` line (`Store.finish_run`) carrying what a rebuild cannot derive - status, exit code, finish time, skipped count, errors. Older runs have no end line and replay from the start line alone | `notes/storms.md` § The run's end is logged after all (2026-09-24) |
| The collector pings `ESB_HEARTBEAT_URL` after every run that reached the feed, drifted or partial ones included, and never after a rejected key, an unreachable feed, a storage failure, a crash or a skipped trigger; a dead-man's monitor alerts on silence (period 30 min, grace 90). `test-alert` proves both channels | `notes/alerting.md` § The heartbeat (2026-09-06); § A run that fails partway (2026-09-24) |
| A storm can list more than a run can fetch: `ids_needing_detail` ranks by what a purge would take (listed Restored and still needing a fetch, then live never-fetched, then re-checks), every detail is committed as it lands, a run stops itself at `RUN_BUDGET_S` (22 min, four short of the backstop) and records `cut_short` (exit 0, heartbeat sent, no webhook), SIGTERM from the service unit's backstop ends the loop the same way, and the pause is 500 ms. In list order a cut-short run re-fetched the same head every run and never reached the tail | `notes/storms.md` (2026-09-06) |
| The Pi pushes every six hours and `esb-data` dispatches the site build on each push; the two crons are a fallback only, because scheduled runs here have landed 4-10h behind their cron time. The stale banner trips at 10h - above the widest legitimate age (~7h), below a missed push (13h+) | `notes/publish-cadence.md`; `STALE_AFTER` in `esb_site/render.py` |
| The banner states the data's *age* ("Updated 17 hours ago"), not its timestamp, and names no cause: from the browser a stalled build and a stalled collector look identical. A healthy overnight gap is a big number, so the warning, not the wording, carries it | `freshness()` in statusui's `ui.js`; `notes/publish-cadence.md` § The banner blamed the wrong half |
| The exact horizon left the footer (owner call, 2026-08-26) and then the county page's header (2026-08-28); it survives only as the age chip's hover title on the index. A county page's currency signal is the month table's `to 27 Aug` caveat | `notes/design-alignment.md` § The county page became an archive |
| Banner, national heading and footer formats are aligned with uisce; the merged "How these numbers are worked out" disclosure and the "Source code · not affiliated" line are the shared shape | `notes/design-alignment.md` |
| The app's county view links to `c/<slug>.html` from its own line under the heading; the wording names the difference (one month here, every month there) rather than calling itself a permalink, and uisce says the same sentence because its page stands in the same relation to its view | `notes/design-alignment.md` § The county page got a way in from the app |
| The county page's meta description states the county's record, then names what the page holds, in that order — the page caps its list, and a snippet truncated mid-sentence must not read as an inventory | `notes/design-alignment.md` § The meta description had the same shape as the link |
| The design layer is shared with uisce and lifts via `../statusui`, a uv git dependency pinned in `uv.lock` — edit upstream, then `../statusui/rollout.sh` bumps all three sites. Vendored copies were tried first and drifted within a day. `esb_site/site.css` is this site's own | `notes/grading.md` § The vendored copy became a pinned dependency; statusui's README |
| Named areas get pages at `a/<county>/<area>.html` plus the `areas.html` directory, counting merged events, with no grade, day bar or CML at that level and no outage-count floor; "Around …" EDs and city `-rest` buckets get rows, not pages | `notes/area-pages.md` |
| No page carries a "How to read this page" disclosure any more — the case row explains itself. The rule above the footer is off in `site.css` for the three static templates and re-enabled at the bottom of `site.html`, whose footer is the site's one block of prose | `notes/area-pages.md` § The area page's tail (2026-08-28) |
| Every row in `areas.html` is a link: to the area's page where it has one, to `c/<county>.html` where it does not (876 of 1,270 rows). The county page's own copy leaves them plain — there it would link at itself | `notes/area-pages.md` § The directory stopped being two-thirds unclickable |
| A search hit is an entry point, so it is a real link: an area hit goes to `a/<county>/<area>.html`, a county hit carries `c/<county>.html` in its `href` but keeps the click in the app. ESB location strings and "Around …" EDs reach no area and say "· county". The app area view was reconsidered for convergence with uisce and still declined — both sites converge on the page | `notes/area-pages.md` § Search reaches them |
| The pin is where the fault is, not who is off — area pages say "pinned near", carry the attribution disclaimer, and list the 5 nearest paged areas (pop-weighted centroids, crossing county lines) instead of pretending the attribution is exact | `notes/area-pages.md` § The pin is where the fault is |
| The fourteen towns named for their county are in `search.js` as `[name, slug]` when paged and render one row under the county's as `Sligo` + `town`; a bare county name (ESB's own string for a fault out in an ED) still stays out. The dedup that hid them was fixed upstream in statusui and the pin moved in the same PR | `notes/area-pages.md` § The county-named towns reach the box (2026-09-03) |

Decisions go in `notes/`, dated, with the rejected alternatives and their
numbers. Add a row here when one closes something off — this file carries
pointers only, never the rationale, or it becomes the thing it exists to fix.

## Style

The naming, function-size and helper rules, and what enforces them, are in
`docs/code-style.md`.

## Comments

**Comment sparingly.** Say **why**, not what - never a paraphrase of the line
below, a heading for an obviously-named block, or an explanation of a standard
flag. Do not restate a settled decision at each site that follows it: state it
once, in `notes/` or the PR, and let the code stand.

A comment earns its place only when it records something the reader cannot see:
an external system's behaviour, a measurement, a dependency nothing else
records, a reason the obvious approach was rejected, or a trap that would
otherwise be refactored away. The data-shape traps above are what that looks
like in code.

One line where one will do. If the reasoning needs a paragraph it belongs in the
commit message, the PR, or `notes/`, not above the line. No docstring on a test
whose name already says what it asserts, and none on a function whose name and
signature already say it.

## Punctuation

**No em dashes.** Not in the site's prose, the code comments, `notes/`, commit
messages, PR bodies, issue bodies or the replies in a session. The house dash is
a spaced hyphen - like this one. Where a sentence reads better without one,
write it out: "which is", "because", a colon, or two sentences. En dashes go the
same way outside a numeric range.

This binds new prose. It is not a licence for a bulk rewrite: as of 2026-08-29
this repo carries 199 em dashes and 21 en dashes across 11 files, most of them
in settled notes, and re-punctuating those is a large diff over text nobody is
reading again. Fix them on lines you are already editing.

## Before changing anything the site publishes

`tests/test_site_national.py` compares this pipeline against ESB's own published
CML, CI and CAIDI. It is the reason the grades are defensible. If it fails,
something moved in the model or in the feed — find out which before adjusting a
threshold to make it pass.

The 500 KB initial-load budget is enforced by `PayloadCase` and printed by every
build. It holds only because individual outages live in per-county shards and
never in the payload inlined into `index.html`; keep them there.
