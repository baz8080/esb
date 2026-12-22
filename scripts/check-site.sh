#!/usr/bin/env bash
# Tests the site and builds it on current data. Run by this repo's Build site workflow before
# it takes a new statusui, and by statusui's CI: uv run scripts/check-site.sh
# The commands are bare so that statusui's CI can run them with its own copy of statusui.
set -euo pipefail

if [ -z "${ESB_DATA_DIR:-}" ]; then
  ESB_DATA_DIR="$(mktemp -d)"
  export ESB_DATA_DIR
  git clone -q --depth 1 https://github.com/baz8080/esb-data "$ESB_DATA_DIR"
fi

python -m esb_outages rebuild
python -m unittest discover -s tests -t .
python -m esb_site
