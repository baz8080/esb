# Code style

The aim is code that reads as though a careful person wrote it. `CLAUDE.md`
carries the comment and punctuation rules. This page carries the rest.

## The rules

1. **Names say what a thing is.** No one-letter names, except in a
   comprehension or a lambda (`[o.id for o in outages]`), as a loop counter
   (`i`, `j`), or as the throwaway `_`. Name a function for what it returns or
   does. Two-letter codes break the same rule: write `store`, not `st`, and
   `log_file`, not `fh`. The exceptions are pairs whose meaning is the pair
   (`lo, hi`), names everyone reads the same way (`db`, `id`, `ts`), and `ym`,
   the `"2026-08"` month key that the model, the payload and the site's
   script all share. In `site.html`, `D` is the payload, and `notes/` and
   `CLAUDE.md` refer to it by that name (`D.nodata`).
2. **Fields have names, not positions.** `record.est`, not `record[10]`. A
   row that ships as a JSON array is a `NamedTuple` in Python (`render.Case`,
   `MonthRow`, `NationalMonth`) and a field list plus `named()` in
   `site.html`; a test keeps the two in step. Elsewhere unpack
   (`start, end = interval`) or use a named regex group. `[0]` and `[-1]` for
   first and last are fine. Name a measure for what it is: `minutes_lost`,
   not `cml`. CI and CAIDI keep their acronyms because the tests check them
   against ESB's published figures under those names.
3. **One name, one job.** Look for a helper before writing one:
   - UTC record timestamps: `model.parse_utc` and `model.fmt_utc`
   - Dublin wall clock: `model.local`, `model.midnight` and `render._local`
   - ESB's own `dd/mm/yyyy` strings: `parse.parse_esb_datetime`
   - Test fixtures, fake servers and quiet runs: `tests/helpers.py`

   Two helpers with the same name must do the same thing.
4. **A function fits a screen**, about 50 lines. Pull steps out into helpers
   whose names read like an outline.
5. **One thing per line.** `ruff format` owns layout, so don't pack logic into
   one long expression.
6. **A comment gives the reason in a line or two.** Who, when, and PR or issue
   numbers go in the commit message. If a deliberate owner's rule needs to stay
   in the code, state it as a plain sentence ("Owner's rule: ...") so nobody
   undoes it.
7. **No dead code**, stale comments or commented-out code.
8. **CSS reuses shared looks.** Give a look one rule that lists every selector
   using it, under a comment naming it. Shared looks belong upstream in
   statusui. Class names are words.

Tidy the code a change touches, not the whole file. If a fix touches lines
that break a rule, fix those lines in the same change and offer the rest of the
file as its own PR.

## What enforces them

- **`ruff format`** runs in CI (`ruff format --check`), and a Claude Code hook
  (`.claude/hooks/after_edit.py`) runs it on every Python file Claude edits.
  The commit that first formatted the repository is listed in
  `.git-blame-ignore-revs`. Run
  `git config blame.ignoreRevsFile .git-blame-ignore-revs` once to make blame
  skip it.
- **`tools/style_check.py`** reads only the lines a branch adds or changes.
  It refuses three things:
  - one-letter names in Python, and in JavaScript in `.js` and `.html` files
  - comments that name a person and a date
  - em dashes

  CI runs it against the merge commit's first parent. Locally it compares
  against the newer of `main` and `origin/main`, and the edit hook runs it
  after every edit. It exits 1 on findings and 2 when it could not look.
  CI skips a change that touches only Markdown, so an em dash in `notes/` is
  caught by the edit hook alone.
  Old lines are left alone. A changed line counts as new, so renaming a name
  there means renaming every use of it.
