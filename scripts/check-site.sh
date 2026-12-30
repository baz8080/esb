#!/usr/bin/env bash
# Tests the site and builds it on current data.
# usage: uv run scripts/check-site.sh [esb_site arguments]
# The Build site workflow runs this before taking a new statusui. statusui's CI runs it too,
# with its own copy of statusui, so don't put `uv run` in front of the commands here.
set -euo pipefail

if [ -z "${ESB_DATA_DIR:-}" ]; then
  ESB_DATA_DIR="$(mktemp -d)"
  export ESB_DATA_DIR
  trap 'rm -rf "$ESB_DATA_DIR"' EXIT
  git clone -q --depth 1 https://github.com/baz8080/esb-data "$ESB_DATA_DIR"
fi

python -m esb_outages rebuild
python -m unittest discover -s tests -t .
python -m esb_site "$@"
