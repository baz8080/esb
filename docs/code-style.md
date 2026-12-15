# Code style

Adds to `.house/style/`. Everything there applies.

## Owner's rules

- **Rule 1:** `ym` is the `"2026-08"` month key that the model, the payload and the
  site's script all share, and keeps its name. In `site.html`, `D` is the payload,
  and `notes/` and `CLAUDE.md` refer to it by that name (`D.nodata`).
- **Rule 1:** a measure is named for what it is (`minutes_lost`, not `cml`), but CI
  and CAIDI keep their acronyms, because the tests check them against ESB's published
  figures under those names.

## Named fields here (rule 2)

A row that ships as a JSON array is a `NamedTuple` in Python (`render.Case`,
`MonthRow`, `NationalMonth`) and a field list plus `named()` in `site.html`; a test
keeps the two in step.

## Shared helpers (rule 3)

- UTC record timestamps: `model.parse_utc` and `model.fmt_utc`
- Dublin wall clock: `model.local`, `model.midnight` and `render._local`
- ESB's own `dd/mm/yyyy` strings: `parse.parse_esb_datetime`
- Escaping: `html.escape` in Python, statusui's `esc` in the page scripts
- Test fixtures, fake servers and quiet runs: `tests/helpers.py`

## CSS

The colour and size tokens are statusui's custom properties (`--ink`, `--muted`,
`--border`, `--good`, `--serious` and the rest, in its `base.css`), and the shared
looks live there too. `esb_site/site.css` holds only this site's own rules; its
custom properties `--case`, `--rep` and `--tl` are layout estimates for
`content-visibility`, not tokens.

## What enforces them

- A Claude Code hook (`.claude/hooks/after_edit.py`) runs `ruff format` on every
  Python file Claude edits, then the style check.
- `tools/style_check.py` reads only the lines a branch adds or changes. Besides
  one-letter names and comments naming a person and a date, it refuses em dashes.
  CI runs it against the merge commit's first parent; locally it compares against
  the newer of `main` and `origin/main`.

Its blind spots:

- CI skips a change that touches only Markdown, so an em dash in `notes/` is caught by
  the edit hook alone.
- In JavaScript it reads declarations, function parameters and block-bodied arrows by
  pattern, not by parsing, so a one-letter name it does not expect there gets past it.
- It is stricter than rule 1 on the plane coordinates `x`, `y` and `z`: it refuses
  them, because it cannot tell a coordinate from any other one-letter name.

Nothing formats JavaScript, HTML or CSS here. The page scripts are inline in the
templates and the repo has no Node toolchain, so `.prettierrc.json` is unused and
the edit hook formats Python only.
