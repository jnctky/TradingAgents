"""数据源预检（2026-11-11 用户需求）。

在开始整批分析之前，先用最小真实调用探测每个数据源；任一"核心"源失败
就整批不启动——数据不完整时报告的可信性太差，不值得花 LLM 的时间钱。
核心清单可配置（``state/source-roles.json``），每日分析页可手动触发。

源按**最小单元**拆分，互补/冗余的路径各自独立列出、独立配置（用户
2026-11-11 明令：Reddit 与 StockTwits 这种互补源必须分开列，由用户逐个
决定是否核心）：

  quotes_equity    美股行情（sidecar/OpenBB 兜底）      默认核心
  quotes_openbb    OpenBB 行情网关（market analyst 直用） 默认核心
  quotes_crypto    加密行情（Binance 直连）             默认核心
  technicals       技术指标（本地 stockstats 派生）      默认核心
  fundamentals     基本面（sidecar/OpenBB 兜底）        默认核心
  news_equity      美股新闻（东财 sidecar）             默认核心
  news_crypto      加密新闻（东财 sidecar）             默认核心
  reddit           Reddit 情绪                          默认非核心
  stocktwits       StockTwits 情绪                      默认非核心
  macro            宏观（FRED）                         默认非核心
  prediction       预测市场（Polymarket）               默认非核心

判定口径：取数失败、返回空/0字节、DATA_UNAVAILABLE 哨兵，都算失败；
预测市场"按设计不提供历史快照"算正常，不算故障。

CLI:
    .venv/Scripts/python.exe my_tools/preflight.py [--date YYYY-MM-DD]
退出码：0 = 核心源全部正常；1 = 有核心源失败；2 = 内部错误。
"""

from __future__ import annotations

import json
import re
import time
from datetime import datetime, timedelta
from pathlib import Path

STATE = Path(__file__).resolve().parent / "state"
LATEST = STATE / "preflight-latest.json"
ROLES_FILE = STATE / "source-roles.json"

EQUITY_PROBE = "NVDA"
CRYPTO_PROBE = "BTC"
EQUITY_UNITS = frozenset({
    "quotes_equity", "quotes_openbb", "technicals", "fundamentals", "news_equity",
})
CRYPTO_UNITS = frozenset({"quotes_crypto", "news_crypto"})
SHARED_UNITS = frozenset({"reddit", "stocktwits", "macro", "prediction"})


def _window(end: str, days: int) -> tuple[str, str]:
    start = (datetime.strptime(end, "%Y-%m-%d") - timedelta(days=days)).strftime("%Y-%m-%d")
    return start, end


def _units_for_asset_classes(asset_classes) -> set[str]:
    """Return the source units relevant to this run's instrument classes.

    ``None``/empty means the legacy full preflight. Unknown values also fall
    back to full rather than silently dropping a required source. Shared
    macro/sentiment units stay in scope for both asset classes.
    """
    if not asset_classes:
        return set(UNIT_LABELS)
    classes = {str(c).strip().lower() for c in asset_classes if str(c).strip()}
    if not classes or not classes <= {"equity", "stock", "crypto"}:
        return set(UNIT_LABELS)
    units = set(SHARED_UNITS)
    if classes & {"equity", "stock"}:
        units |= EQUITY_UNITS
    if "crypto" in classes:
        units |= CRYPTO_UNITS
    return units


def _sentinel(text: str) -> bool:
    head = (text or "").lstrip()[:40]
    return head.startswith("DATA_UNAVAILABLE") or head.startswith("NO_DATA_AVAILABLE")


#: 只重试"抖动型"失败（2026-11-13 用户反馈：几乎每次报错，手动刷新几次就恢复）。
#: 超时、连接被重置、socket 断开是抖动的形状；连接被拒绝（代理没开）、认证失败、
#: 空载荷/哨兵是定论——重试只是把同一句话再等一遍，凌晨全挂时还会把整批预检拖过
#: 外层 180s 上限。
_RETRYABLE_RE = re.compile(
    r"timeout|timed out|reset|aborted|10060|EAI_AGAIN|RemoteDisconnected"
    r"|ReadTimeout|ConnectTimeout|IncompleteRead|socket hang up",
    re.IGNORECASE,
)

