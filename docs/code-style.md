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

The edit hook is `.claude/hooks/after_edit.py`, and the style check is
`tools/style_check.py`, which also refuses em dashes. Its blind spots:

- CI skips a change that touches only Markdown, so an em dash in `notes/` is caught by
  the edit hook alone.
- In JavaScript it reads declarations, function parameters and block-bodied arrows by
  pattern, not by parsing, so a one-letter name it does not expect there gets past it.
- It refuses `x`, `y` and `z` too: it cannot tell a coordinate from another
  one-letter name.

Nothing formats JavaScript, HTML or CSS here. The page scripts are inline in the
templates and the repo has no Node toolchain, so `.prettierrc.json` is unused and
the edit hook formats Python only.
