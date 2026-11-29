"""Pipeline stage 2 — macro snapshot prefetch, callable standalone.

The OpenAlice daily pipeline fetches FRED readings + regime BEFORE the ticker
batch starts, so every analyst in the batch reads one shared snapshot instead
of the first ticker's run implicitly building it mid-batch. Same artifacts the
batch itself would produce (``~/.tradingagents/cache/macro_context/<date>.json``);
this just moves the write earlier in the sequence.

Usage:
    .venv/Scripts/python.exe my_tools/pipeline_macro.py --date 2026-11-20
"""

from __future__ import annotations

import argparse
import sys


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", required=True, help="analysis date, YYYY-MM-DD")
    parser.add_argument("--refresh", action="store_true",
                        help="re-fetch even when a snapshot already exists")
    args = parser.parse_args()

    from tradingagents.dataflows.vendors.macro_context import build_snapshot

    snapshot = build_snapshot(args.date, refresh=args.refresh)
    available = sum(1 for r in snapshot.get("readings", []) if r.get("available"))
    print(f"[macro] snapshot for {args.date}: {available} readings, "
          f"built_at={snapshot.get('built_at')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
