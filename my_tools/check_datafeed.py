"""数据源连通性自检（TradingAgents 依赖 Yahoo Finance / SEC EDGAR / FRED）。

用法（在项目根目录下）：
    .venv/Scripts/python.exe my_tools/check_datafeed.py

会打印 yfinance 是否能取到 NVDA 的日线，以及最近的抓取错误。
国内网络下 Yahoo 常需代理，可用环境变量临时指定：
    HTTPS_PROXY=http://127.0.0.1:10808 HTTP_PROXY=http://127.0.0.1:10808 \
        .venv/Scripts/python.exe my_tools/check_datafeed.py
"""

import os
import sys
import traceback


def show_proxy() -> None:
    keys = ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy")
    print("[env] " + ", ".join(f"{k}={os.environ.get(k) or '-'}" for k in keys))


def check_yfinance() -> bool:
    try:
        import yfinance as yf
    except Exception:
        traceback.print_exc()
        return False

    print(f"[yfinance] version={getattr(yf, '__version__', '?')}")
    for ticker, period in (("NVDA", "1mo"),):
        try:
            df = yf.Ticker(ticker).history(period=period, auto_adjust=False)
            if df is None or df.empty:
                print(f"[yfinance] {ticker}: 空结果（大概率被墙或接口改版）")
                return False
            print(f"[yfinance] {ticker}: {len(df)} 行, {df.index[0].date()} ~ {df.index[-1].date()}")
            print(df.tail(2)[["Open", "High", "Low", "Close", "Volume"]].to_string())
        except Exception as exc:
            print(f"[yfinance] {ticker} 失败: {type(exc).__name__}: {exc}")
            return False
    return True


if __name__ == "__main__":
    show_proxy()
    ok = check_yfinance()
    print("RESULT:", "OK" if ok else "FAIL")
    sys.exit(0 if ok else 1)
