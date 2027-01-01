# Code style

Adds to `.house/style/`. Everything there applies.

## Names here (rule 1)

- Owner's rule: `ym` is the `"2026-08"` month key that the model, the payload and
  the site's script all share, and keeps its name. In `site.html`, `D` is the
  payload, and `notes/` and `CLAUDE.md` refer to it by that name (`D.nodata`).
- Owner's rule: a measure is named for what it is (`minutes_lost`, not `cml`), but
  CI and CAIDI keep their acronyms, because the tests check them against ESB's
  published figures under those names.

## Named fields here (rule 2)

Rows that ship as JSON arrays are `render.Case`, `MonthRow` and `NationalMonth` in
Python, and a field list plus `named()` in `site.html`; a test keeps the two in step.

## Shared helpers (rule 3)

- UTC record timestamps: `model.parse_utc` and `model.fmt_utc`
- Dublin wall clock: `model.local`, `model.midnight` and `render._local`
- ESB's own `dd/mm/yyyy` strings: `parse.parse_esb_datetime`
- Escaping: `html.escape` in Python, statusui's `esc` in the page scripts
- Test fixtures, fake servers and quiet runs: `tests/helpers.py`

## Code copied between repos

Some files here are close copies of files in another repo. If you fix a bug in one, check the other.

- `client.py`, `alert.py` and `__main__.py` in `esb_outages/`: copies are in `lift_status/` in lifts
- `esb_site/__main__.py`: a copy is in `lift_site/` in lifts
- `scripts/install-native.sh` and `tests/test_site_css.py`: in lifts
- `scripts/check-site.sh`: in lifts and rail-delays
- `tests/test_ui_globals.py`: in lifts and uisce

## The statusui pin

- **Owner's rule, pull-requests "Branch, draft, ready" 1:** the Build site workflow commits a new
  statusui pin to `main` without a PR, after this site's tests and build pass. The change was
  looked at in statusui's own PR. Nothing else in `uv.lock` moves this way.

## CSS

The colour and size tokens are statusui's custom properties (`--ink`, `--muted`,
`--border`, `--good`, `--serious` and the rest, in its `base.css`), and the shared
looks live there too. `esb_site/site.css` holds only this site's own rules; its
custom properties `--case`, `--rep` and `--tl` are layout estimates for
`content-visibility`, not tokens.

## What enforces them

The shared edit hook and style check. Here the check refuses an em dash in
strings and Markdown too, not only in comments, and allows the names `ym` and `D`.
Both are set in the house style's list of repos.

Nothing formats JavaScript, HTML or CSS here. The page scripts are inline in the
templates and the repo has no Node toolchain, so `.prettierrc.json` is unused and
the edit hook formats Python only.
