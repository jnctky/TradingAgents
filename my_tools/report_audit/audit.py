"""Batch audit: read one day's decisions + reports and list what needs a human look.

Why this exists: after a 22-ticker batch the question "are these reports any
good" cannot be answered by opening PDFs one by one. The pipeline already
records the facts that matter — rating, confidence, target price, the vendor
trace verdict, the horizon validator — and the report text carries the rest.
This collects them into one screen so the review starts from evidence.

Usage:
    .venv/Scripts/python.exe my_tools/report_audit/audit.py --date 2026-11-10 --horizon position
    ... --verbose            also print the per-ticker table
    ... --json out.json      dump the structured result

It reads, never writes: no report and no decisions file is modified.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from tradingagents.dataflows.data_integrity import (  # noqa: E402
    CATEGORY_LABELS,
    STATUS_LABELS,
)

STATE = ROOT / "my_tools" / "state"

#: Sections every report must carry, in the order the reader meets them.
REQUIRED_SECTIONS = [
    "## 数据完整性",
    "## 0. Evidence",
    "## 0.5 Macro",
    "## I. Analyst Team Reports",
]

#: Phrases that mean the model refused to answer from missing data. One or two
#: are healthy; a wall of them means the batch ran on a broken pipeline.
REFUSALS = ("无法给出", "数据缺失", "无法判断", "不可用")


def decisions_path(date: str, code: str, slot: str = "post") -> Path:
    """Session-aware: the slot file wins, the pre-slot one is the fallback."""
    suffixed = STATE / f"decisions-{date}-{code}-{slot}.json"
    if suffixed.exists():
        return suffixed
    if slot != "post":
        return suffixed
    legacy = STATE / f"decisions-{date}-{code}.json"
    return legacy if legacy.exists() else suffixed


def load_rows(date: str, code: str, slot: str = "post") -> tuple[dict, dict]:
    path = decisions_path(date, code, slot)
    if not path.exists():
        raise SystemExit(f"没有 {path}")
    return json.loads(path.read_text(encoding="utf-8")), path


def read_report(report_dir: str | None) -> str:
    if not report_dir:
        return ""
    path = Path(report_dir) / "complete_report.md"
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return ""


def final_rating(report_dir: str | None) -> str | None:
    """The rating the portfolio manager settled on, not the first one printed.

    Every analyst writes its own ``**Rating**:`` line, so reading the first match
    in the merged report returns an analyst's view and falsely "contradicts"
    the row. The decision file is the PM's answer.
    """
    if not report_dir:
        return None
    try:
        text = (Path(report_dir) / "5_portfolio" / "decision.md").read_text(encoding="utf-8")
    except OSError:
        return None
    match = re.search(r"\*\*Rating\*\*\s*[:：]\s*([A-Za-z]+)", text)
    return match.group(1).strip() if match else None


def section_present(text: str, name: str) -> bool:
    return any(line.startswith(name) for line in text.splitlines())


def refusal_count(text: str) -> int:
    return sum(text.count(word) for word in REFUSALS)


def rating_direction(rating: str | None) -> int:
    key = (rating or "").strip().lower()
    if key in ("buy", "overweight"):
        return 1
    if key in ("sell", "underweight"):
        return -1
    return 0


def audit(date: str, code: str, slot: str = "post") -> dict:
    data, path = load_rows(date, code, slot)
    rows = list((data.get("results") or {}).values())
    done = [r for r in rows if r.get("status") == "done"]

    categories: Counter[str] = Counter()
    category_fail: Counter[str] = Counter()
    integrity_flagged: list[tuple[str, list[str]]] = []
    validation_failed: list[tuple[str, list[str]]] = []
    flag_kinds: Counter[str] = Counter()
    missing_sections: list[tuple[str, str]] = []
    refusals: list[tuple[str, int]] = []
    rating_text_mismatch: list[tuple[str, str, str]] = []
    target_contradiction: list[tuple[str, str, float]] = []
    no_report: list[str] = []

    for row in done:
        ticker = row.get("ticker") or "?"
        integrity = row.get("data_integrity") or {}
        for name, bucket in (integrity.get("categories") or {}).items():
            categories[name] += 1
            if bucket.get("status") not in ("ok", "na"):
                category_fail[name] += 1
        if row.get("data_complete") is False:
            missing = [CATEGORY_LABELS.get(c, c) for c in integrity.get("missing") or []]
            if not missing:
                missing = [
                    f"{CATEGORY_LABELS.get(c, c)} {STATUS_LABELS.get(b.get('status'), '')}"
                    for c, b in (integrity.get("categories") or {}).items()
                    if b.get("status") not in ("ok", "na")
                ]
            integrity_flagged.append((ticker, missing))

        validation = row.get("validation") or {}
        if validation and validation.get("passed") is False:
            flags = validation.get("flags") or []
            validation_failed.append((ticker, flags))
            for flag in flags:
                flag_kinds[flag.split(":")[0]] += 1

        text = read_report(row.get("report_dir"))
        if not text:
            no_report.append(ticker)
        else:
            for section in REQUIRED_SECTIONS:
                if not section_present(text, section):
                    missing_sections.append((ticker, section))
            count = refusal_count(text)
            if count:
                refusals.append((ticker, count))
            stated = final_rating(row.get("report_dir"))
            if stated and stated.lower() != (row.get("rating") or "").lower():
                rating_text_mismatch.append((ticker, row.get("rating") or "", stated))

        last = (row.get("snapshot") or {}).get("last")
        target = row.get("target_price")
        direction = rating_direction(row.get("rating"))
        if isinstance(target, (int, float)) and isinstance(last, (int, float)) and last > 0 and direction:
            implied = target / last - 1
            # A bearish call whose target sits above the last close is not
            # necessarily wrong (the thesis may be relative), but it deserves a
            # second look before it reaches the reader.
            if (direction < 0 and implied > 0.02) or (direction > 0 and implied < -0.02):
                target_contradiction.append(
                    (ticker, row.get("rating") or "", round(implied * 100, 1)))

    ratings = Counter(r.get("rating") or "?" for r in done)
    confidences = [r["confidence"] for r in done if isinstance(r.get("confidence"), (int, float))]

    return {
        "date": date,
        "horizon": code,
        "source": str(path),
        "counts": {"rows": len(rows), "done": len(done),
                   "not_done": [r.get("ticker") for r in rows if r.get("status") != "done"]},
        "ratings": dict(ratings),
        "avg_confidence": round(sum(confidences) / len(confidences), 3) if confidences else None,
        "categories": {
            name: {"seen": categories[name], "not_ok": category_fail[name]}
            for name in sorted(categories)
        },
        "integrity_flagged": integrity_flagged,
        "validation_failed": validation_failed,
        "flag_kinds": dict(flag_kinds),
        "missing_sections": missing_sections,
        "no_report": no_report,
        "refusals": sorted(refusals, key=lambda item: -item[1]),
        "rating_text_mismatch": rating_text_mismatch,
        "target_contradiction": target_contradiction,
        "generated_at": datetime.now().isoformat(timespec="seconds"),
    }


def render(result: dict, verbose: bool = False) -> None:
    line = "-" * 68
    counts = result["counts"]
    print(f"=== {result['date']} · {result['horizon']} ===")
    print(f"完成 {counts['done']} / {counts['rows']}"
          + (f"　未完成：{'、'.join(counts['not_done'])}" if counts["not_done"] else ""))
    print("评级：" + "　".join(f"{k} {v}" for k, v in sorted(result["ratings"].items())))
    if result["avg_confidence"] is not None:
        print(f"平均置信度 {result['avg_confidence']}")

    print(f"\n{line}\n数据完整性（每类出现次数 / 其中非 ok 次数）")
    for name, bucket in result["categories"].items():
        label = CATEGORY_LABELS.get(name, name)
        bad = bucket["not_ok"]
        mark = "  " if not bad else "！"
        print(f" {mark}{label:<18} {bucket['seen']:>3} 只  " +
              (f"异常 {bad}" if bad else "全部正常"))
    if result["integrity_flagged"]:
        print("\n 标记为「数据不完整」的标的：")
        for ticker, missing in result["integrity_flagged"]:
            print(f"   {ticker}: {'、'.join(missing) if missing else '未列出缺失项'}")

    print(f"\n{line}\n规则校验")
    if not result["validation_failed"]:
        print(" 全部通过")
    else:
        for ticker, flags in result["validation_failed"]:
            print(f" {ticker}: {'; '.join(flags)}")
        print("\n 按类型：" + "　".join(f"{k} {v}" for k, v in
                                     sorted(result["flag_kinds"].items(), key=lambda kv: -kv[1])))

    print(f"\n{line}\n报告体检")
    if result["no_report"]:
        print(f"！缺报告：{'、'.join(result['no_report'])}")
    if result["missing_sections"]:
        for ticker, section in result["missing_sections"]:
            print(f"！{ticker} 缺章节 {section}")
    else:
        print(" 四个必备章节齐全")
    if result["refusals"]:
        print(" 「无法给出/数据缺失」出现次数最多的标的：")
        for ticker, count in result["refusals"][:6]:
            print(f"   {ticker}: {count} 处")
    if result["rating_text_mismatch"]:
        print("！评级与报告正文不一致：")
        for ticker, row_rating, text_rating in result["rating_text_mismatch"]:
            print(f"   {ticker}: 行内 {row_rating} / 正文 {text_rating}")
    if result["target_contradiction"]:
        print("！目标价与评级方向相反（需人工判断是否为相对观点）：")
        for ticker, rating, implied in result["target_contradiction"]:
            print(f"   {ticker} {rating} 目标价隐含 {implied:+.1f}%")

    if verbose:
        print(f"\n{line}\n逐只")
        print(f" {'标的':<6}{'评级':<14}{'置信度':>7}{'目标价':>10}  完整性 校验")
        for ticker in sorted(result["ratings"]):
            print(f" {ticker:<6}")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--date", required=True)
    parser.add_argument("--horizon", default="position")
    parser.add_argument("--slot", default="post", choices=("pre", "post"))
    parser.add_argument("--json", dest="json_out", default=None)
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args()

    result = audit(args.date, args.horizon, args.slot)
    render(result, verbose=args.verbose)
    if args.json_out:
        Path(args.json_out).write_text(
            json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n[json] {args.json_out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
