import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

from tests.test_scripts import GIT_ENV, git

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "tools"))
import style_check  # noqa: E402

EM_DASH = "\u2014"


def every_line(source):
    return set(range(1, len(source.splitlines()) + 1))


def messages(path, source, lines=None):
    found = style_check.file_findings(path, source, every_line(source) if lines is None else lines)
    return [message.split(":")[0] for _, message in found]


class ChangedLinesCase(unittest.TestCase):
    def test_hunks_give_new_side_line_numbers(self):
        diff = textwrap.dedent("""\
            diff --git a/a.py b/a.py
            --- a/a.py
            +++ b/a.py
            @@ -3 +3,2 @@ def f():
            @@ -10,2 +11 @@
            @@ -20 +20,0 @@
            diff --git a/gone.py b/gone.py
            --- a/gone.py
            +++ /dev/null
            @@ -1 +0,0 @@
            """)
        self.assertEqual(style_check.changed_lines(diff), {"a.py": {3, 4, 11}})


class PythonNamesCase(unittest.TestCase):
    def test_refuses_one_letter_names_where_they_are_declared(self):
        source = textwrap.dedent("""\
            def total(x, *, y=1, **k):
                n = 0
                for o in x:
                    n += o
                with open("f") as f:
                    pass
                try:
                    pass
                except ValueError as e:
                    pass
                if (m := 3):
                    pass
            """)
        found = style_check.file_findings("a.py", source, every_line(source))
        named = sorted(message.split("`")[1] for _, message in found)
        self.assertEqual(named, ["e", "f", "k", "m", "n", "n", "o", "x", "y"])

    def test_allows_comprehensions_lambdas_counters_and_the_throwaway(self):
        source = textwrap.dedent("""\
            ids = [o.id for o in outages if o]
            by_start = sorted(outages, key=lambda o: o.start)
            for i in range(3):
                for _ in range(2):
                    pass
            """)
        self.assertEqual(messages("a.py", source), [])

    def test_a_counter_name_is_only_allowed_as_a_loop_variable(self):
        source = "i = load()\n\n\ndef place(j):\n    return j\n"
        self.assertEqual(len(messages("a.py", source)), 2)

    def test_a_loop_counter_is_allowed(self):
        source = "for i in range(3):\n    for k in range(2):\n        pass\n"
        self.assertEqual(messages("a.py", source), [])

    def test_only_changed_lines_are_read(self):
        source = "n = 1\ncount = 2\n"
        self.assertEqual(messages("a.py", source, {2}), [])
        self.assertEqual(len(messages("a.py", source, {1})), 1)

    def test_unparseable_source_is_a_finding_not_a_crash(self):
        self.assertEqual(messages("a.py", "def (:\n"), ["does not parse"])


class CommentsCase(unittest.TestCase):
    def test_refuses_a_comment_naming_a_person_and_a_date(self):
        for comment in (
            "# Changed by Barry on 2026-08-27",
            "# per @baz8080, 2026-09-01",
            "# asked Dana Sep 3, 2026",
        ):
            with self.subTest(comment):
                self.assertEqual(len(messages("a.py", comment + "\n")), 1)

    def test_a_date_about_the_data_alone_is_fine(self):
        for comment in (
            "# The first poll landed at 2026-07-31T21:02:11Z.",
            "# DAPR 2024 was issued September 2025",
            "# measured by Census area, not depot",
            "# counted from September 3, 2026",
        ):
            with self.subTest(comment):
                self.assertEqual(messages("a.py", comment + "\n"), [])

    def test_a_string_is_not_a_comment(self):
        self.assertEqual(messages("a.py", 'note = "# by Barry 2026-08-27"\n'), [])


class ScriptCase(unittest.TestCase):
    def test_refuses_one_letter_declarations_and_parameters(self):
        source = textwrap.dedent("""\
            var m = 1;
            function setMonth(m) {}
            rows.forEach(function (c, t) {
            items.map((r) => {
            items.map(r => {
            """)
        self.assertEqual(len(messages("site.html", source)), 6)

    def test_allows_one_line_callbacks_counters_and_strings(self):
        source = textwrap.dedent("""\
            var ids = rows.map((r) => r.id);
            var names = rows.map(function (r) { return r.name; });
            for (var i = 0; i < n; i++) {}
            var label = "var x = function (y) {";
            """)
        self.assertEqual(messages("site.html", source), [])

    def test_a_comment_naming_a_person_and_a_date_in_script(self):
        self.assertEqual(len(messages("a.js", "count++; // fixed by Barry 2026-08-27\n")), 1)


class DashCase(unittest.TestCase):
    def test_refuses_an_em_dash_in_any_checked_file(self):
        for path in ("a.py", "site.html", "site.css", "notes/a.md"):
            with self.subTest(path):
                self.assertEqual(messages(path, f"# x {EM_DASH} y\n"), ["em dash"])

    def test_an_old_em_dash_is_left_alone(self):
        self.assertEqual(messages("notes/a.md", f"x {EM_DASH} y\nnew line\n", {2}), [])


class AgainstARepoCase(unittest.TestCase):
    """The command end to end, against a throwaway repository."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        git(self.root, "init", "-q", "-b", "main")
        (self.root / "old.py").write_text("n = 1\n")
        git(self.root, "add", ".")
        git(self.root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "base")
        git(self.root, "checkout", "-qb", "work")

    def tearDown(self):
        self._tmp.cleanup()

    def run_check(self, *args):
        return subprocess.run(
            [sys.executable, str(REPO / "tools" / "style_check.py"), *args],
            cwd=self.root,
            capture_output=True,
            text=True,
            env=GIT_ENV,
        )

    def test_clean_branch_exits_zero_despite_old_findings(self):
        (self.root / "old.py").write_text("n = 1\ncount = 2\n")
        result = self.run_check()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_a_new_finding_in_a_changed_or_untracked_file_exits_one(self):
        (self.root / "old.py").write_text("n = 1\nk = 2\n")
        (self.root / "new.py").write_text("def f(x):\n    return x\n")
        result = self.run_check()
        self.assertEqual(result.returncode, 1)
        self.assertIn("old.py:2:", result.stdout)
        self.assertIn("new.py:1:", result.stdout)
        self.assertNotIn("old.py:1:", result.stdout)

    def test_paths_narrow_the_report(self):
        (self.root / "old.py").write_text("n = 1\nk = 2\n")
        (self.root / "new.py").write_text("def f(x):\n    return x\n")
        result = self.run_check(str(self.root / "new.py"))
        self.assertNotIn("old.py", result.stdout)

    def test_a_base_that_does_not_exist_exits_two(self):
        self.assertEqual(self.run_check("--base", "no-such-ref").returncode, 2)

    def test_no_main_branch_exits_two(self):
        git(self.root, "branch", "-qm", "main", "trunk")
        self.assertEqual(self.run_check().returncode, 2)


if __name__ == "__main__":
    unittest.main()
