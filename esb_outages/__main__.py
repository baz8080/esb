"""CLI entry point: python -m esb_outages <command>"""

from __future__ import annotations

import argparse
import contextlib
import os
import sys
from pathlib import Path

from . import __version__, alert
from .client import EsbClient
from .poll import DEFAULT_DELAY_MS, milliseconds, poll_lock, run_check, run_poll
from .store import Store

DEFAULT_DATA_DIR = os.environ.get("ESB_DATA_DIR", "/data")


def _human_bytes(size: int) -> str:
    for unit in ("B", "KiB", "MiB", "GiB"):
        if size < 1024 or unit == "GiB":
            return f"{size:.1f} {unit}" if unit != "B" else f"{size} B"
        size /= 1024.0
    return f"{size:.1f} GiB"


def cmd_stats(args) -> int:
    with Store(args.data_dir) as store:
        stats = store.stats()
    print(f"outages tracked : {stats['outages']}")
    print(f"  with detail   : {stats['detailed']}")
    print(f"  finalised     : {stats['final']}")
    print(f"  DST-ambiguous : {stats['tz_ambiguous']}")
    for outage_type, count in stats["by_type"]:
        print(f"    {outage_type or '(unknown)':<10} {count}")
    print(f"field changes   : {stats['changes']}")
    print(f"runs recorded   : {stats['runs']}")
    print(f"coverage        : {stats['first_run'] or '-'} .. {stats['last_run'] or '-'}")
    print(f"raw log size    : {_human_bytes(stats['raw_bytes'])}")
    print(f"database size   : {_human_bytes(stats['db_bytes'])}")

    fetched, skipped = stats["total_fetched"], stats["total_skipped"]
    if fetched or skipped:
        pct = skipped / (fetched + skipped) * 100
        print(f"\ndetail fetches  : {fetched} made, {skipped} skipped ({pct:.0f}% avoided)")
    if stats["cut_short"]:
        # The storm signal: runs the service timeout stopped with work left.
        print(f"runs cut short  : {stats['cut_short']}")
    if stats["recent_runs"]:
        print("\nrecent runs:")
        print(
            f"  {'started':<21}{'status':<9}{'listed':>7}{'fetched':>9}{'cached':>8}{'errors':>8}"
        )
        for run in stats["recent_runs"]:
            print(
                f"  {run['started_at_utc']:<21}{run['status'] or '':<9}"
                f"{run['n_listed'] if run['n_listed'] is not None else '-':>7}"
                f"{run['n_detail_fetched'] if run['n_detail_fetched'] is not None else '-':>9}"
                f"{run['n_detail_skipped'] if run['n_detail_skipped'] is not None else '-':>8}"
                f"{run['n_errors'] if run['n_errors'] is not None else '-':>8}"
            )
    return alert.EXIT_OK


def cmd_test_alert(args) -> int:
    """Fire a real alert through the real channel.

    Exists because an untested alarm is not an alarm, and the alternative way to
    test it - deliberately breaking the API key - stops collection while you do.
    """
    if not os.environ.get("ESB_ALERT_WEBHOOK"):
        print(
            "ESB_ALERT_WEBHOOK is not set, so failures would reach nobody.\n"
            "Set it in /etc/esb-outages.env, e.g. an ntfy.sh topic URL.",
            file=sys.stderr,
        )
        return 1
    message = alert.banner(
        "ESB POLLER: TEST ALERT",
        [
            "This is a test. Nothing is wrong.",
            "",
            "If you are reading this, a real failure would have reached you too.",
        ],
    )
    print(message)
    if not alert.notify(message):
        print("alert delivery FAILED - see the warning above", file=sys.stderr)
        return 1
    print("alert delivered")
    if not os.environ.get("ESB_HEARTBEAT_URL"):
        print(
            "ESB_HEARTBEAT_URL is not set, so a collector that stops running\n"
            "would reach nobody. Set it to a dead-man's monitor's ping URL.",
            file=sys.stderr,
        )
        return alert.EXIT_OK
    if not alert.heartbeat():
        print("heartbeat delivery FAILED - see the warning above", file=sys.stderr)
        return 1
    print("heartbeat delivered")
    return alert.EXIT_OK


def _lock_held() -> int:
    # Both delete files a poll writes to: esb.db and its journal, or the log.
    print(
        "the lock is held (by a poll, the backup, or esb rebuild or compact);"
        " try again when it has finished",
        file=sys.stderr,
    )
    return 1


def cmd_rebuild(args) -> int:
    with poll_lock(Path(args.data_dir)) as acquired:
        if not acquired:
            return _lock_held()
        # Not opened first: a malformed esb.db fails the moment it is opened,
        # and rebuild deletes it unread.
        with contextlib.closing(Store(args.data_dir)) as store:
            result = store.rebuild(verbose=True)
    if result["runs"] == 0 and result["observations"] == 0:
        print("nothing to replay: no raw logs found", file=sys.stderr)
    return alert.EXIT_OK


def cmd_compact(args) -> int:
    with poll_lock(Path(args.data_dir)) as acquired:
        if not acquired:
            return _lock_held()
        # Only raw/, so not opened: a malformed esb.db must not stop it.
        done = Store(args.data_dir).compact()
    print(f"compacted {len(done)} file(s): {', '.join(done) or 'none'}")
    return alert.EXIT_OK


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog="esb_outages", description="Collect ESB Networks outage data."
    )
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument(
        "--data-dir", default=DEFAULT_DATA_DIR, help="storage root (env: ESB_DATA_DIR)"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_poll = sub.add_parser("poll", help="run one collection pass (the scheduled command)")
    p_poll.add_argument(
        "--delay-ms",
        type=milliseconds,
        default=None,
        help=(
            "pause between detail requests, 0 or more "
            f"(env: ESB_POLL_DELAY_MS, default {DEFAULT_DELAY_MS})"
        ),
    )
    sub.add_parser("check", help="verify the API key and connectivity; writes nothing")
    sub.add_parser(
        "test-alert", help="send a test alert through ESB_ALERT_WEBHOOK and ESB_HEARTBEAT_URL"
    )
    sub.add_parser("rebuild", help="rebuild the database from the raw JSONL logs")
    sub.add_parser("stats", help="summarise what has been collected")
    sub.add_parser("compact", help="gzip raw logs from previous months")

    args = parser.parse_args(argv)

    if args.command == "poll":
        return run_poll(args.data_dir, delay_ms=args.delay_ms)
    if args.command == "check":
        return run_check(EsbClient())
    if args.command == "test-alert":
        return cmd_test_alert(args)
    if args.command == "rebuild":
        return cmd_rebuild(args)
    if args.command == "stats":
        return cmd_stats(args)
    if args.command == "compact":
        return cmd_compact(args)
    return alert.EXIT_OK  # pragma: no cover - argparse enforces a command


if __name__ == "__main__":
    sys.exit(main())
