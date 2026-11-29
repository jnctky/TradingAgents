"""全数据源诊断：逐一实测 TradingAgents 接的每家供应商。

运行（项目根目录）：.venv/Scripts/python.exe my_tools/check_datasources.py
先清掉会话注入的 55xxx 内部代理，再导入 tradingagents（其内部 load_dotenv 生效）。
"""

import os
import sys

_INTERNAL_MARK = "127.0.0.1:55"
for _k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy",
           "ALL_PROXY", "all_proxy"):
    _v = os.environ.get(_k)
    if _v and _INTERNAL_MARK in _v:
        del os.environ[_k]

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import tradingagents  # noqa: F401,E402  (触发 load_dotenv，加载 .env 代理)
from tradingagents.dataflows.router import route_to_vendor  # noqa: E402

RESULTS = []


def record(name: str, ok: bool, detail: str):
    RESULTS.append((name, ok, detail))
    mark = "✅" if ok else "❌"
    print(f"{mark} {name}: {detail[:220]}")


def test_yahoo_ohlcv():
    try:
        out = route_to_vendor("get_stock_data", "NVDA", "2026-10-13", "2026-10-20")
        s = str(out)
        record("yfinance 行情(OHLCV)", "DATA_UNAVAILABLE" not in s and "NO_DATA" not in s, s[:200])
    except Exception as e:
        record("yfinance 行情(OHLCV)", False, f"{type(e).__name__}: {e}")


def test_yahoo_indicators():
    try:
        out = route_to_vendor("get_indicators", "NVDA", "2026-10-20", "close_50_sma", "2026-09-01", "2026-10-20")
        s = str(out)
        record("yfinance 技术指标", "DATA_UNAVAILABLE" not in s, s[:200])
    except Exception as e:
        record("yfinance 技术指标", False, f"{type(e).__name__}: {e}")


def test_yahoo_news():
    try:
        out = route_to_vendor("get_news", "NVDA", "2026-10-13", "2026-10-20")
        s = str(out)
        record("yfinance 新闻", "DATA_UNAVAILABLE" not in s, s[:200])
    except Exception as e:
        record("yfinance 新闻", False, f"{type(e).__name__}: {e}")


def test_yahoo_fundamentals():
    try:
        out = route_to_vendor("get_fundamentals", "NVDA", "2026-10-20")
        s = str(out)
        record("yfinance 基本面", "DATA_UNAVAILABLE" not in s, s[:200])
    except Exception as e:
        record("yfinance 基本面", False, f"{type(e).__name__}: {e}")


def test_stocktwits():
    from tradingagents.dataflows.vendors.stocktwits import fetch_stocktwits_messages, _API, _UA
    from urllib.request import Request, urlopen
    url = _API.format(ticker="NVDA")
    try:
        req = Request(url, headers={"User-Agent": _UA})
        with urlopen(req, timeout=20) as resp:
            body = resp.read(400)
            record("stocktwits", True, f"HTTP {resp.status}，前 120 字节: {body[:120]!r}")
    except Exception as e:
        record("stocktwits", False, f"{type(e).__name__}: {e} (url={url})")


def test_reddit():
    from tradingagents.dataflows.vendors.reddit import _RSS, _UA
    from urllib.request import Request, urlopen
    url = _RSS.format(sub="wallstreetbets", qs="q=NVDA&restrict_sr=1&sort=new&limit=10&t=week")
    try:
        req = Request(url, headers={"User-Agent": _UA})
        with urlopen(req, timeout=20) as resp:
            body = resp.read(200)
            record("reddit RSS", True, f"HTTP {resp.status}，前 100 字节: {body[:100]!r}")
    except Exception as e:
        record("reddit RSS", False, f"{type(e).__name__}: {e} (url={url})")


def test_sec_edgar():
    has_ua = bool(os.getenv("SEC_EDGAR_USER_AGENT"))
    try:
        out = route_to_vendor("get_income_statement", "NVDA", "2026-10-20")
        s = str(out)
        record("SEC EDGAR 利润表", "DATA_UNAVAILABLE" not in s and "NO_DATA" not in s, f"UA已配置={has_ua}；{s[:180]}")
    except Exception as e:
        record("SEC EDGAR 利润表", False, f"UA已配置={has_ua}；{type(e).__name__}: {e}")


def test_alpha_vantage():
    key = os.getenv("ALPHA_VANTAGE_API_KEY", "")
    record("Alpha Vantage", bool(key), "已配置 key" if key else "未配置 ALPHA_VANTAGE_API_KEY（免费key需注册；新闻/行情/指标的备选源）")


def test_fred():
    key = os.getenv("FRED_API_KEY", "")
    record("FRED 宏观", bool(key), "已配置 key" if key else "未配置 FRED_API_KEY（可选增强项，不阻塞分析）")


def test_polymarket():
    try:
        out = route_to_vendor("get_prediction_markets", "NVDA")
        s = str(out)
        record("Polymarket 预测市场", "DATA_UNAVAILABLE" not in s and "unavailable" not in s.lower()[:60], s[:180])
    except Exception as e:
        record("Polymarket 预测市场", False, f"{type(e).__name__}: {e}")


if __name__ == "__main__":
    print(f"生效代理: HTTPS_PROXY={os.getenv('HTTPS_PROXY')!r} NO_PROXY={os.getenv('NO_PROXY')!r}\n")
    for fn in (test_yahoo_ohlcv, test_yahoo_indicators, test_yahoo_news, test_yahoo_fundamentals,
               test_stocktwits, test_reddit, test_sec_edgar,
               test_alpha_vantage, test_fred, test_polymarket):
        fn()
    print("\n===== 汇总 =====")
    ok = [n for n, good, _ in RESULTS if good]
    bad = [n for n, good, _ in RESULTS if not good]
    print(f"可用 {len(ok)}: {', '.join(ok) or '无'}")
    print(f"不可用 {len(bad)}: {', '.join(bad) or '无'}")
