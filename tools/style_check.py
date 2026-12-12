"""Refuse house-style breaks on the lines a branch adds or changes.

Checks one-letter names, comments that name a person and a date, and em
dashes. Old lines are left alone: docs/code-style.md says why. Exit 0 when
clean, 1 on findings, 2 when it could not look.

    python3 tools/style_check.py              # against the newer of main, origin/main
    python3 tools/style_check.py --base HEAD^1  # a PR's merge commit in CI
"""

import argparse
import ast
import io
import os
import re
import subprocess
import sys
import tokenize
from pathlib import Path

CHECKED_SUFFIXES = (".py", ".html", ".js", ".css", ".sh", ".md")
# Outside a comprehension or a lambda, the throwaway name is the only one-letter
# name allowed, and loop counters the only others.
THROWAWAY = {"_"}
COUNTERS = {"i", "j"}
MONTHS = "January|February|March|April|May|June|July|August|September|October|November|December"

DATE = re.compile(
    r"\b20\d\d-\d\d-\d\d\b"
    r"|\b(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.? \d{1,2},? 20\d\d\b"
)
PERSON = re.compile(
    rf"@[A-Za-z][\w-]+|\b(by|per|asked|said|from|thanks to)\s+(?!(?:{MONTHS})\b)[A-Z][a-z]+\b"
)
JS_ONE_LETTER = re.compile(
    r"\b(?:var|let|const)\s+(?P<declared>[A-Za-z])\b"
    r"|\bfunction\s+\w+\s*\((?P<named_params>[^)]*)\)"
    r"|\bfunction\s*\((?P<anon_params>[^)]*)\)\s*\{\s*$"
    r"|\((?P<arrow_params>[^()]*)\)\s*=>\s*\{\s*$"
    r"|\b(?P<arrow_param>[A-Za-z])\s*=>\s*\{\s*$"
)
JS_STRING = re.compile(r"""(["'`])(?:\\.|(?!\1).)*\1""")


class CannotLook(Exception):
    pass


def git(*args):
    try:
        run = subprocess.run(["git", *args], capture_output=True, text=True, check=True)
    except (OSError, subprocess.CalledProcessError) as error:
        raise CannotLook(f"git {' '.join(args)}: {error}") from error
    return run.stdout


def default_base():
    """The merge-base with whichever of main and origin/main is newer."""
    newest, newest_time = None, -1
    for ref in ("main", "origin/main"):
        try:
            commit_time = int(git("log", "-1", "--format=%ct", ref).strip())
        except CannotLook:
            continue
        if commit_time > newest_time:
            newest, newest_time = ref, commit_time
    if newest is None:
        raise CannotLook("neither main nor origin/main exists")
    return git("merge-base", "HEAD", newest).strip()


def changed_lines(diff_text):
    """{path: set of line numbers} from `git diff -U0` output."""
    changed, path = {}, None
    for line in diff_text.splitlines():
        if line.startswith("+++ "):
            target = line[4:]
            path = target[2:] if target.startswith("b/") else None
            if path:
                changed.setdefault(path, set())
        elif line.startswith("@@") and path:
            hunk = re.match(r"@@ -\S+ \+(?P<start>\d+)(?:,(?P<count>\d+))? @@", line)
            start = int(hunk["start"])
            count = int(hunk["count"] if hunk["count"] is not None else 1)
            changed[path].update(range(start, start + count))
    return {path: lines for path, lines in changed.items() if lines}


def branch_changes(base):
    diff = git(
        "-c",
        "core.quotePath=false",
        "diff",
        "-U0",
        "--no-color",
        "--no-ext-diff",
        base,
        "--",
        *_globs(),
    )
    changed = changed_lines(diff)
    untracked = git(
        "-c", "core.quotePath=false", "ls-files", "--others", "--exclude-standard", "--", *_globs()
    )
    for path in untracked.splitlines():
        line_count = len(Path(path).read_text(errors="replace").splitlines())
        changed[path] = set(range(1, line_count + 1))
    return changed


def _globs():
    return [f"*{suffix}" for suffix in CHECKED_SUFFIXES]