#: 首次 + 一次重试。重试间隔 1.5s：给 sidecar 的单线程队列一个排空的机会。
PROBE_ATTEMPTS = 2
PROBE_RETRY_DELAY_S = 1.5


def _retryable(error: str | None) -> bool:
    return bool(error) and bool(_RETRYABLE_RE.search(error or ""))


def _probe(fn, *args, **kwargs) -> tuple[bool, str | None, int]:
    """一次最小调用 → (ok, error, attempts)。

    异常/空串/哨兵文本都是失败；只有"抖动型"失败会在 1.5s 后重试一次，
    仍失败才成为判定。``attempts`` 落盘，驾驶舱据此显示「复测通过」。
    """
    attempts = 0
    last: tuple[bool, str | None] = (False, "not probed")
    while attempts < PROBE_ATTEMPTS:
        attempts += 1
        try:
            text = fn(*args, **kwargs)
            if not isinstance(text, str) or not text.strip() or _sentinel(text):
                reason = "empty payload" if not (text or "").strip() else "vendor sentinel"
                # 空载荷是数据层面的定论，重试同一接口只会得到同样的空。
                last = (False, reason)
                break
            return True, None, attempts
        except Exception as exc:  # noqa: BLE001 - 预检必须兜住一切
            last = (False, f"{type(exc).__name__}: {exc}")
            if not _retryable(last[1]):
                break
            if attempts < PROBE_ATTEMPTS:
                time.sleep(PROBE_RETRY_DELAY_S * attempts)
    return last[0], last[1], attempts


def _probe_units(trade_date: str, asset_classes=None,
                 only_core: bool = False) -> dict[str, tuple[bool, str | None, int]]:
    """每个源单元一次最小真实调用。直接调各 vendor 层（不经 router fallback），
    这样"某条路径挂了"不会被备用路径掩盖——互补路径本来就分开列、分开算。"""
    start5, _ = _window(trade_date, 5)
    wanted = _units_for_asset_classes(asset_classes)
    if only_core:
        wanted &= set(load_roles())
    units: dict[str, tuple[bool, str | None, int]] = {}

    from tradingagents.dataflows.vendors.sidecar.market import (
        get_stock_data as sidecar_stock,
    )
    from tradingagents.dataflows.vendors.sidecar.market import (
        get_stock_stats_indicators_window as sidecar_indicator,
    )
    from tradingagents.dataflows.vendors.sidecar.fundamentals import (
        get_fundamentals as sidecar_fundamentals,
    )
    from tradingagents.dataflows.vendors.sidecar.news import get_news as sidecar_news

    if "quotes_equity" in wanted:
        units["quotes_equity"] = _probe(sidecar_stock, EQUITY_PROBE, start5, trade_date)
    if "quotes_openbb" in wanted:
        units["quotes_openbb"] = _probe_openbb_quotes(start5, trade_date)
    if "quotes_crypto" in wanted:
        units["quotes_crypto"] = _probe_crypto_quotes(start5, trade_date)
    if "technicals" in wanted:
        units["technicals"] = _probe(sidecar_indicator, EQUITY_PROBE, "rsi", trade_date, 30)
    if "fundamentals" in wanted:
        units["fundamentals"] = _probe(sidecar_fundamentals, EQUITY_PROBE, trade_date)
    if "news_equity" in wanted:
        units["news_equity"] = _probe(sidecar_news, EQUITY_PROBE, start5, trade_date)
    if "news_crypto" in wanted:
        units["news_crypto"] = _probe(sidecar_news, CRYPTO_PROBE, start5, trade_date)
    if "reddit" in wanted:
        units["reddit"] = _probe_reddit(start5, trade_date)
    if "stocktwits" in wanted:
        units["stocktwits"] = _probe_stocktwits(start5, trade_date)
    if "macro" in wanted:
        units["macro"] = _probe_macro(trade_date)
    if "prediction" in wanted:
        units["prediction"] = _probe_prediction(trade_date)
    return units


def _probe_openbb_quotes(start: str, end: str) -> tuple[bool, str | None, int]:
    """OpenBB 平台行情（market analyst 的 OHLCV 直用源，BNB 黑箱的元凶路径）。"""
    try:
        from tradingagents.dataflows.vendors.openbb.market import get_stock_data as openbb_stock
    except Exception as exc:  # noqa: BLE001 - 未安装该模块等
        return False, f"{type(exc).__name__}: {exc}", 0

    return _probe(openbb_stock, EQUITY_PROBE, start, end)


