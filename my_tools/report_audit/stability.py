"""Across re-runs of one session: did the answer hold?

Why this exists: the only way to judge a stabilisation change is to run the same
names again on the same data and compare. Reading two reports side by side by
hand shows *that* something moved; it does not show how far, in which direction,
or whether the target drifted with the rating.

Usage:
    .venv/Scripts/python.exe my_tools/report_audit/stability.py --date 2026-11-10 --horizon position
    ... --tickers AAPL,GS,BE,QBTS,QCOM      only these names
    ... --last 2                            only the two most recent batches

It reads the per-batch archives under ``my_tools/state/runs/`` (written when a
batch finishes). It never reads the live decisions file: that one is overwritten
by the next run, which is exactly the history this tool needs to keep.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
RUNS = ROOT / "my_tools" / "state" / "runs"

SHORT = {"Buy": "Buy", "Overweight": "OW", "Hold": "Hold",
         "Underweight": "UW", "Sell": "Sell", "REVIEW": "REV"}
SIDE = {"Buy": 1, "Overweight": 1, "Hold": 0, "Underweight": -1, "Sell": -1}


def load(date: str, horizon: str) -> list[tuple[str, dict[str, dict]]]:
    """Every archived batch for that date+horizon, oldest first."""
    batches = []
    for path in sorted(RUNS.glob(f"{date}-{horizon}-*.json")):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        stamp = path.stem.rsplit("-", 1)[-1]
        batches.append((stamp, payload.get("results") or {}))
    return batches


def target_text(entry: dict) -> str:
    value = entry.get("target_price")
    return f"{value:g}" if isinstance(value, (int, float)) else "—"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", required=True)
    parser.add_argument("--horizon", default="position")
    parser.add_argument("--tickers", default="")
    parser.add_argument("--last", type=int, default=0, help="keep only the last N batches")
    args = parser.parse_args()

    batches = load(args.date, args.horizon)
    if not batches:
        raise SystemExit(f"no archived batches for {args.date}/{args.horizon} under {RUNS}")
    if args.last:
        batches = batches[-args.last:]

    wanted = [t.strip().upper() for t in args.tickers.split(",") if t.strip()]
    tickers = wanted or sorted({t for _, rows in batches for t in rows})

    width = 18
    print(f"{args.date} · {args.horizon} · {len(batches)} archived batches")
    print("ticker ".ljust(7) + "".join(f"run{i + 1} {stamp}".ljust(width)
                                       for i, (stamp, _) in enumerate(batches)))
    for ticker in tickers:
        cells = []
        for _, rows in batches:
            entry = rows.get(ticker) or {}
            rating = entry.get("rating")
            if not rating:
                cells.append("—".ljust(width))
                continue
            cells.append(f"{SHORT.get(rating, rating)} {target_text(entry)}".ljust(width))
        print(ticker.ljust(7) + "".join(cells))

    print("\n每轮与上一轮相比：")
    for index in range(1, len(batches)):
        prev, now = batches[index - 1][1], batches[index][1]
        shared = [t for t in tickers if (prev.get(t) or {}).get("rating")
                  and (now.get(t) or {}).get("rating")]
        same = [t for t in shared if prev[t]["rating"] == now[t]["rating"]]
        flipped = [t for t in shared if SIDE.get(prev[t]["rating"], 0)
                   * SIDE.get(now[t]["rating"], 0) < 0]
        print(f"  run{index} → run{index + 1}: {len(same)}/{len(shared)} 评级未变，"
              f"{len(shared) - len(same)} 变，{len(flipped)} 反向"
              + (f"（{', '.join(flipped)}）" if flipped else ""))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