def python_findings(source, lines):
    """A file that does not parse is a finding wherever the error is."""
    try:
        tree = ast.parse(source)
    except SyntaxError as error:
        return [(error.lineno or 1, f"does not parse: {error.msg}")]
    findings = []
    for node, name, kind in _python_names(tree):
        allowed = THROWAWAY | (COUNTERS if kind == "loop variable" else set())
        if node.lineno in lines and len(name) == 1 and name not in allowed:
            findings.append((node.lineno, f"one-letter {kind} `{name}`: name what it is"))
    findings += _comment_findings(_python_comments(source), lines)
    return findings


def _python_names(tree):
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            arguments = node.args
            for argument in [*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs]:
                yield argument, argument.arg, "parameter"
            for argument in (arguments.vararg, arguments.kwarg):
                if argument:
                    yield argument, argument.arg, "parameter"
        elif isinstance(node, ast.ExceptHandler) and node.name:
            yield node, node.name, "exception name"
        elif isinstance(node, ast.Assign | ast.AnnAssign | ast.AugAssign | ast.NamedExpr):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                yield from _stored(target, "variable")
        elif isinstance(node, ast.For | ast.AsyncFor):
            yield from _stored(node.target, "loop variable")
        elif isinstance(node, ast.withitem) and node.optional_vars:
            yield from _stored(node.optional_vars, "variable")


def _stored(target, kind):
    for node in ast.walk(target):
        if isinstance(node, ast.Name):
            yield node, node.id, kind


def _python_comments(source):
    try:
        for token in tokenize.generate_tokens(io.StringIO(source).readline):
            if token.type == tokenize.COMMENT:
                row, _ = token.start
                yield row, token.string
    except (tokenize.TokenError, SyntaxError):
        return


def _comment_findings(comments, lines):
    return [
        (number, "comment names a person and a date: put who and when in the commit")
        for number, text in comments
        if number in lines and DATE.search(text) and PERSON.search(text)
    ]


def script_findings(source, lines):
    """JavaScript in .js and inline in .html, read a line at a time."""
    findings, comments = [], []
    for number, line in enumerate(source.splitlines(), 1):
        if number not in lines:
            continue
        code, _, comment = JS_STRING.sub('""', line).partition("//")
        if comment:
            comments.append((number, comment))
        for match in JS_ONE_LETTER.finditer(code):
            declared = match["declared"] or match["arrow_param"]
            parameters = (
                match["named_params"] or match["anon_params"] or match["arrow_params"] or ""
            ).split(",")
            short = [declared] if declared else [part.strip() for part in parameters]
            for name in short:
                if len(name) == 1 and name.isalpha() and name not in THROWAWAY | COUNTERS:
                    findings.append((number, f"one-letter name `{name}`: name what it is"))
    return findings + _comment_findings(comments, lines)


def dash_findings(source, lines):
    return [
        (number, "em dash: the house dash is a spaced hyphen")
        for number, line in enumerate(source.splitlines(), 1)
        if number in lines and "\u2014" in line
    ]


def file_findings(path, source, lines):
    findings = dash_findings(source, lines)
    if path.endswith(".py"):
        findings += python_findings(source, lines)
    elif path.endswith((".js", ".html")):
        findings += script_findings(source, lines)
    return sorted(findings)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--base", help="commit to compare against")
    parser.add_argument("paths", nargs="*", help="only report these files")
    args = parser.parse_args(argv)
    wanted = {Path(path).resolve() for path in args.paths}
    try:
        os.chdir(git("rev-parse", "--show-toplevel").strip())
        changes = branch_changes(args.base or default_base())
    except CannotLook as error:
        print(f"style_check: could not look: {error}", file=sys.stderr)
        return 2
    if wanted:
        changes = {path: lines for path, lines in changes.items() if Path(path).resolve() in wanted}
    total = 0
    for path, lines in sorted(changes.items()):
        if not Path(path).is_file():
            continue
        for number, message in file_findings(path, Path(path).read_text(errors="replace"), lines):
            print(f"{path}:{number}: {message}")
            total += 1
    if total:
        print(f"style_check: {total} finding(s) on changed lines; see docs/code-style.md")
    return 1 if total else 0


if __name__ == "__main__":
    sys.exit(main())
