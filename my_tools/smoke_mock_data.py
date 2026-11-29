"""TradingAgents 冒烟测试：假行情数据 + 真实 LLM，绕开 Yahoo Finance 限流。

把数据层（route_to_vendor 与行情快照）整体替换为固定测试数据，
LLM 用 .env 里配置的真实提供方，跑通完整多智能体流水线并断言最终决策可解析。

用法（在项目根目录）：
    .venv/Scripts/python.exe my_tools/smoke_mock_data.py [TICKER] [DATE]
    缺省 NVDA 2026-10-20

注意：会真实调用 MiniMax 等 LLM（花少量 token），但不发起任何外部行情请求。
"""

import os
import sys

# --- 环境清理（与 run_ta.py 同款）：会话注入的 55xxx 内部代理必须删除，让 .env 生效 ---
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _ROOT)
os.chdir(_ROOT)
for _k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy",
           "ALL_PROXY", "all_proxy"):
    if "127.0.0.1:55" in (os.environ.get(_k) or ""):
        del os.environ[_k]

TICKER = sys.argv[1] if len(sys.argv) > 1 else "NVDA"
DATE = sys.argv[2] if len(sys.argv) > 2 else "2026-10-20"

# --- 数据层打桩（在导入 tradingagents 之后、构造 graph 之前） ---
import tradingagents.dataflows.router as _router
import tradingagents.agents.tools as _tools

_SNAPSHOT = f"""Verified market snapshot for {TICKER} as of {DATE} (MOCK DATA)
Latest OHLCV row ({DATE}): Open 181.20 | High 184.60 | Low 180.10 | Close 183.95 | Volume 41,200,000
Recent closes: {DATE}:183.95, 前一日:182.40, 前两日:180.75
SMA20: 179.8 | SMA50: 176.2 | RSI14: 61.5 | MACD: +1.85 (signal +1.42)
Note: this is fixture data for pipeline testing, not real quotes."""


def _fake_snapshot(symbol, curr_date, look_back_days=30):
    return _SNAPSHOT


def _fake_route(capability, *args):
    """按能力名返回固定测试数据，模拟 vendor 成功响应。"""
    if capability == "get_stock_data":
        symbol, start, end = args[0], args[1], args[2]
        rows = "\n".join(
            f"{end[:8]}{d:02d},Open 180.1,High 184.9,Low 179.5,Close {181.0 + i * 0.9:.2f},Volume 38400000"
            for i, d in enumerate(range(10, 21))
        )
        return f"Stock data for {symbol} ({start} ~ {end}), source: MOCK:\n{rows}"
    if capability == "get_indicators":
        symbol, ind, curr = args[0], args[1], args[2]
        return (f"MOCK indicator report: {ind.upper()} for {symbol} as of {curr}\n"
                "value: 61.5, trend: moderate bullish, note: fixture data")
    if capability in ("get_fundamentals", "get_balance_sheet", "get_cashflow", "get_income_statement"):
        return (f"MOCK fundamentals for {args[0]} as of {args[-1]}:\n"
                "Revenue TTM: $71.2B (+68% YoY) | Gross margin: 74.8% | Net margin: 55.1%\n"
                "EPS TTM: 3.12 | P/E: 58.9 | FCF: $16.8B | Cash: $34.5B | Debt: $9.7B\n"
                "Note: fixture data for pipeline testing.")
    if capability in ("get_news", "get_global_news"):
        return (f"MOCK news for {args[0]} around {args[-1]}:\n"
                "1. [Reuters] Company announces new data-center GPU orders exceeding guidance.\n"
                "2. [Bloomberg] Supply chain checks point to stable Q4 shipments.\n"
                "3. [FT] Sector valuations under scrutiny amid rate debate.")
    if capability == "get_insider_transactions":
        return f"MOCK insider activity for {args[0]}: no significant transactions in the last 30 days."
    if capability == "get_macro_indicators":
        return ("MOCK macro indicators as of " + str(args[-1]) + ":\n"
                "CPI YoY: 2.6% | 10Y yield: 4.12% | Fed stance: neutral | VIX: 15.8")
    if capability == "get_social_sentiment":
        return f"MOCK social sentiment for {args[0]}: neutral-positive, avg score 6.1/10, volume normal."
    # 兜底：其余能力一律返回明确的占位说明，不抛错
    return f"MOCK placeholder for capability '{capability}' (args: {args}). Fixture data, no signal."


_router.route_to_vendor = _fake_route
_tools.route_to_vendor = _fake_route
_tools.build_verified_market_snapshot = _fake_snapshot

# --- 真实 LLM，完整流水线 ---
from tradingagents.default_config import DEFAULT_CONFIG  # noqa: E402
from tradingagents.graph.trading_graph import TradingAgentsGraph  # noqa: E402

config = DEFAULT_CONFIG.copy()
ta = TradingAgentsGraph(debug=True, config=config)

print(f"\n=== 冒烟开始：{TICKER} @ {DATE}（数据=MOCK，LLM={config['llm_provider']}）===\n", flush=True)
_, decision = ta.propagate(TICKER, DATE)

print("\n=== 最终决策 ===")
print(decision)

print("\n=== 冒烟结论 ===")
from tradingagents.agents.rating import RATINGS_5_TIER, parse_rating, RATING_REVIEW  # noqa: E402
text = (decision or "").strip()
# propagate 返回的 decision 通常是评级本身（如 "Overweight"），也可能是完整决策文本
if text.lower() in {r.lower() for r in RATINGS_5_TIER}:
    rating = text.capitalize()
else:
    rating = parse_rating(text)
print("解析评级:", rating)
ok = bool(text) and rating != RATING_REVIEW
print("结论:", "PASS —— 流水线全程可用，决策可解析" if ok else "FAIL —— 决策缺失或不可解析")
sys.exit(0 if ok else 1)
