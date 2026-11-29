"""Data-layer check after dropping yfinance: sidecar / SEC EDGAR / OpenBB.

Run:  .venv/Scripts/python.exe my_tools/check_sidecar_vendors.py [TICKER ...]

Clears the WorkBuddy session proxy (127.0.0.1:55xxx) before importing the
package, because load_dotenv never overwrites existing variables.
"""

from __future__ import annotations

import os
import sys
import time

for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy"):
    value = os.environ.get(key, "")
    if "127.0.0.1:55" in value:
        os.environ.pop(key, None)

os.environ.setdefault("NO_PROXY", "127.0.0.1,localhost,api.minimaxi.com")
os.environ.setdefault("no_proxy", os.environ["NO_PROXY"])

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tradingagents.dataflows.router import route_to_vendor  # noqa: E402

AS_OF = "2026-11-02"
START = "2026-08-01"


def show(label: str, fn, *args, **kwargs) -> None:
    started = time.time()
    try:
        out = fn(*args, **kwargs)
    except Exception as exc:  # noqa: BLE001 - report, don't crash the sweep
        print(f"[FAIL] {label}: {type(exc).__name__}: {exc}  ({time.time() - started:.1f}s)")
        return
    elapsed = time.time() - started
    text = out if isinstance(out, str) else str(out)
    first = next((ln for ln in text.splitlines() if ln.strip()), "")
    print(f"[ OK ] {label}: {len(text):,} chars, {elapsed:.1f}s | {first[:110]}")


def main() -> int:
    tickers = sys.argv[1:] or ["NVDA"]
    for ticker in tickers:
        print(f"\n===== {ticker} =====")
        show("stock_data", route_to_vendor, "get_stock_data", ticker, START, AS_OF)
        show("indicator(close_200_sma)", route_to_vendor, "get_indicators",
             ticker, "close_200_sma", AS_OF, 5)
        show("fundamentals", route_to_vendor, "get_fundamentals", ticker, AS_OF)
        show("balance_sheet", route_to_vendor, "get_balance_sheet", ticker, "quarterly", AS_OF)
        show("cashflow", route_to_vendor, "get_cashflow", ticker, "quarterly", AS_OF)
        show("income_statement", route_to_vendor, "get_income_statement", ticker, "quarterly", AS_OF)
        show("news", route_to_vendor, "get_news", ticker, START, AS_OF)
    print("\n===== global =====")
    show("global_news", route_to_vendor, "get_global_news", AS_OF, 3, 8)
    show("macro(cpi)", route_to_vendor, "get_macro_indicators", "cpi", AS_OF, 10)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
