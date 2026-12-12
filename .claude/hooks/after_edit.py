"""PostToolUse hook: format an edited Python file, then style-check it.

Exit 2 hands the findings back to the session that made the edit.
"""

import json
import shutil
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]


def format_file(path):
    if shutil.which("uv"):
        subprocess.run(
            ["uv", "run", "-q", "--group", "dev", "ruff", "format", "-q", path], cwd=REPO
        )
    elif shutil.which("ruff"):
        subprocess.run(["ruff", "format", "-q", path], cwd=REPO)


def main():
    try:
        path = json.load(sys.stdin)["tool_input"]["file_path"]
    except (ValueError, KeyError, TypeError):
        return 0
    if path.endswith(".py"):
        format_file(path)
    check = subprocess.run(
        [sys.executable, str(REPO / "scripts" / "style_check.py"), path],
        cwd=REPO,
        capture_output=True,
        text=True,
    )
    if check.returncode == 1:
        print(check.stdout, file=sys.stderr, end="")
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
