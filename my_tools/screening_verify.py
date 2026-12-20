"""Run TradingAgents verification for the five screening candidates.

This is intentionally separate from the daily portfolio pipeline: it never
writes decisions-*.json, never mutates the watchlist, and never runs the
candidates concurrently. The screening UI calls it with one of the speed
modes below and merges the result into the scan report.

Modes:
  fastest  - Macro + selected analysts + Trader + Portfolio Manager only
             (screening verification graph; no debate/risk/memory nodes)
  fast     - normal quick graph, structured fallback disabled
  standard - normal quick graph, structured fallback enabled
  thorough - normal deep graph (4 analysts), structured fallback enabled
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Import the daily helpers after the repo is on sys.path. The module also
# applies TA's proxy scrub and .env loading, which screening children need.
from my_tools.portfolio_run import (  # noqa: E402
    parse_confidence,
    parse_target_basis,
    parse_target_price,
)

from cli.stats_handler import StatsCallbackHandler  # noqa: E402
from tradingagents.default_config import DEFAULT_CONFIG  # noqa: E402
from tradingagents.graph.trading_graph import TradingAgentsGraph  # noqa: E402

# The backend may launch this script with a GBK console even though agent
# decisions can contain Unicode minus/dashes. Never let a successful analysis
# die while printing its own result.
for stream in (sys.stdout, sys.stderr):
    if hasattr(stream, "reconfigure"):
        stream.reconfigure(encoding="utf-8", errors="replace")


MODES: dict[str, dict] = {
    "fastest": {
        "analysts": ["market", "news"],
        "screening_verification": True,
        "structured_fallback": False,
    },
    "fast": {
        "analysts": ["market", "news"],
        "screening_verification": False,
        "structured_fallback": False,
    },
    "standard": {
        "analysts": ["market", "news"],
        "screening_verification": False,
        "structured_fallback": True,
    },
    "thorough": {
        "analysts": ["market", "news", "social", "fundamentals"],
        "screening_verification": False,
        "structured_fallback": True,
    },
}


def side_instruction(side: str) -> str:
    env_key = "TRADINGAGENTS_SCREENING_SELL_PROMPT" if side == "sell" else "TRADINGAGENTS_SCREENING_BUY_PROMPT"
    override = os.environ.get(env_key, "").strip()
    if override:
        base = override
    elif side == "sell":
        base = (
            "Screening verification direction: SELL / SHORT (reverse opportunity). "
            "The deterministic screener selected this name from a deliberately inverted short-side ranking "
            "(weak momentum and relative strength, weak quality/growth, overvaluation versus sector, weak sector rotation). "
            "Evaluate whether the evidence supports a bearish / short call. Focus on downside drivers, deterioration, "
            "overvaluation, weak technical structure and what would invalidate the short thesis (short-squeeze risk). "
            "Do not default to a long recommendation merely because the stock is a well-known company. "
            "Use the normal rating scale with its bearish meaning: Sell = strong conviction to short or exit; "
            "Underweight = bearish / trim; Hold = balanced or insufficient edge; Buy/Overweight only if the bear case "
            "is clearly invalidated."
        )
    else:
        base = (
            "Screening verification direction: BUY / LONG. "
            "The deterministic screener selected this name from a long-side ranking (momentum, quality, valuation, sector). "
            "Evaluate whether the evidence supports a long entry; assess upside drivers, valuation and invalidation risk."
        )
    user_prompt = os.environ.get("TRADINGAGENTS_USER_PROMPT", "").strip()
    return base + ("\n\n" + user_prompt if user_prompt else "")


def verify_one(ticker: str, trade_date: str, horizon: str, mode: str, side: str = "buy") -> dict:
    mode_cfg = MODES[mode]
    stats = StatsCallbackHandler()
    started = time.time()
    payload: dict = {
        "ticker": ticker,
        "mode": mode,
        "side": side,
        "status": "failed",
        "rating": None,
        "target_price": None,
        "target_basis": None,
        "confidence": None,
        "decision": "",
        "error": "",
        "llm_calls": 0,
        "tokens_in": 0,
        "tokens_out": 0,
        "reasoning_tokens": 0,
        "report_dir": "",
    }
    try:
        config = DEFAULT_CONFIG.copy()
        config["horizon"] = horizon
        config["slot"] = "screen"
        config["screening_verification"] = mode_cfg["screening_verification"]
        config["structured_fallback"] = mode_cfg["structured_fallback"]
        config["checkpoint_enabled"] = False
        config["session_context"] = side_instruction(side)
        config["screening_side"] = side
        config["prior_call"] = ""
        graph = TradingAgentsGraph(
            mode_cfg["analysts"], config=config, debug=False, callbacks=[stats],
        )
        state, signal = graph.propagate(ticker, trade_date, asset_type="stock")
        text = (state or {}).get("final_trade_decision") or ""
        payload.update({
            "status": "done",
            "rating": (state or {}).get("final_rating") or signal,
            "target_price": parse_target_price(text),
            "target_basis": parse_target_basis(text),
            "confidence": parse_confidence(text),
            "decision": text,
        })
        try:
            base = graph.default_report_path(ticker)
            report_dir = base.parent / f"{base.name}_screen_{mode}"
            graph.save_reports(state, ticker, report_dir, html=True)
            payload["report_dir"] = str(report_dir)
        except Exception as exc:  # noqa: BLE001 - report failure must not hide the decision
            payload["report_error"] = f"{type(exc).__name__}: {exc}"
    except BaseException as exc:  # noqa: BLE001 - one ticker must not kill the batch
        payload["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        payload.update({
            "llm_calls": stats.llm_calls,
            "tokens_in": stats.tokens_in,
            "tokens_out": stats.tokens_out,
            "reasoning_tokens": getattr(stats, "reasoning_tokens", 0),
            "elapsed_sec": round(time.time() - started, 1),
        })
    return payload


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--candidates", required=True, help="comma-separated tickers")
    parser.add_argument("--date", required=True, help="analysis date YYYY-MM-DD")
    parser.add_argument("--horizon", default="swing")
    parser.add_argument("--mode", choices=tuple(MODES), default="fastest")
    parser.add_argument("--side", choices=("buy", "sell"), default="buy")
    parser.add_argument("--out", required=True, help="verification JSON path")
    args = parser.parse_args()

    tickers = [t.strip().upper() for t in args.candidates.split(",") if t.strip()]
    started = time.time()
    results = []
    for ticker in tickers:
        result = verify_one(ticker, args.date, args.horizon, args.mode, args.side)
        results.append(result)
        print(json.dumps(result, ensure_ascii=True), flush=True)
    output = {
        "mode": args.mode,
        "side": args.side,
        "date": args.date,
        "horizon": args.horizon,
        "candidates": tickers,
        "results": results,
        "total_llm_calls": sum(int(r.get("llm_calls") or 0) for r in results),
        "elapsed_sec": round(time.time() - started, 1),
    }
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(output, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