def _probe_crypto_quotes(start: str, end: str) -> tuple[bool, str | None, int]:
    """加密行情：Binance 直连（走本地代理）。"""
    try:
        from tradingagents.dataflows.vendors.crypto_binance import daily_closes as binance_closes
    except Exception as exc:  # noqa: BLE001 - 未安装该模块等
        return False, f"{type(exc).__name__}: {exc}", 0

    attempts = 0
    last: tuple[bool, str | None] = (False, "not probed")
    while attempts < PROBE_ATTEMPTS:
        attempts += 1
        try:
            rows = binance_closes(CRYPTO_PROBE, start, end)
        except Exception as exc:  # noqa: BLE001
            last = (False, f"{type(exc).__name__}: {exc}")
            if not _retryable(last[1]):
                break
            if attempts < PROBE_ATTEMPTS:
                time.sleep(PROBE_RETRY_DELAY_S * attempts)
            continue
        if not rows:
            # 空柱是数据层面的定论，不重试。
            last = (False, "no bars")
            break
        return True, None, attempts
    return last[0], last[1], attempts


def _probe_reddit(start: str, end: str) -> tuple[bool, str | None, int]:
    from tradingagents.dataflows.vendors.reddit import fetch_reddit_posts

    return _probe(fetch_reddit_posts, EQUITY_PROBE, None,
                  **{"limit_per_sub": 1, "timeout": 8.0, "start_date": start, "end_date": end})


def _probe_stocktwits(start: str, end: str) -> tuple[bool, str | None, int]:
    from tradingagents.dataflows.vendors.stocktwits import fetch_stocktwits_messages

    return _probe(fetch_stocktwits_messages, EQUITY_PROBE,
                  **{"limit": 5, "timeout": 8.0, "start_date": start, "end_date": end})


def _probe_macro(trade_date: str) -> tuple[bool, str | None, int]:
    from tradingagents.dataflows.vendors.fred import get_macro_data

    return _probe(get_macro_data, "cpi", trade_date, 30)


def _probe_prediction(trade_date: str) -> tuple[bool, str | None, int]:
    return _probe(_polymarket_call, trade_date)


def _polymarket_call(trade_date: str) -> str:
    from tradingagents.dataflows.vendors.polymarket import get_prediction_markets

    return get_prediction_markets("Fed rate cut", 3, trade_date)


#: 依赖 10808 代理的源（大陆直连被 RST / Cloudflare 挑战 / 限流）。
#: 代理掉线时这些源会静默降级，必须在探活结论里点名，否则用户只看到
#: "数据不全"却不知道根因（2026-11-27 07:19 批次 12 次 Binance 失败即如此）。
PROXY_DEPENDENT_SOURCES = (
    "quotes_crypto", "reddit", "stocktwits", "prediction",
)


def proxy_health(timeout: float = 2.0) -> dict:
    """TCP 探活本机海外数据代理，返回可落盘的结构化结论。

    The target is ``TRADINGAGENTS_SENTIMENT_PROXY`` — the very same address the
    vendors pin with ``_net.opener()`` / ``requests_proxies()``. A plain TCP
    connect (not an HTTP request) is enough: when xray/v2rayN dies the port
    refuses immediately, and we do not want to spend a vendor timeout here.
    Read-only; never raises.
    """
    import os
    import socket
    from urllib.parse import urlparse

    # 单一真源（2026-11-27 Bug-05）：代理地址只在 _net.DEFAULT_SENTIMENT_PROXY
    # 定义一次，这里不再另抄一份。独立 CLI 运行时仓库根可能不在 sys.path，
    # 故保留下面 except 分支里的字面值兜底；正常批次路径一定走导入分支。
    try:
        from tradingagents.dataflows.vendors._net import DEFAULT_SENTIMENT_PROXY as _DEFAULT_PROXY
    except Exception:  # noqa: BLE001 - 探活永不因导入失败而抛
        _DEFAULT_PROXY = "http://127.0.0.1:10808"
    raw = (os.environ.get("TRADINGAGENTS_SENTIMENT_PROXY") or _DEFAULT_PROXY).strip()
    parsed = urlparse(raw if "://" in raw else "http://" + raw)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or 10808
    started = time.time()
    try:
        with socket.create_connection((host, port), timeout=timeout):
            pass
        result = {"host": host, "port": port, "ok": True,
                  "ms": round((time.time() - started) * 1000), "error": None}
    except Exception as exc:  # noqa: BLE001 - health check must never raise
        result = {"host": host, "port": port, "ok": False,
                  "ms": round((time.time() - started) * 1000),
                  "error": f"{type(exc).__name__}: {exc}"}
    result["dependent_sources"] = list(PROXY_DEPENDENT_SOURCES)
    return result


