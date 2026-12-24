"""CLI entry point: python -m esb_site"""

from __future__ import annotations

import argparse
import os
import sys
from datetime import UTC, datetime
from pathlib import Path

import statusui

from . import model, render

DEFAULT_DATA_DIR = os.environ.get("ESB_DATA_DIR", "/var/lib/esb-outages")
DEFAULT_OUT = "out/site"


def parse_now(value):
    """UTC when it carries no offset, converted when it does."""
    when = datetime.fromisoformat(value)
    return when.replace(tzinfo=UTC) if when.tzinfo is None else when.astimezone(UTC)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="esb_site", description="Build the static ESB outage status site.")
    parser.add_argument("--data-dir", default=DEFAULT_DATA_DIR, help="collector storage root (env: ESB_DATA_DIR)")
    parser.add_argument("--out", default=DEFAULT_OUT, help=f"output directory ({DEFAULT_OUT})")
    parser.add_argument(
        "--now",
        default=None,
        help="override the build clock, as an ISO timestamp, UTC unless it carries an offset",
    )
    parser.add_argument(
        "--fail-over-budget",
        action="store_true",
        help="exit 1 when the initial load is over 500 KB",
    )
    parser.add_argument("--live", action="store_true", help="add the visit counter, for the published site only")
    args = parser.parse_args(argv)

    db_path = Path(args.data_dir) / "esb.db"
    if not db_path.exists():
        print(
            f"no database at {db_path}\nrun: python -m esb_outages --data-dir {args.data_dir} rebuild",
            file=sys.stderr,
        )
        return 1

    now = parse_now(args.now) if args.now else datetime.now(UTC)

    sa_index = model.SmallAreaIndex.load()
    outages, unplaced, until = model.load_outages(db_path, sa_index, now)
    if not outages:
        print("no placeable outages in the database", file=sys.stderr)
        return 1

    render.write(args.out, outages, sa_index, now, until)
    if args.live:
        render.add_visit_counter(args.out)

    national = model.national_minutes_lost(outages, until)
    print(f"built {args.out} from {len(outages)} outages across {len(sa_index.counties)} counties")
    if unplaced:
        print(f"  {unplaced} outage(s) had coordinates too far from any Small Area to place")
    # The horizon, not the clock: everything measured stops here, and a gap
    # between the two is a collector that has stopped rather than a quiet week.
    lag = now - until
    print(f"  data covers up to {until:%Y-%m-%d %H:%M}Z ({lag.total_seconds() / 3600:.1f}h behind)")
    if lag > render.STALE_AFTER:
        print(
            "  WARNING: the collected data is stale; days past the horizon are published as no-data",
            file=sys.stderr,
        )
    print(
        f"  national unplanned rate {national:.1f} CML/yr  (ESB published {model.ESB_NATIONAL_MINUTES_LOST} for 2024)"
    )
    total, report = render.size_report(args.out)
    print(report)
    return statusui.budget_exit(total, statusui.INITIAL_BUDGET, args.fail_over_budget)


if __name__ == "__main__":
    sys.exit(main())
