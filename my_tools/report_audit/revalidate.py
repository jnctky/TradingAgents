"""Re-run the deterministic horizon validator over an existing decisions file.

Why this exists: the validator's rules changed after a batch already ran (the
target band became direction-aware), and re-running 22 LLM analyses to refresh
a pure-arithmetic verdict would cost an hour and a half for nothing. The
decision text is untouched — only `validation.flags` is recomputed.

Usage:
    .venv/Scripts/python.exe my_tools/report_audit/revalidate.py --date 2026-11-10 --horizon position
    ... --dry-run     show what would change, write nothing

The file is rewritten atomically, and the previous copy is kept beside it as
`decisions-<date>-<horizon>.json.bak` so a bad run can be undone.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
STATE = ROOT / "my_tools" / "state"

_spec = importlib.util.spec_from_file_location("portfolio_run_revalidate",
                                              ROOT / "my_tools" / "portfolio_run.py")
pf = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pf)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--date", required=True)
    parser.add_argument("--horizon", default="position")
    parser.add_argument("--slot", default="post", choices=("pre", "post"))
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    path = STATE / f"decisions-{args.date}-{args.horizon}-{args.slot}.json"
    if not path.exists() and args.slot == "post":
        path = STATE / f"decisions-{args.date}-{args.horizon}.json"
    if not path.exists():
        raise SystemExit(f"没有 {path}")
    data = json.loads(path.read_text(encoding="utf-8"))

    before = after = 0
    changes: list[str] = []
    for ticker, row in (data.get("results") or {}).items():
        if row.get("status") != "done":
            continue
        old = row.get("validation") or {}
        if old and old.get("passed") is False:
            before += 1
        new = pf.validate_row(row, args.horizon)
        row["validation"] = new
        if new["passed"] is False:
            after += 1
        old_flags = set(old.get("flags") or [])
        new_flags = set(new.get("flags") or [])
        if old_flags != new_flags:
            gained = new_flags - old_flags
            lost = old_flags - new_flags
            detail = []
            if gained:
                detail.append(f"新增 {'; '.join(sorted(gained))}")
            if lost:
                detail.append(f"撤销 {'; '.join(sorted(lost))}")
            changes.append(f"  {ticker}: " + " · ".join(detail))

    print(f"未通过：{before} → {after} 只")
    for line in changes:
        print(line)

    if args.dry_run:
        print("[dry-run] 未写入")
        return 0

    backup = path.with_suffix(".json.bak")
    shutil.copy2(path, backup)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)
    print(f"[write] {path}\n[backup] {backup}")
    print("提示：日报 md 用 `portfolio_run.py --report-only` 重新生成。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