def load_roles() -> list[str]:
    """核心源清单（与已知单元求交），缺省文件时用默认清单。"""
    try:
        roles = json.loads(ROLES_FILE.read_text(encoding="utf-8"))
        core = roles.get("core")
        if isinstance(core, list):
            return [c for c in core if c in UNIT_LABELS]
    except (OSError, ValueError):
        pass
    return [u for u, (_l, d) in UNIT_LABELS.items() if d]


def save_roles(core: list[str]) -> None:
    """写回用户配置；未知单元直接丢弃。"""
    known = set(UNIT_LABELS)
    cleaned = [c for c in core if c in known]
    ROLES_FILE.parent.mkdir(parents=True, exist_ok=True)
    ROLES_FILE.write_text(json.dumps(
        {"core": cleaned, "updatedAt": datetime.now().isoformat(timespec="seconds")},
        ensure_ascii=False, indent=2), encoding="utf-8")


def run_preflight(trade_date: str | None = None, asset_classes=None,
                  state_dir=None, only_core: bool = False) -> dict:
    """探测本次范围所需源并落盘（preflight-<date>.json + preflight-latest.json）。"""
    trade_date = trade_date or datetime.now().strftime("%Y-%m-%d")
    core = set(load_roles())
    started = time.time()
    health = proxy_health()
    if asset_classes is None and not only_core:
        units = _probe_units(trade_date)
    elif only_core:
        units = _probe_units(trade_date, asset_classes, only_core=True)
    else:
        units = _probe_units(trade_date, asset_classes)
    sources = []
    for unit_id, (label, _default_core) in UNIT_LABELS.items():
        if unit_id not in units:
            continue
        ok, error, attempts = units.get(unit_id, (False, "not probed", 0))
        sources.append({
            "id": unit_id,
            "label": label,
            "status": "ok" if ok else "failed",
            "ms": None,
            "error": error,
            # 1 = 一次就成；>1 且 ok = 抖了一下、重试后恢复。驾驶舱据此显示
            # 「复测通过」，而不是把一次超时当故障。
            "attempts": attempts,
            "core": unit_id in core,
        })
    payload = {
        "timestamp": datetime.now().isoformat(timespec="seconds"),
        "trade_date": trade_date,
        "duration_ms": round((time.time() - started) * 1000),
        "sources": sources,
        "groups": [
            {**group,
             "sources": [s for s in sources if s["id"] in group["units"]]}
            for group in SOURCE_GROUPS
        ],
        "core_failed": [s["id"] for s in sources if s["core"] and s["status"] == "failed"],
        "roles": sorted(core),
    }
    if asset_classes is not None:
        payload["asset_classes"] = sorted({str(c).strip().lower() for c in asset_classes if str(c).strip()})
    # 2026-11-27：代理掉线过去完全不可见——Binance/Reddit 等静默兜底，
    # 日志与驾驶舱零告警。这里把探活结论和「哪些源受它影响」落盘并打印。
    # 注意：warnings 刻意不参与 payload["ok"]，避免代理一次抖动就整批不启动；
    # 核心源是否可用仍由各单元自己的真实探测决定（既有行为不变）。
    payload["proxy"] = health
    warnings: list[str] = []
    if not health["ok"]:
        warnings.append(
            f"海外数据代理 {health['host']}:{health['port']} 不可达"
            f"（{health['error']}）：{'、'.join(PROXY_DEPENDENT_SOURCES)} "
            "将静默降级，请检查 xray / v2rayN 是否在运行。"
        )
    degraded = [s["id"] for s in sources
                if s["status"] == "failed" and s["id"] in PROXY_DEPENDENT_SOURCES]
    if degraded:
        tail = ("（代理当前在线，更可能是限流 / 反爬）" if health["ok"]
                else "（与代理掉线吻合）")
        warnings.append(f"依赖 10808 代理的源预检失败：{'、'.join(degraded)}{tail}")
    payload["warnings"] = warnings
    for warning in warnings:
        # portfolio_run.py 调用本函数时 stdout 重定向到 daily.log，
        # 所以这行会直接出现在批次日志里，不再被 fallback 静默吞掉。
        print(f"[preflight] [error] {warning}")
    payload["ok"] = not payload["core_failed"]
    out_dir = Path(state_dir) if state_dir else STATE
    out_dir.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    (out_dir / f"preflight-{trade_date}.json").write_text(text, encoding="utf-8")
    (out_dir / "preflight-latest.json").write_text(text, encoding="utf-8")
    # The cockpit's health panel always reads the global latest verdict. A
    # custom per-run state dir still gets its own copy above.
    if out_dir != STATE:
        LATEST.parent.mkdir(parents=True, exist_ok=True)
        LATEST.write_text(text, encoding="utf-8")
    return payload


#: 源单元 → (显示名, 默认是否核心)。顺序即页面展示顺序。
UNIT_LABELS: dict[str, tuple[str, bool]] = {
    "quotes_equity": ("美股行情（sidecar）", True),
    "quotes_openbb": ("行情·OpenBB 网关", True),
    "quotes_crypto": ("加密行情（Binance）", True),
    "technicals": ("技术指标（本地）", True),
    "fundamentals": ("基本面", True),
    "news_equity": ("美股新闻（东财）", True),
    "news_crypto": ("加密新闻（东财）", True),
    "reddit": ("Reddit 情绪", False),
    "stocktwits": ("StockTwits 情绪", False),
    "macro": ("宏观（FRED）", False),
    "prediction": ("预测市场（Polymarket）", False),
}

#: 数据域分组：同一程序模块抓取的、或互为兜底/互补的源放同一组，让用户
#: 一眼看出源之间的关系（用户 2026-11-11 明令）。组内说明写在 note 里。
SOURCE_GROUPS: list[dict] = [
    {
        "id": "quotes",
        "label": "行情价格",
        "note": "三条独立路径：美股 sidecar 主源、OpenBB 网关备用；加密标的由 router 直接走 Binance 主源、sidecar 兜底",
        "units": ["quotes_equity", "quotes_openbb", "quotes_crypto"],
    },
    {
        "id": "news",
        "label": "新闻情报",
        "note": "同一条东财 sidecar 管道，美股与加密分轨道",
        "units": ["news_equity", "news_crypto"],
    },
    {
        "id": "sentiment",
        "label": "市场情绪",
        "note": "Reddit 与 StockTwits 互补：任意一个可用即有情绪输入",
        "units": ["reddit", "stocktwits"],
    },
    {
        "id": "fundamentals",
        "label": "基本面",
        "note": "sidecar 主源，OpenBB 兜底",
        "units": ["fundamentals"],
    },
    {
        "id": "technicals",
        "label": "派生指标",
        "note": "由行情价格本地计算——行情挂它必挂",
        "units": ["technicals"],
    },
    {
        "id": "macro",
        "label": "宏观与事件",
        "note": "FRED 宏观读数 + Polymarket 赔率，二者相互独立",
        "units": ["macro", "prediction"],
    },
]


def main() -> int:
    import argparse

    parser = argparse.ArgumentParser(description="数据源预检")
    parser.add_argument("--date", default=None, help="分析交易日，缺省今天")
    args = parser.parse_args()
    try:
        result = run_preflight(args.date)
    except Exception as exc:  # noqa: BLE001
        print(f"preflight internal error: {type(exc).__name__}: {exc}")
        return 2
    for source in result["sources"]:
        mark = "★" if source["core"] else " "
        retried = f"  (重试 {source.get('attempts', 1)} 次)" if (source.get("attempts") or 1) > 1 else ""
        print(f" {mark} {source['label']:<16} {source['status']:<7}"
              + (f"  {source['error']}" if source["error"] else "") + retried)
    failed = result["core_failed"]
    if failed:
        names = "、".join(UNIT_LABELS.get(c, (c, False))[0] for c in failed)
        print(f"核心数据源失败：{names} —— 整批分析不启动。")
        return 1
    print("核心数据源全部正常。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
