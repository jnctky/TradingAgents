"""阶段 1：持仓批量分析流水线（筛选器 + 批量执行器 + 日报）。

只新增这一个文件，不改 TradingAgents 现有代码。用法：

    # 只看今天该分析谁，不跑模型（档位读 schedule.json）
    .venv/Scripts/python.exe my_tools/portfolio_run.py --dry-run

    # 档位/范围/并发缺省读 my_tools/state/schedule.json（OpenAlice 驾驶舱
    # 调度器写入，默认 deep + all + 串行）；CLI 显式传参可覆盖：
    .venv/Scripts/python.exe my_tools/portfolio_run.py --profile quick --scope triggers
    .venv/Scripts/python.exe my_tools/portfolio_run.py --only NVDA,QBTS

    # 中断后接着跑（已完成的不重跑）
    .venv/Scripts/python.exe my_tools/portfolio_run.py --resume

    # 不跑分析，只用已有结果重出日报
    .venv/Scripts/python.exe my_tools/portfolio_run.py --report-only

产物：
    my_tools/state/decisions-YYYY-MM-DD-<horizon>-<slot>.json
                                               结构化决策（给驾驶舱/程序读）
                                               顶层 progress = 实时进度汇总；
                                               每行 status ∈ queued/running/done/…
                                               顶层 horizon = 交易周期；slot = 场次
                                               每行 versions = 同一场次的历史版本
                                               每行 validation = 一致性校验结果
    my_tools/state/history.jsonl               历史决策流水（评级变化用，按周期+场次分行）
    <OpenAlice workspace>/portfolio/daily-YYYY-MM-DD-<horizon>-<slot>.md
                                               人读日报（git 留痕）

交易周期（--horizon，缺省 position 中线）决定回看窗口、指标权重、目标价区间、
止损与事件窗口。同一只标的、同一天的不同周期各存一份文件，互不覆盖。

场次（--slot，缺省 post）：一天两场——pre 盘前、post 盘后。盘前场次用的是
前一交易日收盘 + nasdaq 盘前成交快照，回答的是「下一场开盘怎么办」；盘后场次
回答「今天这场收得怎么样」。两场各存一份决策与日报，互不覆盖。

一场一个结论（2026-11-11 定，2026-11-12 从「一天」收窄到「一场」）：同一
交易日、同一档位、同一场次里已有结论的行，重跑一律保持原判——同一份数据跑两遍，
5 只里能有 2 只从 Underweight 变 Overweight，那不是分析，是采样。要再算一版，
显式加 --refresh（等同 --force）：它作为新版本追加（旧版保留可回看），校验层会
把「同数据翻向」标出来，日报里也会写出两轮评级。
"""

from __future__ import annotations

import argparse
import json
import multiprocessing as mp
import os
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _scrub_host_proxy() -> None:
    """清掉宿主注入的会话代理，让 .env 的精细分流成为唯一真源。

    WorkBuddy / ServiceHub / IDE 会话会注入 ``127.0.0.1:55xxx`` / ``64xxx``
    之类的临时代理。``tradingagents/__init__.py`` 用
    ``load_dotenv(override=False)``，宿主键会静默胜出、覆盖 .env 的
    「海外走 10808 / 国内与 Ark 直连」分流（2026-11-26 实测因此让
    FRED/SEC/Nasdaq 数据饥饿、reasoning 翻倍）。OpenAlice 的 ``taChildEnv()``
    只在 ``fire()`` 一条路径清了 8 个键；这里下沉到 TA 侧入口，让手动
    ``run_daily.bat``、Windows 计划任务、``fire()`` 三条路径行为一致。

    只按「值」删除会话代理，**保留 10808**；NO_PROXY 若不含 Ark 域名也删，
    交给 .env 回填完整白名单。刻意不碰 ``TRADINGAGENTS_ARK_REASONING_EFFORT``
    等驾驶舱注入的运行参数 —— 它们仍由 ``override=False`` 保护。
    """
    session = re.compile(r"(?:127\.0\.0\.1|localhost):(?!10808\b)\d+")
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy",
                "ALL_PROXY", "all_proxy"):
        value = os.environ.get(key)
        if value and session.search(value):
            os.environ.pop(key, None)
    for key in ("NO_PROXY", "no_proxy"):
        value = os.environ.get(key)
        if value and "ark.cn-beijing.volces.com" not in value:
            os.environ.pop(key, None)


_scrub_host_proxy()

# tradingagents/__init__.py 用 find_dotenv(usecwd=True)，从非项目根 cwd
# （计划任务 / 手动脚本 / 别的仓库）启动时可能找不到 .env —— 那样上面的
# 删键会让代理彻底丢失、海外数据全挂。按仓库根显式加载一次即可兜住；
# override=False 保证驾驶舱注入的 effort 等运行参数不会被覆盖。
from dotenv import load_dotenv  # noqa: E402 - 必须早于 import tradingagents
load_dotenv(ROOT / ".env", override=False)

from tradingagents import horizon  # noqa: E402 - 需要先把仓库根放进 sys.path


def _ensure_ark_api_key() -> None:
    """ARK_API_KEY 只存在系统环境变量（用户级注册表），不入任何文件。

    沙箱/计划任务/Hub 子进程可能没继承到用户环境变量，这里从 Windows
    注册表（HKCU\\Environment）兜底读一次。provider=ark 时没有它会在
    第一次 LLM 调用直接报 missing key，宁可提前补上。
    """
    if os.environ.get("ARK_API_KEY"):
        return
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
            value, _ = winreg.QueryValueEx(key, "ARK_API_KEY")
        if value:
            os.environ["ARK_API_KEY"] = value
    except OSError:
        pass  # 注册表也没有：维持缺省，后续由客户端给出明确报错


_ensure_ark_api_key()


def _ensure_minimax_cn_api_key() -> None:
    """MINIMAX_CN_API_KEY 只存在系统环境变量；子进程未继承时从注册表补一次。"""
    if os.environ.get("MINIMAX_CN_API_KEY"):
        return
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
            value, _ = winreg.QueryValueEx(key, "MINIMAX_CN_API_KEY")
        if value:
            os.environ["MINIMAX_CN_API_KEY"] = value
    except OSError:
        pass  # 注册表也没有：客户端会在调用时给出明确报错


_ensure_minimax_cn_api_key()


def _ensure_ark_direct() -> None:
    """把 Ark / MiniMax 端点强制加入 NO_PROXY，保证 LLM 调用不走代理。

    .env 的 NO_PROXY 会被 load_dotenv 的"不覆盖已有变量"规则跳过：批次通常
    由 OpenAlice 后端/计划任务拉起，注入的 NO_PROXY 只含 MiniMax 域名。缺
    ark 域名时 LLM 调用走 v2rayN，实测挂到 OpenAI 客户端 600s 超时再重试，
    单只必然顶爆 15 分钟上限（2026-11-18 WDC/QCOM 停滞的根因）。这里在
    进程级强制合并，无论谁注入的代理变量都生效。
    """
    llm_hosts = ("ark.cn-beijing.volces.com", ".volces.com", "api.minimax.cn", ".minimax.cn")
    for var in ("NO_PROXY", "no_proxy"):
        current = os.environ.get(var, "")
        for host in llm_hosts:
            if host not in current:
                current = f"{current},{host}" if current else host
        os.environ[var] = current


_ensure_ark_direct()


SIDECAR = "http://127.0.0.1:47995"
# 2026-11-25 契约解耦：TA 不再硬编码 ~/.openalice 路径，也不再自己推导宿主的
# 数据目录。所有宿主数据/输出路径都由 OpenAlice 生成的 run manifest 显式传入
# （--manifest <abs path>），TA 完全独立、离线可用：给一份 manifest 就能跑，
# 不需要后端在线，也不需要 OPENALICE_HOME。人工 CLI 可用 --watchlist 指定文件。
WATCHLIST: Path | None = None
# Standalone default lives inside the TA checkout — never a host data path.
# OpenAlice overrides it through manifest.paths.workspace.
WORKSPACE: Path = ROOT / "my_tools" / "reports"
STATE = ROOT / "my_tools" / "state"
_MANIFEST: dict | None = None


def apply_manifest(path: str | Path) -> dict:
    """Apply an OpenAlice run manifest (explicit contract, 2026-11-25).

    The host materialises one immutable manifest per run and passes its path.
    This module must never derive or probe an OpenAlice data path on its own.
    Returns the parsed manifest; raises on a missing/invalid contract so a
    broken spawn fails loudly instead of writing an empty result.
    """
    global STATE, WORKSPACE, _MANIFEST
    p = Path(path)
    if not p.is_absolute():
        p = (ROOT / p).resolve()
    if not p.is_file():
        raise FileNotFoundError(f"run manifest not found: {p}")
    data = json.loads(p.read_text(encoding="utf-8"))
    if data.get("schemaVersion") != 1:
        raise ValueError(f"unsupported manifest schemaVersion: {data.get('schemaVersion')}")
    if not isinstance(data.get("watchlist"), list) or not data["watchlist"]:
        raise ValueError("manifest watchlist is empty or missing")
    paths = data.get("paths") or {}
    if paths.get("stateDir"):
        STATE = Path(paths["stateDir"])
    if paths.get("workspace"):
        WORKSPACE = Path(paths["workspace"])
    STATE.mkdir(parents=True, exist_ok=True)
    WORKSPACE.mkdir(parents=True, exist_ok=True)
    _MANIFEST = data
    # 思考强度（2026-11-27）：manifest 是本次运行的显式契约，把它导出成
    # openai_client.get_llm() 读取的环境变量。这样定时/手动/补跑/单只重跑
    # 四条路径都经同一份 manifest，档位一致且可回溯。
    # 老 manifest 没有该字段时不动 env：交给后端注入值或 .env 的兜底默认 high。
    options = data.get("options") or {}
    effort = options.get("reasoningEffort")
    # 合法档顺序统一 max→high→medium→low→none（成员校验，顺序不影响行为）。
    if isinstance(effort, str) and effort.strip().lower() in (
        "max", "high", "medium", "low", "none",
    ):
        os.environ["TRADINGAGENTS_ARK_REASONING_EFFORT"] = effort.strip().lower()
    # 方案 2 (2026-11-30): 宏观指标整批缓存的显式契约开关，与 effort 走同一条
    # 「manifest options → env」通路，四条运行路径一致且可回溯。老 manifest 没有
    # 该字段时完全不动 env —— 缓存默认关，A/B 与回滚只需一个环境变量。
    tc = options.get("toolCache")
    if tc is True:
        os.environ["TA_TOOL_CACHE"] = "1"
    elif tc is False:
        os.environ["TA_TOOL_CACHE"] = "0"
    elif tc is None and (STATE / "tool_cache.enabled").exists():
        # 运行态开关（方案 2 试跑用）：manifest 没表态时，一个空标记文件即开启。
        # 这样不必改宿主（OpenAlice）就能让真实计划任务带上缓存；删掉即回滚。
        os.environ["TA_TOOL_CACHE"] = "1"
    return data


def _apply_manifest_from_argv(argv: list[str]) -> None:
    """Pre-scan argv so STATE is correct before main() takes the batch lock."""
    for i, arg in enumerate(argv):
        if arg == "--manifest" and i + 1 < len(argv):
            apply_manifest(argv[i + 1])
            return
        if arg.startswith("--manifest="):
            apply_manifest(arg.split("=", 1)[1])
            return

# 筛选阈值（都可用命令行覆盖）
MOVE_THRESHOLD = 0.05          # 单日涨跌 5%
FILING_LOOKBACK_DAYS = 5       # 近 5 个自然日内有 SEC 备案
STALE_DAYS = 7                 # 距上次分析超过 7 天
DEFAULT_LIMIT = 6
# 两个时间尺度，别再混成一个：
#   单只 timeout——从**该只自己启动**那一刻算（实测单只 deep 全档 4~10 分钟）；
#   整批 total  ——整批墙钟上限，防某一批跑飞拖住整晚。
# 曾经把 90 分钟当「单只上限」，实际写成「整批共享死线」，20 只排队到队尾
# 时死线早过，最后两只启动几秒就被杀（11-05 的 SPCX/TSLA）。
# 2026-11-13：200 分钟实测只够 21 只 deep 全档——12:19→15:39 恰好用满，
# 2026-11-19：方舟 deepseek-v4.1-flash 实测单只全流程 12.7 分钟（WDC），
# 但 22 只波动大，批次里一半以上超 15 分钟被掐（11-18 post 续跑 15/22 超时）。
# 单只提到 25 分钟；总预算 400 分钟（06:30 起跑最晚 13:10 启动队尾，
# 22 × 12.7 ≈ 280 分钟正常耗不完，个别慢标的也不会溢出）。
DEFAULT_TIMEOUT_MIN = 25
DEFAULT_TOTAL_TIMEOUT_MIN = 400

# 分析档位：快档砍掉 social/fundamentals 换速度；全档才是完整流水线。
QUICK_ANALYSTS = ["market", "news"]
DEEP_ANALYSTS = ["market", "social", "news", "fundamentals"]

# 档位配置的单一真相源是 my_tools/state/schedule.json——OpenAlice 驾驶舱的
# 调度器写、本脚本读。这样页面上改的档位对定时任务和手动运行同时生效，
# 而 CLI 显式传参依然最高优先。
DEFAULT_PROFILE = "deep"
DEFAULT_SCOPE = "all"
DEFAULT_CONCURRENCY = 1
DEFAULT_HORIZON = horizon.DEFAULT_HORIZON

# 场次（2026-11-12 用户需求）：一天两场——开盘前、收盘后。两场各自一份决策文件
# 和一份日报，互不覆盖；「一天一个结论」因此变成「一场一个结论」。
SLOTS = ("pre", "post")
DEFAULT_SLOT = "post"
SLOT_LABELS = {"pre": "盘前", "post": "盘后"}

# 触发权重：越大越优先
WEIGHT = {"filing": 100, "move": 80, "ma200": 60, "ma50": 40, "stale": 30, "manual": 200}

SEC_UA = os.environ.get("SEC_EDGAR_USER_AGENT", "TradingAgents contact@example.com")
SEC_FORMS = ("10-Q", "10-K", "8-K", "20-F", "6-K", "40-F")


# ------------------------------------------------------------------ HTTP 小工具

def _opener():
    """本地服务与 SEC 都直连：绕开会话注入的 http_proxy。"""
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _get_json(url: str, timeout: int = 20, headers: dict | None = None) -> dict:
    req = urllib.request.Request(url, headers=headers or {"User-Agent": SEC_UA})
    with _opener().open(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


_SIDECAR_RETRIES = 2          # transient 502/timeout get 2 extra tries …
_SIDECAR_RETRY_DELAYS = (1.5, 3.0)   # … after 1.5s then 3s (2026-11-19 INTC hit
                                     # a one-off HTTP 502 and was silently dropped)


def _sidecar_transient(exc: Exception) -> bool:
    """True for errors a retry can plausibly fix (5xx / transport hiccups).

    A 4xx (e.g. the sidecar's 400 for a coin it cannot source) is a *missing
    series*, not a flaky network — retrying would only add latency.
    """
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code >= 500
    return isinstance(exc, (urllib.error.URLError, TimeoutError, OSError))


def sidecar(model: str, **params) -> list[dict]:
    qs = urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
    url = f"{SIDECAR}/api/{model}?{qs}"
    last_exc: Exception | None = None
    for attempt in range(1 + _SIDECAR_RETRIES):
        try:
            data = _get_json(url, timeout=30)
            return data.get("rows") or []
        except Exception as exc:               # noqa: BLE001 — retry decides below
            if not _sidecar_transient(exc):
                raise
            last_exc = exc
            if attempt < _SIDECAR_RETRIES:
                delay = _SIDECAR_RETRY_DELAYS[min(attempt, len(_SIDECAR_RETRY_DELAYS) - 1)]
                print(f"[quote] sidecar {model} attempt {attempt + 1} failed "
                      f"({exc})；{delay}s 后重试")
                time.sleep(delay)
    assert last_exc is not None
    raise last_exc


# ------------------------------------------------------------------ 行情与历史

def daily_closes(ticker: str, end: str, days: int = 400,
                 asset_class: str = "equity") -> list[tuple[str, float]]:
    """最近 ``days`` 个自然日的收盘序列，按日期升序。

    Crypto reads Binance first and falls back to the sidecar: the sidecar can
    only reach CME bitcoin futures from here, so it answers for BTC and 400s on
    every other coin. Binance covers the whole watchlist through the local
    proxy, and the sidecar stays as the fallback for the days the proxy is off.
    """
    start = (date.fromisoformat(end) - timedelta(days=days)).isoformat()
    if asset_class == "crypto":
        try:
            from tradingagents.dataflows.vendors.crypto_binance import (
                daily_closes as binance_closes,
            )
            rows = binance_closes(ticker, start, end)
        except Exception:                       # noqa: BLE001 — fall back, never abort
            rows = []
        if rows:
            return rows[-days:]
        _note_crypto_fallback(ticker)
    try:
        rows = sidecar(_history_model(asset_class), symbol=ticker, interval="1d",
                       start_date=start, end_date=end)
    except Exception as exc:                   # noqa: BLE001 — an unreachable series is "no bars"
        # The sidecar answers 400 for a coin it cannot source; that is a missing
        # series, not a broken run, and the caller decides what to skip.
        print(f"[quote] {ticker} 无可用行情：{exc}")
        return []
    out = []
    for row in rows:
        try:
            day = str(row["date"])[:10]
            close = float(row["close"])
        except (KeyError, TypeError, ValueError):
            continue
        # The crypto series ignores start_date and returns its whole history
        # (back to 2017), so the window is enforced here rather than trusted.
        if day >= start:
            out.append((day, close))
    out.sort(key=lambda x: x[0])
    return out


_PROXY_NOTE_INTERVAL_S = 120.0
_proxy_note_last = 0.0


def _note_crypto_fallback(ticker: str) -> None:
    """Binance 失败必须可诊断，不能再是一行静默降级。

    2026-11-27 07:19 批次：10808 代理在跑批中途掉线，12 次
    ``WinError 10061`` 全被 sidecar 兜住，日志只剩一句「回退 sidecar」，
    用户完全看不到海外取数已降级。这里在首次（以及每 2 分钟）降级时就地
    探活代理，把「代理掉线」与「Binance 限流 / 反爬」区分开并打成
    ``[error]``。只增加日志与一次 1s TCP 探活，不改变任何取数 / 决策逻辑。
    """
    global _proxy_note_last
    now = time.time()
    if now - _proxy_note_last < _PROXY_NOTE_INTERVAL_S:
        print(f"[quote] [warn] {ticker} 走 Binance 失败，回退 sidecar"
              f"（可能只覆盖 BTC；同类代理告警已节略）")
        return
    _proxy_note_last = now
    try:
        from preflight import proxy_health
        health = proxy_health(timeout=1.0)
    except Exception as exc:  # noqa: BLE001 - 诊断失败不能影响主流程
        health = {"ok": False, "host": "127.0.0.1", "port": 10808,
                  "ms": 0, "error": f"{type(exc).__name__}: {exc}"}
    if health["ok"]:
        detail = (f"；代理 {health['host']}:{health['port']} 在线（{health['ms']}ms），"
                  "更可能是 Binance 限流 / 反爬")
    else:
        detail = (f"；[error] 代理 {health['host']}:{health['port']} 不可达"
                  f"（{health['error']}）—— 海外取数正在降级，请检查 xray / v2rayN")
    print(f"[quote] [error] {ticker} 走 Binance 失败，回退 sidecar"
          f"（可能只覆盖 BTC）{detail}")


def _ma(values: list[float], n: int) -> float | None:
    return sum(values[-n:]) / n if len(values) >= n else None


def market_snapshot(ticker: str, trade_date: str, asset_class: str = "equity") -> dict:
    """收盘价、单日涨跌、50/200 日均线，以及均线是否在今日被下穿。

    均线判定用「穿」不用「在下方」：长期趴在均线下的票每天都会触发状态，
    只有「昨天在上、今天在下」才是新事件，值得占用一次分析额度。
    """
    closes = daily_closes(ticker, trade_date, asset_class=asset_class)
    if not closes:
        return {"ticker": ticker, "error": "无行情数据"}
    values = [c for _, c in closes]
    last_date, last = closes[-1]
    prev = values[-2] if len(values) > 1 else None
    pct = (last / prev - 1) if prev else None
    prev_values = values[:-1]
    ma50, ma200 = _ma(values, 50), _ma(values, 200)
    prev_ma50, prev_ma200 = _ma(prev_values, 50), _ma(prev_values, 200)
    return {
        "ticker": ticker,
        "last_date": last_date,
        "last": last,
        "prev": prev,
        "pct": pct,
        "ma50": ma50,
        "ma200": ma200,
        "cross_50": bool(prev and ma50 and prev_ma50 and prev >= prev_ma50 and last < ma50),
        "cross_200": bool(prev and ma200 and prev_ma200 and prev >= prev_ma200 and last < ma200),
        "bars": len(values),
    }


# ------------------------------------------------------------------ 触发规则

def recent_filings(ticker: str, lookback_days: int) -> list[str]:
    """近 N 日内提交的财报类备案，如 ["10-K 2026-11-03"]。非美股返回空。"""
    try:
        from tradingagents.dataflows.vendors.sec_edgar import cik_for
        cik = cik_for(ticker)
        if not cik:
            return []
        data = _get_json(f"https://data.sec.gov/submissions/CIK{cik}.json", timeout=25)
        recent = (data.get("filings") or {}).get("recent") or {}
        forms = recent.get("form") or []
        dates = recent.get("filingDate") or []
        cutoff = date.today() - timedelta(days=lookback_days)
        out = []
        for form, filed in zip(forms, dates):
            if form not in SEC_FORMS:
                continue
            if date.fromisoformat(filed) >= cutoff:
                out.append(f"{form} {filed}")
        return out
    except Exception:                                    # 网络/字段漂移都不阻塞筛选
        return []


def load_history() -> dict[str, dict]:
    """每个标的最近一次决策（用于算评级变化、判断分析间隔）。"""
    path = STATE / "history.jsonl"
    latest: dict[str, dict] = {}
    if not path.exists():
        return latest
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        latest[row["ticker"]] = row
    return latest


def score_ticker(ticker: str, trade_date: str, history: dict[str, dict],
                 filing_lookback: int, stale_days: int,
                 asset_class: str = "equity") -> dict:
    """对单只标的打触发分，返回 {ticker, asset_class, score, reasons[], snapshot{}}。

    Crypto has no SEC filings and no 10-K cadence, so the filing rule is skipped
    rather than asked and failed: the trigger set for a coin is price behaviour
    plus staleness, which is what actually moves it.
    """
    snap = market_snapshot(ticker, trade_date, asset_class=asset_class)
    reasons: list[tuple[str, str]] = []                   # (规则, 人话)

    if asset_class != "crypto":
        filings = recent_filings(ticker, filing_lookback)
        if filings:
            reasons.append(("filing", f"近{filing_lookback}日披露 {filings[0]}"))

    if snap.get("pct") is not None and abs(snap["pct"]) >= MOVE_THRESHOLD:
        reasons.append(("move", f"单日 {snap['pct'] * 100:+.1f}%"))

    if snap.get("cross_200"):
        reasons.append(("ma200", "今日下穿 200 日线"))
    elif snap.get("cross_50"):
        reasons.append(("ma50", "今日下穿 50 日线"))

    prev = history.get(ticker)
    if prev:
        gap = (date.fromisoformat(trade_date) - date.fromisoformat(prev["date"])).days
        if gap >= stale_days:
            reasons.append(("stale", f"距上次分析 {gap} 天"))
    else:
        reasons.append(("stale", "从未分析过"))

    score = max((WEIGHT[rule] for rule, _ in reasons), default=0)
    return {
        "ticker": ticker,
        "asset_class": asset_class,
        "score": score,
        "reasons": [text for _, text in reasons],
        "rules": [rule for rule, _ in reasons],
        "snapshot": snap,
    }


def load_schedule_defaults() -> dict:
    """读档位配置。优先用 run manifest 的 options（2026-11-25 契约解耦：
    不再依赖 OpenAlice 写的 schedule.json 共享文件）；无 manifest 时回退到
    TA 自己的 schedule.json 与 CLI，保持离线独立运行能力。"""
    raw: dict = {}
    if _MANIFEST is not None:
        raw = dict(_MANIFEST.get("options") or {})
    else:
        try:
            raw = json.loads((STATE / "schedule.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
    profile = raw.get("profile")
    if profile not in ("quick", "deep"):
        profile = DEFAULT_PROFILE
    scope = raw.get("scope")
    if scope not in ("triggers", "all"):
        scope = DEFAULT_SCOPE
    conc = raw.get("concurrency")
    concurrency = conc if isinstance(conc, int) and 1 <= conc <= 4 else DEFAULT_CONCURRENCY
    try:
        code = horizon.resolve(raw.get("horizon"))
    except ValueError:
        code = DEFAULT_HORIZON
    return {"profile": profile, "scope": scope, "concurrency": concurrency,
            "horizon": code}


def decisions_path(trade_date: str, code: str, slot: str = DEFAULT_SLOT) -> Path:
    """One date's decisions for one horizon, in one session slot.

    A single file per date could only ever hold one period, so a swing run and
    a long-term run on the same day overwrote each other. The same argument
    arrived a second time on 2026-11-12 for sessions: the pre-open run and the
    close run answer different questions on the same day, and one file meant
    the second overwrote the first. Horizon and slot are both in the filename;
    the unsuffixed and the horizon-only names stay readable for files written
    before each distinction existed.
    """
    return STATE / f"decisions-{trade_date}-{code}-{slot}.json"


def legacy_decisions_path(trade_date: str) -> Path:
    """The pre-horizon file for a date, if any (read-only, never rewritten)."""
    return STATE / f"decisions-{trade_date}.json"


def horizon_decisions_path(trade_date: str, code: str) -> Path:
    """The pre-slot file for a date+horizon (read-only, never rewritten)."""
    return STATE / f"decisions-{trade_date}-{code}.json"


def resolve_decisions_path(trade_date: str, code: str,
                           slot: str = DEFAULT_SLOT) -> Path:
    """The file to *read* a date's verdicts from for ``code`` in ``slot``.

    Prefers the slot-suffixed file; falls back to the horizon-only file, then
    to the unlabelled one, and only for the close slot — those runs were the
    after-close analysis, which is what ``post`` means. A pre slot with no
    file of its own has genuinely not run; borrowing the close run's verdicts
    would show the reader a report that claims to know the pre-market.
    """
    suffixed = decisions_path(trade_date, code, slot)
    if suffixed.exists():
        return suffixed
    if slot != DEFAULT_SLOT:
        return suffixed
    by_horizon = horizon_decisions_path(trade_date, code)
    if by_horizon.exists():
        return by_horizon
    if code != DEFAULT_HORIZON:
        return suffixed
    legacy = legacy_decisions_path(trade_date)
    return legacy if legacy.exists() else suffixed


def _run_file(trade_date: str, code: str, ticker: str,
              slot: str = DEFAULT_SLOT) -> Path:
    """Scratch file one child process writes its result to.

    ``code`` and ``slot`` are in the name for the same reason they are in the
    decisions file: two horizons (or two sessions) of one ticker must not read
    each other's result.
    """
    return STATE / f"_run_{trade_date}_{code}_{slot}_{ticker}.json"


def _clear_trace_if_fresh(trace_file: Path, graph, ticker: str,
                          trade_date: str, asset_type: str) -> None:
    """Clear a trace only when this run is not resuming a checkpoint.

    A resumed graph skips already-completed tool nodes, so their trace rows
    cannot be regenerated; deleting the file would silently under-report tool
    calls and data integrity. If checkpoint state is uncertain, keep the
    trace rather than destroy evidence.
    """
    if graph.config.get("checkpoint_enabled"):
        try:
            from tradingagents.graph.checkpointer import checkpoint_step

            if checkpoint_step(
                graph.config["data_cache_dir"], ticker, str(trade_date),
                graph._run_signature(asset_type),
            ) is not None:
                return
        except Exception:
            return
    if trace_file.exists():
        trace_file.unlink()


def report_path(trade_date: str, code: str, slot: str = DEFAULT_SLOT) -> Path:
    """The human-facing daily report for one (date, horizon, session)."""
    return WORKSPACE / f"daily-{trade_date}-{code}-{slot}.md"


def data_through(trade_date: str, slot: str) -> str:
    """行情截止的美东交易日（数据日）。

    两个日期分工（2026-11-12 用户定的口径）：**报告日期**是页面归属——
    pre 场 = 它服务的那次开盘（跑的那一刻的美东日历日），post 场 = 它复盘的
    那次收盘；**数据日**是行情 K 线截止的交易日，两者不是一回事。以前两个
    场共用「最近收盘日」当报告日期，盘前场被编到前一天的页上：11-12 的
    盘前挂在 11-11 页、比 11-11 的盘后还晚 14 小时，这正是被发现的问题。

    pre 的数据日 = 报告日的前一个交易日（周末回退；美股假日没有交易日历，
    暂时认不出来——那天会拿到前一天的重复 K 线，靠数据完整性条目兜底）。
    post 的数据日 = 报告日本身。
    """
    if slot != "pre":
        return trade_date
    day = date.fromisoformat(trade_date) - timedelta(days=1)
    while day.weekday() >= 5:
        day -= timedelta(days=1)
    return day.isoformat()


def report_date_at(slot: str, now: datetime) -> str:
    """report_date 的时间可注入版（测试用）。naive 输入按北京时间理解。"""
    now_et = _et(now)
    if slot != "pre":
        return us_session_date_at(now)
    return now_et.date().isoformat()


def report_date(slot: str) -> str:
    """报告日期（页面归属）。

    post：最近一个已收盘的美股交易日（见 us_session_date）。
    pre：**此刻的美东日历日**——盘前场服务的就是「今天」的开盘，跑在 11-12
    美东早上、就该编在 11-12 页，而不是被「最近收盘日」推回 11-11。
    crypto 周末照常有行情，所以 pre 不跳周末；周六周日的 pre 页照样成立，
    只是美股没有新收盘，数据日回退到周五。
    """
    return report_date_at(slot, _now_et())


def analysts_for(profile: str) -> list[str]:
    return list(QUICK_ANALYSTS if profile == "quick" else DEEP_ANALYSTS)


def read_watchlist() -> list[dict]:
    """Every tracked symbol with the asset class that decides how to read it.

    2026-11-25: the universe comes from the run manifest (materialised by
    OpenAlice from its watchlist store), not from a hardcoded host path. The
    `--watchlist` CLI override keeps standalone/offline runs working.
    """
    if _MANIFEST is not None:
        rows = _MANIFEST.get("watchlist") or []
    elif WATCHLIST is not None:
        rows = json.loads(WATCHLIST.read_text(encoding="utf-8"))
    else:
        raise RuntimeError(
            "no watchlist source: pass --manifest <path> (OpenAlice) or "
            "--watchlist <path> (standalone run)")
    out = []
    for row in rows:
        symbol = str(row.get("symbol") or "").strip()
        if not symbol:
            continue
        asset_class = str(row.get("assetClass") or "equity").lower()
        if asset_class not in ("equity", "crypto"):
            continue          # an asset class neither pipeline can read would only fail later
        out.append({"symbol": symbol, "asset_class": asset_class})
    return out


def _history_model(asset_class: str) -> str:
    """Sidecar model for daily bars: crypto has its own series, not an equity one."""
    return "CryptoHistorical" if asset_class == "crypto" else "EquityHistorical"


def select(only: list[str] | None, limit: int, trade_date: str,
           filing_lookback: int, stale_days: int,
           scope: str = "triggers") -> tuple[list[dict], list[dict]]:
    """选股：``triggers``=打分筛选只留高分；``all``=全部持仓例行巡检。

    返回 ``(picks, broken)``。两种模式都要 snapshot（驾驶舱要显示现价/涨幅），
    所以照常逐只打分；``all`` 不按分数过滤、不截断。「无行情数据」的标的
    不进 picks——没有收盘价就没法分析，硬跑只会烧 token——但**必须返回**：
    2026-11-19 INTC 因一次瞬时 502 被静默排除，页面上它看起来只是"尚未生成"，
    谁也看不出数据源出了问题（2026-11-20 用户要求：丢失/失败要在标的行
    明确显示错误状态与原因）。
    """
    history = load_history()
    watchlist = read_watchlist()
    class_of = {item["symbol"]: item["asset_class"] for item in watchlist}
    if only:
        picks = []
        for ticker in only:
            item = score_ticker(ticker, trade_date, history, filing_lookback,
                                stale_days, asset_class=class_of.get(ticker, "equity"))
            item["score"] = WEIGHT["manual"]
            item["reasons"].insert(0, "手动指定")
            picks.append(item)
        return picks[:limit], []

    scored = [score_ticker(item["symbol"], trade_date, history, filing_lookback,
                           stale_days, asset_class=item["asset_class"])
              for item in watchlist]
    broken = [s for s in scored if s["snapshot"].get("error")]
    if scope == "all":
        if broken:
            print(f"[select] 无行情数据、跳过：{', '.join(s['ticker'] for s in broken)}")
        picks = [s for s in scored if not s["snapshot"].get("error")]
        for item in picks:
            # 例行巡检也要有触发理由，否则页面②区全空。stale 天然兜底：
            # 没有事件时就只剩「距上次分析 N 天」。
            if not item["reasons"]:
                item["reasons"].append("例行巡检")
        # 事件触发（备案/异动/下穿）排前面，例行巡检垫底；同分保持 watchlist 顺序。
        picks.sort(key=lambda s: -s["score"])
        return picks, broken
    picks = [s for s in scored if s["score"] > 0 and not s["snapshot"].get("error")]
    picks.sort(key=lambda s: (-s["score"], s["ticker"]))
    return picks[:limit], broken


# ------------------------------------------------------------------ 指数期货

def market_tape_path(trade_date: str, slot: str) -> Path:
    """这一场那一份指数期货快照。场次进文件名：盘前与盘后是两个读数。"""
    return STATE / "data_sources" / trade_date / f"index_futures_{slot}.json"


def fetch_market_tape(trade_date: str, slot: str) -> dict:
    """整批只取一次，原子落盘，子进程按路径读同一个文件。"""
    from tradingagents.dataflows.vendors.futures import fetch_index_futures

    tape = fetch_index_futures(slot)
    path = market_tape_path(trade_date, slot)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(tape, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)
    return tape


def read_market_tape(trade_date: str | None = None,
                     slot: str | None = None) -> dict | None:
    """读这一场那份期货快照。

    取数只在 ``run_batch`` 里做一次：子进程与报告都读同一个文件，同一批才不会
    出现两只标的看到不同时刻的期货价。所以这里先看父进程留下的环境变量，没有
    就按 (日期, 场次) 落到磁盘路径（``--report-only`` 重生成日报时走这条）。
    都没有就是没有，不现场补取。
    """
    raw = os.environ.get("TA_MARKET_TAPE")
    paths: list[Path] = []
    if raw:
        paths.append(Path(raw))
    if trade_date and slot:
        paths.append(market_tape_path(trade_date, slot))
    for path in paths:
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
    return None


# ------------------------------------------------------------------ 批量执行（子进程）

def _run_one(ticker: str, trade_date: str, analysts: list[str], out_path: str,
             asset_type: str = "stock", code: str = DEFAULT_HORIZON,
             slot: str = DEFAULT_SLOT, fresh: bool = False) -> None:
    """子进程：跑一只，结果写 JSON。异常也写文件，父进程只看文件。

    ``asset_type`` picks the graph's crypto pipeline; passing a coin down the
    stock path would make every fundamentals tool fail and the analysts
    argue about a balance sheet that does not exist.

    ``code`` is the trading horizon. It rides on the graph config so every
    agent sees the same period, and it is part of the report directory name so
    two horizons of the same ticker never share a folder.

    ``slot`` is the session this run answers for. The pre-open run has no bar
    for today, so it is handed the extended-session tape (nasdaq pre-market
    row) as an entry reference — traced, dated, and explicitly not a close.
    """
    payload = {"ticker": ticker, "status": "failed", "rating": None,
               "target_price": None, "target_basis": None, "confidence": None,
               "decision": "", "error": "",
               "horizon": code, "slot": slot,
               "asset_class": "crypto" if asset_type == "crypto" else "equity"}
    started = time.time()
    # Provenance trace for this ticker: the vendor router appends one JSONL
    # record per data call (which vendor answered, how long, what came back).
    # Set before the graph imports so every tool call in this process lands in
    # the same file; the cockpit reads it per (date, horizon, slot, ticker).
    trace_file = STATE / "data_sources" / trade_date / f"{ticker}_{code}_{slot}.jsonl"
    trace_file.parent.mkdir(parents=True, exist_ok=True)
    os.environ["TA_TRACE_FILE"] = str(trace_file)
    os.environ["TA_TRACE_TICKER"] = ticker
    try:
        from cli.stats_handler import StatsCallbackHandler
        from tradingagents.default_config import DEFAULT_CONFIG
        from tradingagents.dataflows.vendors.premarket import (
            fetch_extended_session,
            render_extended_session,
            snapshot_row_fields,
        )
        from tradingagents.graph.trading_graph import TradingAgentsGraph

        stats = StatsCallbackHandler()
        config = DEFAULT_CONFIG.copy()
        config["horizon"] = code
        # A stable run identity for checkpoint isolation: pre/post sessions
        # must never share a thread even if their live context is identical.
        config["slot"] = slot
        # 扩展时段快照（2026-11-12）：盘前场次回答的是「开盘怎么走」，靠前收盘
        # 推不出来。取不到就照实标 DATA_UNAVAILABLE，绝不拿前收盘冒充盘前价。
        session_snapshot = fetch_extended_session(
            ticker, asset_class=payload["asset_class"], slot=slot)
        payload["extended_session"] = snapshot_row_fields(session_snapshot)
        # 指数期货（市场级）：解释「为什么这一只今天开盘是这个方向」。父进程
        # 已整批取过一次，这里只读那份文件——同一批标的必须看到同一时刻的数。
        from tradingagents.dataflows.vendors.futures import (
            render_index_futures,
            tape_row_fields,
        )

        tape = read_market_tape()
        payload["index_futures"] = tape_row_fields(tape)
        user_prompt = os.environ.get("TRADINGAGENTS_USER_PROMPT", "").strip()
        config["session_context"] = "\n\n".join(
            block for block in (render_index_futures(tape),
                                render_extended_session(session_snapshot),
                                user_prompt) if block)
        # 同一 session 里这只标的上一轮的结论（重跑才有）。数据没变却翻向，
        # 是这轮 5 只里出现两次的失效模式：组合经理必须看到它。
        prior = _prior_call(trade_date, code, ticker, slot)
        if prior["rating"]:
            described = (
                f"{prior['rating']}"
                + (f", target {prior['target']:g}" if prior["target"] else "")
                + (f", confidence {prior['confidence']:.2f}" if prior["confidence"] else "")
                + (f" (run at {prior['at']})" if prior["at"] else "")
            )
            config["prior_call"] = described
            payload["prior_rating"] = prior["rating"]
            payload["prior_at"] = prior["at"]
        graph = TradingAgentsGraph(analysts, config=config,
                                   debug=False, callbacks=[stats])
        if fresh:
            from tradingagents.graph.checkpointer import clear_ticker_checkpoints

            clear_ticker_checkpoints(config["data_cache_dir"], ticker)
        _clear_trace_if_fresh(trace_file, graph, ticker, trade_date, asset_type)
        state, signal = graph.propagate(ticker, trade_date, asset_type=asset_type)
        text = (state or {}).get("final_trade_decision") or ""
        # 工具调用数以 trace 为准：回调只挂在了 LLM 客户端上，ToolNode 不经过
        # 它，stats.tool_calls 恒为 0；router 每个 JSONL 行恰好对应一次工具调用。
        try:
            trace_tool_calls = sum(1 for _ in open(trace_file, encoding="utf-8")) if trace_file.exists() else 0
        except OSError:
            trace_tool_calls = 0
        payload.update({
            "status": "done",
            "rating": (state or {}).get("final_rating") or signal,
            "target_price": parse_target_price(text),
            "target_basis": parse_target_basis(text),
            "confidence": parse_confidence(text),
            "decision": text,
            "investment_plan": (state or {}).get("investment_plan") or "",
            "memory_note": (state or {}).get("memory_note") or "",
            "llm_calls": stats.llm_calls,
            "tool_calls": trace_tool_calls or stats.tool_calls,
            "tokens_in": stats.tokens_in,
            "tokens_out": stats.tokens_out,
            "reasoning_tokens": getattr(stats, "reasoning_tokens", 0),
        })
        # 数据完整性（2026-11-11 用户核心原则）：由取数轨迹汇总，进决策行。
        # complete=False 的行在驾驶舱默认行内必须标明「数据不完整」。
        try:
            from tradingagents.dataflows.data_integrity import summarize_trace

            integrity = summarize_trace(trace_file)
        except Exception:                     # noqa: BLE001 - 完整性是增量，绝不毁掉决策
            integrity = None
        payload["data_integrity"] = integrity
        payload["data_complete"] = bool(integrity and integrity.get("complete"))
        # 报告头部 meta（D-C，2026-12-01）：把本次单只运行的统计注入 state，
        # reporting.py / report_html.py 从 final_state 读取并前置到报告最上方。
        # 数据全部来自本次运行自身（stats / started / env），不读 OpenAlice 文件，
        # 保持 TA 完全独立、离线可用（D1）。
        try:
            _effort = os.environ.get("TRADINGAGENTS_ARK_REASONING_EFFORT", "").strip().lower()
            state["_run_meta"] = {
                "llm_calls": stats.llm_calls,
                "tool_calls": trace_tool_calls or stats.tool_calls,
                "tokens_in": stats.tokens_in,
                "tokens_out": stats.tokens_out,
                "reasoning_tokens": getattr(stats, "reasoning_tokens", 0),
                "started_at": datetime.fromtimestamp(started).isoformat(timespec="seconds"),
                "finished_at": datetime.now().isoformat(timespec="seconds"),
                "elapsed_sec": round(time.time() - started, 1),
                "reasoning_effort": _effort,
            }
        except Exception:                          # noqa: BLE001 - meta 是增量，绝不毁掉决策
            pass
        # 和 CLI 一样落完整报告，驾驶舱的「深潜」才有地方可跳
        try:
            base_dir = graph.default_report_path(ticker)
            # 同名同刻的两档（或两场）会撞在一起：目录名带周期与场次后缀
            report_dir = base_dir.parent / f"{base_dir.name}_{code}_{slot}"
            evidence = None
            try:
                from tradingagents.report_assets import build_evidence

                evidence = build_evidence(ticker, trade_date, trace_path=trace_file)
            except Exception:                     # noqa: BLE001 - 证据是增量，绝不毁掉报告
                evidence = None
            graph.save_reports(state, ticker, report_dir, html=True, evidence=evidence)
            payload["report_dir"] = str(report_dir)
        except Exception as exc:                          # noqa: BLE001 - 报告失败不毁掉决策
            payload["report_dir"] = ""
            payload["report_error"] = f"{type(exc).__name__}: {exc}"
    except BaseException as exc:                          # noqa: BLE001 - 子进程必须兜住一切
        payload["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        payload["elapsed_sec"] = round(time.time() - started, 1)
        Path(out_path).write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


#: 正文里把某个价位说成「止损/防线/失效位」的说法。命中即说明这个数字是标的
#: 失效线，不是目标（见 validate_row 的 target_is_the_stop）。
_STOP_MARKERS = re.compile(
    r"(止损|止蚀|防线|失效|确认线|铁底|invalidat\w*|stop[\s-]?loss|abandon\w*)", re.I)


def _target_called_a_stop(decision: str, target: float) -> str | None:
    """If the write-up calls the target level a stop or a failure line, name it.

    Adjacency only: the number must sit within a few characters of the marker.
    A sentence that mentions both a stop at 74 and a target at 52 is two
    different levels and must not be flagged.
    """
    for number in dict.fromkeys((f"{target:g}", f"{target:.2f}")):
        near = re.escape(number)
        for pattern in (_STOP_MARKERS.pattern + r"[^0-9。；\n]{0,8}" + near,
                        near + r"[^0-9。；\n]{0,6}" + _STOP_MARKERS.pattern):
            match = re.search(pattern, decision, re.I)
            if match:
                return match.group(1)
    return None


def _prior_call(trade_date: str, code: str, ticker: str,
                slot: str = DEFAULT_SLOT) -> dict:
    """这一轮之前，同一天同一周期同一场次里这只标的的结论（没有就是空）。

    「同 session」是判据：同一天、同一档位、同一场次、数据没换，结论却翻向，
    说明问题在采样而不在市场。跨日或跨场次的评级变化是正常的（盘前是计划、
    盘后是复盘），不进这条。
    """
    blank = {"rating": None, "target": None, "confidence": None, "at": None}
    try:
        data = json.loads(resolve_decisions_path(trade_date, code, slot)
                          .read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return blank
    row = (data.get("results") or {}).get(ticker) or {}
    # 父进程在 spawn 之前就把这一行标成 running（保留旧评级/旧目标价），所以
    # 这里必须接受 running：那正是「上一次的结论」还在的唯一时刻。
    if row.get("status") not in ("done", "running") or not row.get("rating"):
        return blank
    target = row.get("target_price")
    confidence = row.get("confidence")
    return {
        "rating": row.get("rating"),
        "target": target if isinstance(target, (int, float)) else None,
        "confidence": confidence if isinstance(confidence, (int, float)) else None,
        "at": row.get("finished_at") or row.get("started_at"),
    }


def parse_confidence(text: str) -> float | None:
    """组合经理的自评信心度（0~1）；``not provided`` 或越界视为缺失，绝不猜。"""
    for pattern in (r"Confidence[^\d\n]{0,14}([01](?:\.\d+)?)",
                    r"信心(?:度)?[^\d\n]{0,14}([01](?:\.\d+)?)"):
        match = re.search(pattern, text or "")
        if not match:
            continue
        try:
            value = float(match.group(1))
        except ValueError:
            continue
        if 0.0 <= value <= 1.0:
            return value
    return None


def parse_target_price(text: str) -> float | None:
    """从决策文本里捞组合经理给的目标价，捞不到就 None（绝不编造）。

    优先取 ``Price Target`` 字段；中文里要排除「分析师共识目标价」——那是
    市场共识，不是本次判断，混用会让日报看起来像模型自相矛盾。
    """
    for pattern in (r"Price\s*Target[^\d]{0,12}\$?([\d,]+(?:\.\d+)?)",
                    r"(?<!共识)目标价[^\d]{0,12}\$?([\d,]+(?:\.\d+)?)"):
        match = re.search(pattern, text or "")
        if match:
            try:
                return float(match.group(1).replace(",", ""))
            except ValueError:
                continue
    return None


_TARGET_BASES = {"valuation", "consensus", "structural", "none"}

#: 日报里给依据用的短标签：一个数字旁边必须能看出它量的是估值还是图上的位置。
_BASIS_ZH = {"valuation": "估值", "consensus": "共识", "structural": "结构"}


def parse_target_basis(text: str) -> str | None:
    """读组合经理标的「目标价依据」，读不到就 None（不猜）。

    依据决定该目标价怎么校验：估值/共识目标必须落在周期的幅度带内；结构性
    目标（阻力/支撑/测量移动/缺口）测的是图上已有的位置，允许超出带。真正
    要报的错是「有数字没有依据」和「依据与方向互相矛盾」。
    """
    match = re.search(r"\*\*Target\s*Basis\*\*\s*[:：]\s*([A-Za-z]+)", text or "")
    if not match:
        return None
    value = match.group(1).strip().lower()
    return value if value in _TARGET_BASES else None


_RATING_ENUM = {"Buy", "Overweight", "Hold", "Underweight", "Sell"}


def _rating_direction(rating: str | None) -> int:
    """+1 bullish, -1 bearish, 0 neutral/unknown — the sign the target must take."""
    key = (rating or "").strip().lower()
    if key in ("buy", "overweight"):
        return 1
    if key in ("sell", "underweight"):
        return -1
    return 0

#: A range with a unit, matched as one token. Anchoring the unit to the number
#: matters: a bare "周" also appears in 中周期, which used to turn "1-3 个月" into
#: a two-week call and flag a compliant decision.
_RANGE_RE = re.compile(
    r"(\d+(?:\.\d+)?)\s*(?:[-~–—至到]\s*(\d+(?:\.\d+)?))?\s*"
    r"(个?(?:月|週|周|交易日|日|天|年)|months?|weeks?|years?|days?)",
    re.IGNORECASE,
)


def _unit_days(unit: str) -> int:
    unit = unit.lower()
    if "月" in unit or unit.startswith("month"):
        return 30
    if "周" in unit or "週" in unit or unit.startswith("week"):
        return 7
    if "年" in unit or unit.startswith("year"):
        return 365
    return 1


def _stated_hold_days(text: str) -> tuple[float, float] | None:
    """Read a holding period out of free text as a day range, or None.

    Handles what the model actually writes — ``1-3 个月``, ``2–6 周``,
    ``6-12 months``, ``隔夜至 5 个交易日`` — and refuses anything it cannot pin
    down, so a vague phrase is not mistaken for a compliant one.
    """
    match = _RANGE_RE.search(text or "")
    if not match:
        return None
    days = _unit_days(match.group(3))
    first = float(match.group(1))
    second = float(match.group(2)) if match.group(2) else first
    return (min(first, second) * days, max(first, second) * days)


def validate_row(row: dict, code: str) -> dict:
    """Check a finished row against the horizon it claims to answer for.

    These are arithmetic checks, not judgments: a target price four percent
    away cannot be a three-month call, and a stop on the wrong side of entry is
    not a stop. Flagging is deliberate — the text is kept as written so the
    reader can see what the model said, but a flagged row is never silently
    presented as a clean one.
    """
    h = horizon.get(code)
    flags: list[str] = []
    #: 非阻断信息：目标空间窄于本档下沿。不是错误，但读者必须知道。
    space: dict | None = None
    decision = row.get("decision") or ""

    rating = row.get("rating")
    if rating and rating not in _RATING_ENUM:
        flags.append(f"rating_invalid: {rating}")
    # 同一 session 的重跑（2026-11-11）：数据没变，评级从看多翻到看空（或反之），
    # 说明这一票是采样噪声而不是判断。跨过 Hold 也算——「减仓」和「维持不动」
    # 是两个不同的建议，读者按下的是不同的键。
    prior_rating = row.get("prior_rating")
    if rating and prior_rating and rating != prior_rating:
        before, now = _rating_direction(prior_rating), _rating_direction(rating)
        crossed_hold = before * now < 0 or 0 in (before, now)
        if crossed_hold:
            flags.append(f"rating_flipped_on_rerun: {prior_rating} → {rating}"
                         "（同一天、同一档位、同一份数据）")

    confidence = row.get("confidence")
    if isinstance(confidence, (int, float)) and not 0.0 <= confidence <= 1.0:
        flags.append(f"confidence_out_of_range: {confidence}")

    target = row.get("target_price")
    if not isinstance(target, (int, float)):
        target = parse_target_price(decision)
    basis = row.get("target_basis") or parse_target_basis(decision)
    last = (row.get("snapshot") or {}).get("last")
    target_given = isinstance(target, (int, float))
    if target_given and basis == "none":
        # 标了「无依据」却仍给出数字，是模型自相矛盾；没标（旧批次）不追究，
        # 那些行的文本里本来就没有这个字段可读。
        flags.append("target_basis_conflict: 标为 none 却给了目标价")
    if target_given and isinstance(last, (int, float)) and last > 0:
        implied = target / last - 1
        direction = _rating_direction(rating)
        band = (h.target_text if direction >= 0
                else f"−{h.target_hi * 100:.0f}% to −{h.target_lo * 100:.0f}%")
        # 三层判定，顺序不能换：方向 → 幅度 → 依据。
        if direction != 0 and implied * direction < 0:
            # Underweight 配一个高于现价的目标价：依据是什么都自相矛盾。
            flags.append(f"target_direction_mismatch: {implied * 100:+.1f}% vs {band}")
        elif direction == 0:
            # Hold 没有方向，但一个远超本档幅度的目标价仍然不成立。
            if abs(implied) > h.target_hi + 0.005:
                flags.append(
                    f"target_horizon_mismatch: Hold {implied * 100:+.1f}% "
                    f"vs ±{h.target_hi * 100:.0f}%")
        elif basis == "structural":
            # 结构性目标免幅度带，但不能变成任何远价的免责声明。
            if abs(implied) > max(h.target_hi * 3, 0.5):
                flags.append(f"target_structural_outlier: {implied * 100:+.1f}% vs {band}")
            elif abs(implied) < h.target_lo - 0.005:
                # 2026-11-11 用户拍板 B：图上最近的自然终点就在带内、更远的
                # 结构位并不存在时，硬凑一个目标价才是编数据。这种情况不是
                # 失败，而是一条读者必须看见的信息——这段判断空间撑不满本
                # 档的持有期。所以记进 space，不进 flags。
                space = {
                    "pct": round(abs(implied) * 100, 1),
                    "band_lo": round(h.target_lo * 100, 1),
                    "text": (f"目标空间 {abs(implied) * 100:.1f}%，"
                             f"窄于本档下沿 {h.target_lo * 100:.0f}%"),
                }
        else:
            lo, hi = (h.target_lo, h.target_hi) if direction > 0 else (-h.target_hi, -h.target_lo)
            if not lo - 0.005 <= implied <= hi + 0.005:
                flags.append(f"target_horizon_mismatch: {implied * 100:+.1f}% vs {band}")

    # 目标价被同一段正文称作止损/防线/失效位（2026-11-11）。图上那道「跌到这里
    # 就认输」的线离现价最近，模型最容易抓它填目标价列；幅度校验看不出来（同一
    # 个数字），只有文本能看出来。只认邻近：数字前后几个字内必须出现标记词，
    # 差一整个分句就不算——实测 22 只里 3 只命中，逐条看过都是真的。
    if target_given and decision:
        stop_marker = _target_called_a_stop(decision, target)
        if stop_marker:
            flags.append(f"target_is_the_stop: 正文称同一价位为「{stop_marker}」"
                         "（目标价是终点，不是失效线）")

    match = re.search(r"\*\*Time\s*Horizon\*\*\s*[:：]\s*(.+)", decision)
    stated = _stated_hold_days(match.group(1)) if match else None
    if stated:
        mid = (stated[0] + stated[1]) / 2
        if not h.hold_lo_days <= mid <= h.hold_hi_days:
            flags.append(
                f"time_horizon_mismatch: {match.group(1).strip()[:40]} vs {h.hold_zh}")

    # 数据完整性（2026-11-11 用户核心原则）：价格管道失败却给出目标价，等于
    # 用替代数据定价。flag 出来让页面明示，文本照录，绝不静默。
    integrity = row.get("data_integrity")
    if integrity and not integrity.get("complete"):
        from tradingagents.dataflows.data_integrity import (
            CATEGORY_LABELS,
            failed_price_categories,
        )

        missing = integrity.get("missing") or []
        if missing:
            names = "、".join(CATEGORY_LABELS.get(c, c) for c in missing)
            flags.append(f"data_incomplete: {names}")
        if failed_price_categories(integrity) and isinstance(target, (int, float)):
            flags.append("target_unbacked_by_price: 价格数据缺失但给出了目标价")

    verdict = {"passed": not flags, "horizon": code, "flags": flags}
    if space is not None:
        verdict["space"] = space
    return verdict


def _validate(row: dict, code: str) -> dict:
    """Attach validation to a finished row; unfinished rows carry no verdict."""
    if row.get("status") != "done":
        return row
    return {**row, "validation": validate_row(row, code)}


def _snapshot_fields(snapshot: dict | None) -> dict:
    """驾驶舱要的行情快照（现价/涨跌/均线），只挑可 JSON 化的标量。

    ``last_date`` rides along so the page can say which session the close came
    from: prices are read at selection time, and a row rerun two days later
    must not look like it was priced today.
    """
    if not isinstance(snapshot, dict):
        return {}
    out: dict = {}
    for key in ("last", "pct", "ma50", "ma200"):
        value = snapshot.get(key)
        if isinstance(value, (int, float)):
            out[key] = value
    if isinstance(snapshot.get("last_date"), str):
        out["last_date"] = snapshot["last_date"][:10]
    return out


def _progress(results: dict[str, dict]) -> dict:
    """顶层进度汇总，前端轮询时不用自己遍历 results。"""
    running = sorted(t for t, r in results.items() if r.get("status") == "running")
    done = sum(1 for r in results.values() if r.get("status") == "done")
    failed = sum(1 for r in results.values()
                 if r.get("status") not in ("done", "running", "queued", "pending"))
    return {"total": len(results), "done": done, "running": running,
            "queued": len(results) - done - len(running) - failed, "failed": failed}


#: 一次运行留下的可回看版本上限：再长的历史对「今天这票怎么看」没有增量，
#: 而决策正文每条上万字，无限堆积只会让状态文件打不开。
MAX_VERSIONS = 20


def _version_entry(row: dict, index: int, origin: str | None = None) -> dict:
    """The part of a finished row a reader needs to compare two runs."""
    return {
        "version": index,
        "origin": origin or row.get("origin") or "scheduled",
        "slot": row.get("slot") or DEFAULT_SLOT,
        "at": (row.get("finished_at") or row.get("started_at")
               or datetime.now().isoformat(timespec="seconds")),
        "rating": row.get("rating"),
        "target_price": row.get("target_price"),
        "target_basis": row.get("target_basis"),
        "confidence": row.get("confidence"),
        "decision": row.get("decision") or "",
        "validation": row.get("validation"),
        "elapsed_sec": row.get("elapsed_sec"),
        "report_dir": row.get("report_dir") or "",
    }


def row_versions(row: dict) -> list[dict]:
    """Every verdict this ticker has in this slot, oldest first.

    Files written before sessions and versions existed have no array; a done
    row is its own v1, so the page can show a version list for them too
    instead of an empty panel next to a filled-in rating.
    """
    versions = row.get("versions")
    if isinstance(versions, list) and versions:
        return [v for v in versions if isinstance(v, dict)]
    if row.get("status") == "done" and row.get("rating"):
        return [_version_entry({**row, "version": 1}, 1,
                               row.get("origin") or "scheduled")]
    return []


def _ensure_versioned(row: dict) -> dict:
    """Make sure the verdict currently on the row is recorded as a version.

    Called right before a row is overwritten: the answer that is about to be
    replaced has to enter the history first, or "what did it say before I
    asked again" gets lost exactly when someone asks.
    """
    if row.get("status") != "done" or not row.get("rating"):
        return row
    versions = list(row.get("versions") or [])
    last = versions[-1] if versions else None
    current_at = row.get("finished_at") or row.get("started_at")
    already = (last is not None
               and last.get("at") == current_at
               and last.get("rating") == row.get("rating")
               and last.get("target_price") == row.get("target_price"))
    if already:
        return row
    versions.append(_version_entry(row, len(versions) + 1))
    row["versions"] = versions[-MAX_VERSIONS:]
    return row


def record_version(row: dict, *, origin: str, slot: str) -> dict:
    """Append the verdict this run just produced as the newest version."""
    if row.get("status") != "done" or not row.get("rating"):
        return row
    row.setdefault("slot", slot)
    versions = list(row.get("versions") or [])
    entry = _version_entry({**row, "slot": slot}, len(versions) + 1, origin)
    versions.append(entry)
    row["versions"] = versions[-MAX_VERSIONS:]
    row["version"] = entry["version"]
    row["origin"] = origin
    return row


def run_batch(picks: list[dict], trade_date: str, analysts: list[str],
              concurrency: int, timeout_min: int, resume: bool,
              force: bool = False,
              total_timeout_min: int = DEFAULT_TOTAL_TIMEOUT_MIN,
              code: str = DEFAULT_HORIZON,
              slot: str = DEFAULT_SLOT,
              origin: str = "scheduled",
              broken: list[dict] | None = None,
              fresh: bool = False) -> dict[str, dict]:
    """并发调度子进程；超时强杀只影响本只，不牵连同批其它标的。

    时间预算分两层（原实现只有一个共享死线，队尾标的必被误杀）：
    - 单只 timeout_min：从该只**自己的启动时刻**起算；
    - 整批 total_timeout_min：整批墙钟上限，到点后不再启动新标的。

    整批共用一个 ``code``（交易周期）：同一批里不同标的必须回答同一个问题，
    否则表里的评级彼此不可比。换周期就换一批、换一个文件。

    ``slot`` 是场次（盘前/盘后）：两场各写各的文件，第二场不会覆盖第一场，
    「一场一个结论」也由此成立。``origin`` 只用于版本标注（scheduled/manual）。
    """
    STATE.mkdir(parents=True, exist_ok=True)
    results_path = decisions_path(trade_date, code, slot)
    results: dict[str, dict] = {}
    # Read through the resolver, write to the slot file. History is loaded
    # **unconditionally** (2026-11-12 fix): --refresh used to start from an
    # empty page unless --resume was also passed, so the previous verdicts
    # never entered `versions` and a manual re-run silently *replaced* v1
    # instead of appending v2. `resume` now only decides whether done rows are
    # skipped, never whether their history survives.
    read_path = resolve_decisions_path(trade_date, code, slot)
    if read_path.exists():
        try:
            results = json.loads(read_path.read_text(encoding="utf-8")).get("results", {})
        except ValueError:
            results = {}

    def save() -> None:
        payload = {
            "date": trade_date,
            "horizon": code,
            "slot": slot,
            "data_through": data_through(trade_date, slot),
            "generated_at": datetime.now().isoformat(timespec="seconds"),
            "analysts": analysts,
            "progress": _progress(results),
            "results": results,
        }
        # 原子写：驾驶舱在轮询这个文件，子进程也要读它（上一次的评级）。直接
        # write_text 会先截断再写，读到半截 JSON 的一方只能当「没有数据」——
        # 2026-11-11 的「上一轮锚定」就是这么丢的。
        tmp = results_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, results_path)

    # 一次 session 一个结论（2026-11-11）。
    #
    # 同一天、同一档位、同一份数据，5 只里 2 只在一小时后从 Underweight 变
    # Overweight；把上一轮评级写进提示词、把温度钉到 0 之后，同样的两只会从
    # Overweight 变成 Underweight 和 Hold。问题不在措辞——这一条链路上任何
    # 一个环节重新采样，结论都可能挪一档，而挪过 Hold 就是把建议翻了面。
    #
    # 所以重跑不改写结论：已完成的行保持原判，重跑只用来补失败的、补没跑的。
    # 真要改写今天的结论，必须显式 --refresh —— 那一刻它是一次新的决策，不是
    # 一次刷新，校验层会把「同数据翻向」标出来给人看。
    skipped: list[str] = []
    pending = []
    for pick in picks:
        row = results.get(pick["ticker"], {})
        decided = row.get("status") == "done" and row.get("rating")
        if resume and decided and not force:
            skipped.append(pick["ticker"])
            continue
        pending.append(pick)
    if skipped:
        print(f"[batch] 保持原判 {len(skipped)} 只（同一天同一档位同一场次已有结论）："
              f"{', '.join(skipped)}")
        print("[batch] 要再算一版请加 --refresh：它会作为新版本追加（旧版保留），"
              "「同数据翻向」会被校验标出")
    # 无行情标的如实入档（2026-11-20 用户需求）：被数据源挡在门外的标的也要
    # 在 decisions 里留一行 skipped_no_quote + 具体原因，页面才能把「数据坏了」
    # 和「还没轮到」区分开。已有结论的行不降级——结论是同场次真跑出来的。
    for item in (broken or []):
        row = results.get(item["ticker"])
        if row and row.get("status") == "done" and row.get("rating"):
            continue
        results[item["ticker"]] = {
            "ticker": item["ticker"],
            "status": "skipped_no_quote",
            "asset_class": item.get("asset_class", "equity"),
            "reasons": [],
            "error": str(item["snapshot"].get("error") or "无行情数据"),
            "snapshot": _snapshot_fields(item.get("snapshot")),
        }
    for done in picks:
        if done["ticker"] not in results:
            results[done["ticker"]] = {"ticker": done["ticker"], "status": "queued",
                                       "asset_class": done.get("asset_class", "equity"),
                                       "reasons": done["reasons"],
                                       "snapshot": _snapshot_fields(done.get("snapshot"))}
        elif results[done["ticker"]].get("status") == "skipped_no_quote":
            # 上一次无行情、这一次拿到了：恢复成待跑，skipped 标记翻篇。
            results[done["ticker"]]["status"] = "queued"
            results[done["ticker"]]["snapshot"] = _snapshot_fields(done.get("snapshot"))
        elif force or not results[done["ticker"]].get("snapshot"):
            # force = 重新生成：选股时的行情快照一并刷新为「当前时刻」，
            # 与本次重跑的分析数据保持同一时间口径。
            results[done["ticker"]]["snapshot"] = _snapshot_fields(done.get("snapshot"))
        results[done["ticker"]].setdefault("asset_class", done.get("asset_class", "equity"))
    save()

    # 指数期货整批取一次（2026-11-12）。它回答的是「开盘前整个市场在涨还是
    # 在跌」，与标的无关——22 只各取一遍既是 88 次请求，也会让同一份报告的
    # 不同标的看到不同时刻的期货价。取一次、落盘、子进程读同一个文件。
    tape = fetch_market_tape(trade_date, slot)
    os.environ["TA_MARKET_TAPE"] = str(market_tape_path(trade_date, slot))
    # 方案 2 (2026-11-30): 宏观指标是「整批一份」的历史序列，参数里没有 ticker。
    # 目录按 date+slot 分家，天然隔离盘前/盘后与不同日期；开关仍由 TA_TOOL_CACHE
    # 控制（默认关），目录存在本身不代表启用。子进程经 spawn 继承这两个 env。
    tool_cache_dir = STATE / "tool_cache" / trade_date / slot
    tool_cache_dir.mkdir(parents=True, exist_ok=True)
    os.environ["TA_TOOL_CACHE_DIR"] = str(tool_cache_dir)
    print(f"[batch] 宏观工具缓存目录 {tool_cache_dir}（"
          f"TA_TOOL_CACHE={'开' if os.environ.get('TA_TOOL_CACHE') == '1' else '关'}）")
    if tape.get("status") == "ok":
        moved = "；".join(f"{r['symbol']} {r['change_pct']:+.2f}%"
                          for r in tape["rows"] if r.get("status") == "ok")
        print(f"[batch] 指数期货：{moved}")
    else:
        print(f"[batch] 指数期货未取全（{tape.get('status')}）："
              "报告会照实标未取得，不用替代数据")

    ctx = mp.get_context("spawn")
    running: list[tuple[str, mp.Process, float]] = []
    # Keep the whole pick, not just the ticker: the child needs its asset class
    # to choose the crypto pipeline, and the queue is the only thing that knows.
    queue = [{"ticker": p["ticker"], "asset_class": p.get("asset_class", "equity")}
             for p in pending]
    total = len(queue)
    batch_deadline = time.time() + total_timeout_min * 60
    print(f"[batch] 待跑 {total} 只，并发 {concurrency}，"
          f"单只上限 {timeout_min} 分钟（各自起跑计时），"
          f"整批上限 {total_timeout_min} 分钟")

    def mark_timeout(ticker: str, started: float | None, reason: str) -> None:
        results[ticker] = {**results.get(ticker, {"ticker": ticker}),
                           "status": "timeout",
                           "elapsed_sec": (round(time.time() - started, 1)
                                           if started is not None else 0.0),
                           "error": reason}

    while queue or running:
        while queue and len(running) < concurrency and time.time() <= batch_deadline:
            job = queue.pop(0)
            ticker = job["ticker"]
            asset_type = "crypto" if job.get("asset_class") == "crypto" else "stock"
            out_path = str(_run_file(trade_date, code, ticker, slot))
            # 先写 running 再 spawn：就算子进程秒崩，页面也能看到「分析中」，
            # 而不是永远排队。写成纯函数赋值，避免和 save() 的快照竞争。
            # 覆盖前先把「即将被替换的这一版」入册：老结论不能因为重跑就消失。
            results[ticker] = {**_ensure_versioned(results.get(ticker, {"ticker": ticker})),
                               "status": "running",
                               "slot": slot,
                               "started_at": datetime.now().isoformat(timespec="seconds")}
            save()
            proc = ctx.Process(target=_run_one,
                               args=(ticker, trade_date, analysts, out_path, asset_type,
                                     code, slot, fresh),
                               daemon=False)
            proc.start()
            running.append((ticker, proc, time.time()))
            print(f"[batch] 启动 {ticker}" + (" (crypto)" if asset_type == "crypto" else ""))

        if not running:
            # 队列非空却没在跑，只可能是整批预算已耗尽：剩下的不再启动。
            if queue:
                for job in queue:
                    mark_timeout(job["ticker"], None,
                                 f"整批超过 {total_timeout_min} 分钟总预算，未开始执行")
                    print(f"[batch] 总预算耗尽，未启动 {job['ticker']}")
                queue.clear()
                save()
            continue

        time.sleep(5)
        for entry in list(running):
            ticker, proc, started = entry
            finished = not proc.is_alive()
            timeout_why = _kill_reason(started, time.time(), timeout_min,
                                       batch_deadline, total_timeout_min)
            if finished:
                proc.join()
                merged = _validate(
                    _load_child_result(ticker, trade_date, results[ticker], code, slot), code)
                merged["finished_at"] = datetime.now().isoformat(timespec="seconds")
                # 这一版就是新的当前结论；旧版已在启动前入册，这里追加新的一版。
                results[ticker] = record_version(merged, origin=origin, slot=slot)
                running.remove(entry)
                print(f"[batch] 完成 {ticker} -> {results[ticker].get('status')}"
                      f" {results[ticker].get('rating') or ''}"
                      f" (v{results[ticker].get('version')})")
                save()
            elif timeout_why:
                proc.terminate()
                proc.join(timeout=15)
                if proc.is_alive():
                    proc.kill()
                mark_timeout(ticker, started, timeout_why)
                running.remove(entry)
                print(f"[batch] 超时强杀 {ticker}"
                      f"（{results[ticker]['elapsed_sec'] / 60:.1f} 分钟）：{timeout_why}")
                save()

    save()
    _archive_batch(results_path, trade_date, code, slot)
    return results


def _archive_batch(results_path: Path, trade_date: str, code: str,
                   slot: str = DEFAULT_SLOT) -> None:
    """留一份这一批的定版副本（2026-11-11）。

    同一天重跑会覆盖 decisions 文件，于是「一小时前那只到底是 UW 还是 OW」
    事后无从查证。评级稳定性只能在多轮对比里看出来，那就要有东西可比。
    场次进文件名：盘前与盘后是两批，同名会互相顶掉。
    """
    try:
        target_dir = STATE / "runs"
        target_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%H%M%S")
        (target_dir / f"{trade_date}-{code}-{slot}-{stamp}.json").write_bytes(
            results_path.read_bytes())
    except OSError as exc:                      # 归档失败不许影响结论
        print(f"[batch] 归档失败（不影响结果）：{exc}")


def _kill_reason(started: float, now: float, timeout_min: int,
                 batch_deadline: float, total_timeout_min: int) -> str | None:
    """该杀还是继续跑。None = 继续；否则返回写进 error 的原因。

    单只计时用「该只自己的启动时刻」，与整批何时开跑无关——排在队尾的标的
    不该为前面标的的耗时买单。整批上限是独立的第二道闸。
    """
    elapsed_min = (now - started) / 60
    if elapsed_min > timeout_min:
        return (f"单只运行超过 {timeout_min} 分钟未完成"
                f"（本次已跑 {elapsed_min:.1f} 分钟）")
    if now > batch_deadline:
        return (f"整批超过 {total_timeout_min} 分钟总预算，"
                f"该只已跑 {elapsed_min:.1f} 分钟被中断")
    return None


def _load_child_result(ticker: str, trade_date: str, base: dict,
                       code: str = DEFAULT_HORIZON,
                       slot: str = DEFAULT_SLOT) -> dict:
    path = _run_file(trade_date, code, ticker, slot)
    if not path.exists():
        return {**base, "status": "failed", "error": "子进程未产出结果文件（可能崩溃）"}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        return {**base, "status": "failed", "error": "结果文件损坏"}
    finally:
        try:
            path.unlink()
        except OSError:
            pass
    merged = {**base, **payload}
    merged["reasons"] = base.get("reasons", [])
    if merged.get("status") != "done":
        # 失败的一行不许继承上一轮的校验结论：那份 verdict 描述的是已经不存在的
        # 决策，留在行里会让驾驶舱对一行「没跑成」的标的亮红点。
        merged.pop("validation", None)
        merged.pop("target_basis", None)
        merged = _keep_previous_verdict(merged, base)
    return merged


def _keep_previous_verdict(row: dict, base: dict) -> dict:
    """A failed re-run must not blank out the analysis it failed to replace.

    2026-11-12：手动重跑随时可能撞上上游 400。此时页面上如果只剩「失败」，
    读者手上那份可用的结论就被一次失败的尝试抹掉了。做法：状态照实写 failed，
    评级/目标价/正文退回上一版，并标明「本次重跑失败，显示 vN」。
    """
    versions = base.get("versions") or []
    last = versions[-1] if versions else None
    if not last or not last.get("rating"):
        return row
    for field in ("rating", "target_price", "target_basis", "confidence",
                  "decision", "validation"):
        row[field] = last.get(field)
    row["kept_version"] = last.get("version")
    row["kept_from"] = last.get("at")
    row["version"] = last.get("version")
    return row


# ------------------------------------------------------------------ 日报

def _previous_rating(ticker: str, trade_date: str, code: str,
                     slot: str = DEFAULT_SLOT) -> str | None:
    """The last rating for this ticker, on this horizon and session, before ``trade_date``.

    Comparing across horizons would read a change of question as a change of
    view: a swing run and a long-term run can legitimately disagree on the same
    day, and neither is "the previous call" for the other. Same for sessions —
    the pre-open plan and the close review answer different questions, so a
    pre run is compared with the last pre run. Rows written before either
    distinction existed carry no label and count for the default horizon's
    close slot, which is what those runs were closest to.
    """
    path = STATE / "history.jsonl"
    if not path.exists():
        return None
    prev = None
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        row_code = row.get("horizon") or DEFAULT_HORIZON
        row_slot = row.get("slot") or DEFAULT_SLOT
        if (row.get("ticker") == ticker and row_code == code and row_slot == slot
                and row.get("date", "") < trade_date):
            prev = row.get("rating")
    return prev


def _key_points(text: str, limit: int = 3) -> list[str]:
    """从决策文本里抽最多 ``limit`` 条可读理由，跳过字段名和空行。

    模型输出是 markdown 的 ``**Rating**: ...`` 形式，直接按行取会把字段名
    当成正文（首版就踩了），所以先去粗体、再去字段名前缀、按句号截断。
    """
    clean = (text or "").replace("**", "")
    points: list[str] = []
    field_prefix = re.compile(
        r"^(Rating|Confidence|Action|Holding|Reasoning|Price Target|Target|"
        r"Time Horizon|Horizon|Risk|Executive Summary|Investment Thesis|"
        r"最终评级|核心理由|执行摘要|投资论点)"
        r"\s*[:：]\s*")
    for raw in clean.splitlines():
        line = field_prefix.sub("", raw.strip().lstrip("-•*# >").strip())
        if len(line) < 20 or line.startswith("|"):
            continue
        snippet = ""
        for sentence in re.split(r"(?<=[。！？])", line):
            snippet += sentence.strip()
            if len(snippet) >= 60:
                break
        snippet = snippet[:140]
        if snippet and snippet not in points:
            points.append(snippet)
        if len(points) >= limit:
            break
    return points


def _at_hm(value: str | None) -> str:
    """``2026-11-12T06:47:03`` → ``06:47`` (nothing invented when absent)."""
    if not isinstance(value, str) or "T" not in value:
        return "时间未记"
    return value.split("T", 1)[1][:5]


def _version_cell(row: dict) -> str:
    """``v3 手动`` — which run produced the numbers in this row."""
    versions = row_versions(row)
    if not versions:
        return "—"
    last = versions[-1]
    text = f"v{row.get('version') or last.get('version')}"
    if last.get("origin") == "manual":
        text += " 手动"
    if row.get("kept_version"):
        text += "（重跑失败，沿用）"
    return text


def _extended_note(row: dict) -> str | None:
    """One line about the extended-session tape this run used or could not get."""
    snap = row.get("extended_session")
    if not isinstance(snap, dict):
        return None
    slot_label = SLOT_LABELS.get(str(snap.get("slot")), "盘前")
    if snap.get("status") == "na":
        return f"{slot_label}快照：不适用（{snap.get('reason') or '该标的无扩展时段'}）"
    if snap.get("status") != "ok":
        return (f"{slot_label}快照：**未取得**（{snap.get('error') or '数据源未返回'}）"
                "——本次不含扩展时段成交信息，未用前收盘替代")
    price = snap.get("price")
    change = snap.get("change_pct")
    text = f"{slot_label}快照：{price:.2f}" if isinstance(price, (int, float)) else f"{slot_label}快照："
    if isinstance(change, (int, float)):
        text += f"（{change:+.2f}%）"
    if snap.get("as_of"):
        text += f"，截至 {snap['as_of']}"
    return text


def write_report(trade_date: str, results: dict[str, dict], analysts: list[str],
                 code: str = DEFAULT_HORIZON, slot: str = DEFAULT_SLOT) -> Path:
    WORKSPACE.mkdir(parents=True, exist_ok=True)
    rows = sorted(results.values(), key=lambda r: r["ticker"])
    # 重跑失败的行只要还有上一版可退，就照样进表：把一份能用的结论藏起来，
    # 比显示「本次失败」更糟。状态与原因在「未完成」里照实写。
    done = [r for r in rows if r.get("status") == "done" or r.get("kept_version")]
    shown = {r["ticker"] for r in done}
    failed = [r for r in rows if r["ticker"] not in shown]

    label = horizon.get(code)
    slot_label = SLOT_LABELS.get(slot, slot)
    # The band is a magnitude with a direction: a Sell for this horizon targets
    # 8%-25% BELOW spot. Printing only "+8% to +25%" made every bearish row look
    # out of range against the header the reader was comparing it to.
    band = (f"看涨 {label.target_text} / 看跌 "
            f"−{label.target_hi * 100:.0f}%~−{label.target_lo * 100:.0f}%")
    # 两个日期必须都写出来：盘前场的数据截止在前一交易日，而它回答的是
    # 当天开盘。只写一个日期，读者会把「昨晚的复述」当成「今早的判断」。
    through = data_through(trade_date, slot)
    if slot == "pre":
        cuts = f"适用 {trade_date} 开盘（美东）；美股行情截止 {through} 收盘（美东）"
    else:
        cuts = f"数据截止 {trade_date} 收盘（美东）"
    # 全批运行 meta（D-C，2026-12-01）：从落盘的每只结果聚合，--report-only
    # 重出日报时同样可得。reasoning 逐次值不在决策行里，如实注明口径。
    def _sum(field):
        vals = [r.get(field) for r in done if isinstance(r.get(field), (int, float))]
        return sum(vals) if vals else None
    total_ltm = [r for r in done if isinstance(r.get("llm_calls"), (int, float))]
    total_tin = _sum("tokens_in")
    total_tout = _sum("tokens_out")
    total_elapsed = _sum("elapsed_sec")
    total_reason = _sum("reasoning_tokens")
    meta_bits = [f"LLM {sum(int(r['llm_calls']) for r in total_ltm)} 次"] if total_ltm else []
    if total_tin is not None or total_tout is not None:
        meta_bits.append(f"token {int(total_tin or 0)} 入 / {int(total_tout or 0)} 出")
    if total_reason is not None and total_reason > 0:
        meta_bits.append(f"reasoning ≈{int(total_reason)}")
    if total_elapsed is not None:
        meta_bits.append(f"整批耗时 {total_elapsed / 60:.1f} min（各只累计）")
    _effort = os.environ.get("TRADINGAGENTS_ARK_REASONING_EFFORT", "").strip().lower()
    if _effort:
        meta_bits.append(f"think effort {_effort}")
    meta_line = ("运行统计：" + " · ".join(meta_bits)) if meta_bits else ""
    lines = [f"# 每日分析日报 · {trade_date} · {label.label_zh}（{label.hold_zh}）"
             f" · {slot_label}", "",
             f"生成时间：{datetime.now().strftime('%Y-%m-%d %H:%M')}　"
             f"场次：{slot_label}　{cuts}　"
             f"周期：{label.label_zh}　估值/共识目标幅度：{band}"
             f"（结构性目标按图上的结构位，可落在该区间之外）　"
             f"阵容：{'+'.join(analysts)}　完成 {len(done)} / {len(rows)}", ""]
    if meta_line:
        lines += [meta_line, ""]

    # 数据完整性条目（2026-11-11 用户核心原则）：日报开头逐项列出每个标的的
    # 依赖数据是否正常；不完整的标的其价格类结论一律视为无效，不得用替代数据。
    integrity_map = {r["ticker"]: r.get("data_integrity") for r in rows}
    incomplete = [r["ticker"] for r in done
                  if r.get("data_integrity") and not r["data_integrity"].get("complete")]
    lines += ["## 数据完整性", ""]
    if not any(integrity_map.values()):
        lines += ["- 本批运行无取数轨迹可核对：按数据完整性原则，全部结论视为未经数据校验。", ""]
    else:
        if incomplete:
            lines += [f"- **数据不完整标的：{('、'.join(incomplete))}**——"
                      "这些标的的价格类结论（入场价/止损价/目标价）无效，详见各标的条目。", ""]
        else:
            # Twenty-two green rows tell the reader nothing new; the absence of
            # a table IS the good news. Only untraced rows still need naming.
            lines += ["- 全部已完成标的的依赖数据完整（行情、技术指标、新闻、宏观、"
                      "基本面、日历、政治均正常；情绪与预测市场为可选域，缺失不影响价格结论）。", ""]
        untraced = [r["ticker"] for r in done if not r.get("data_integrity")]
        if incomplete or untraced:
            lines += ["| 标的 | 数据完整性 | 失败/缺失项 |", "|---|---|---|"]
        for row in done:
            integrity = row.get("data_integrity")
            if not integrity:
                lines.append(f"| {row['ticker']} | 无轨迹 | 未经数据校验 |")
                continue
            if integrity.get("complete"):
                if not (incomplete or untraced):
                    continue
                lines.append(f"| {row['ticker']} | 完整 | — |")
            else:
                from tradingagents.dataflows.data_integrity import (
                    CATEGORY_LABELS,
                    STATUS_LABELS,
                )

                bad = "、".join(
                    f"{CATEGORY_LABELS.get(c, c)}{STATUS_LABELS.get((integrity.get('categories') or {}).get(c, {}).get('status'), '')}"
                    for c in integrity.get("missing") or [])
                lines.append(f"| {row['ticker']} | **不完整** | {bad} |")
        if incomplete or untraced:
            lines.append("")

    # 扩展时段（盘前/盘后）快照也是这一场的依赖数据。它不参与指标计算，所以
    # 缺了不改结论；但「有没有取到」必须在开头说清——只在各标的条目里留一句
    # 等于没写，读者翻不到。
    snapshots = [(r["ticker"], r.get("extended_session")) for r in done]
    if snapshots:
        snap_ok = [t for t, snap in snapshots
                   if isinstance(snap, dict) and snap.get("status") == "ok"]
        snap_na = [t for t, snap in snapshots
                   if isinstance(snap, dict) and snap.get("status") == "na"]
        snap_bad = [t for t, snap in snapshots
                    if not isinstance(snap, dict) or snap.get("status") not in ("ok", "na")]
        parts = [f"取得 {len(snap_ok)} 只"]
        if snap_na:
            parts.append(f"不适用 {len(snap_na)} 只（{'、'.join(snap_na)}）")
        if snap_bad:
            parts.append(f"**未取得 {len(snap_bad)} 只（{'、'.join(snap_bad)}）**"
                         "——这些标的的扩展时段价位缺口已在下文标明，未用前收盘替代")
        lines += [f"- {slot_label}快照：{'；'.join(parts)}。"
                  "快照只作入场参考，技术指标与均线仍以日线收盘为准。", ""]

    # 指数期货是市场级依赖数据（2026-11-12）：它不改任何一只的结论，但盘前
    # 那张「今天为什么普跌」的图，读者第一眼要能对上。取不到就照实写未取得。
    tape = read_market_tape(trade_date, slot)
    if isinstance(tape, dict) and tape.get("rows"):
        ok_rows = [r for r in tape["rows"] if r.get("status") == "ok"]
        if ok_rows:
            moved = "；".join(f"{r['symbol']} {r['price']:.2f}（{r['change_pct']:+.2f}%）"
                              for r in ok_rows if isinstance(r.get("change_pct"), (int, float)))
            missing = [r["symbol"] for r in tape["rows"] if r.get("status") != "ok"]
            note = ""
            if missing:
                note = f"　**未取得：{'、'.join(missing)}**（未用昨结算价替代）"
            lines += [f"- 指数期货（整批取一次，同一时刻）：{moved}。{note}".rstrip(), ""]
        else:
            lines += ["- 指数期货：**未取得**（四个合约全部失败），"
                      "本场不含期货读数，未用任何替代数据推断开盘方向。", ""]

    lines += ["## 决策表", "",
             "| 标的 | 评级 | 数据 | 目标价（依据） | 信心 | 版本 | 与上次差异 | 触发原因 |",
             "|---|---|---|---|---|---|---|---|"]
    for row in done:
        prev = _previous_rating(row["ticker"], trade_date, code, slot)
        diff = "首次" if prev is None else ("无变化" if prev == row.get("rating")
                                           else f"{prev} → {row.get('rating')}")
        # 同一 session 重跑出来的反向评级必须写在表里：这是读者判断「这一票
        # 能不能信」的第一条线索，藏在 flags 里等于没说。
        if any(str(flag).startswith("rating_flipped_on_rerun")
               for flag in (row.get("validation") or {}).get("flags") or []):
            prior = row.get("prior_rating")
            diff = f"{diff} · ⚠ 同数据重跑由 {prior} 翻向"
        # 以决策原文重新解析为准：旧结果里的目标价可能是旧正则抓错的共识价
        integrity = row.get("data_integrity")
        if integrity and not integrity.get("complete"):
            data_cell = "不完整"
            # 数据不完整的行不得展示由替代方式得出的目标价
            target = None
            basis_note = ""
        else:
            data_cell = "正常"
            target = parse_target_price(row.get("decision") or "") or row.get("target_price")
            basis_note = _BASIS_ZH.get(
                row.get("target_basis") or parse_target_basis(row.get("decision") or "") or "", "")
        confidence = row.get("confidence")
        if confidence is None:
            confidence = parse_confidence(row.get("decision") or "")
        if isinstance(target, (int, float)):
            # 空间窄于本档下沿的目标价照常显示，但把「撑不满持有期」写在
            # 同一格里：读者不该自己去比幅度带才知道这件事。
            space = (row.get("validation") or {}).get("space") or {}
            space_note = f"空间 {space['pct']:g}%" if "pct" in space else ""
            notes = [n for n in (basis_note, space_note) if n]
            price_cell = f"{target:g}" + (f"（{'，'.join(notes)}）" if notes else "")
        else:
            price_cell = "—"
        lines.append("| {t} | {r} | {dc} | {p} | {c} | {v} | {d} | {w} |".format(
            t=row["ticker"], r=row.get("rating") or "REVIEW", dc=data_cell,
            p=price_cell,
            c=f"{confidence:.2f}" if isinstance(confidence, (int, float)) else "—",
            v=_version_cell(row), d=diff,
            w="；".join(row.get("reasons") or []) or "—"))

    # 版本记录（2026-11-12）：同一场次里重跑不再覆盖，旧结论留在这里。
    # 只列真正重跑过的行——一版到底的行写出来只是重复表格。
    multi = [r for r in done if len(row_versions(r)) > 1]
    if multi:
        lines += ["", "## 版本记录（同场次重跑）", "",
                  "表里显示最新版；旧版保留可回溯，不因重跑消失。", ""]
        for row in multi:
            trail = " → ".join(
                f"v{v.get('version')} {_at_hm(v.get('at'))} "
                f"{'手动' if v.get('origin') == 'manual' else '定时'} "
                f"{v.get('rating') or 'REVIEW'} "
                f"{v.get('target_price') if isinstance(v.get('target_price'), (int, float)) else '—'}"
                for v in row_versions(row))
            lines.append(f"- **{row['ticker']}**：{trail}")
        lines.append("")

    lines += ["", "## 逐个说明", ""]
    for row in done:
        lines.append(f"### {row['ticker']}　{row.get('rating') or 'REVIEW'}")
        lines.append("")
        integrity = row.get("data_integrity")
        if integrity and not integrity.get("complete"):
            from tradingagents.dataflows.data_integrity import markdown as integrity_markdown

            lines.append("> **数据不完整**：本标的的部分依赖数据未能取得，"
                         "缺失项不参与结论，禁止以替代数据/替代方式补齐。")
            lines.append("")
            lines.append(integrity_markdown(integrity).strip())
            lines.append("")
        space = (row.get("validation") or {}).get("space")
        if space:
            label = horizon.get(code).label_zh
            lines.append(
                f"> **空间窄于本档**：目标价距现价 {space['pct']:g}%，窄于{label}"
                f"档下沿 {space['band_lo']:g}%。这段空间撑不满一个完整持有期，"
                "按短线兑现；同时请核对正文——若同一个价位也被写成止损/防线/"
                "失效位，那它就不是目标。")
            lines.append("")
        extended = _extended_note(row)
        if extended:
            lines.append(f"> {extended}")
            lines.append("")
        if row.get("kept_version"):
            lines.append(f"> **本次重跑失败**：显示的是 v{row['kept_version']}"
                         f"（{_at_hm(row.get('kept_from'))}）的结论，原因见文末「未完成」。")
            lines.append("")
        for point in _key_points(row.get("decision") or row.get("investment_plan") or ""):
            lines.append(f"- {point}")
        stats = (f"　耗时 {row.get('elapsed_sec', 0) / 60:.1f} 分钟 · "
                 f"LLM {row.get('llm_calls', 0)} 次 · "
                 f"token {row.get('tokens_in', 0)}/{row.get('tokens_out', 0)}")
        lines.append(stats)
        if row.get("report_dir"):
            lines.append(f"　完整报告：{row['report_dir']}")
        if row.get("memory_note"):
            lines.append(f"　数据缺口：{row['memory_note']}")
        lines.append("")

    if failed:
        lines += ["## 未完成", "", "| 标的 | 状态 | 原因 |", "|---|---|---|"]
        for row in failed:
            lines.append(f"| {row['ticker']} | {row.get('status')} | "
                         f"{(row.get('error') or '')[:80]} |")
        lines.append("")

    lines += ["---", "",
              "数据来源：腾讯/新浪行情（sidecar）、nasdaq 扩展时段快照、SEC EDGAR 财报、"
              "东财新闻；评级与目标价由 TradingAgents 多智能体流水线生成，"
              "仅供研究，不构成投资建议。"]
    path = report_path(trade_date, code, slot)
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def append_history(trade_date: str, results: dict[str, dict],
                   replace_tickers: set[str] | None = None,
                   code: str = DEFAULT_HORIZON,
                   slot: str = DEFAULT_SLOT) -> None:
    """把当天 done 标的追加进 history；(date, ticker, horizon, slot) 去重。

    replace_tickers：重新生成（--force）时传入被重跑的标的——它们的旧
    记录会被移除后重写，保证 history 与 decisions 里的最新一次分析一致，
    而不是留着一个过时的早上版本。

    周期与场次都是键的一部分：同一天同一只标的的波段结论与长线结论、
    盘前计划与盘后复盘，是四条独立记录。少一维就会把后跑的那条当成
    "重复"丢掉，复盘从此少一半样本。
    """
    STATE.mkdir(parents=True, exist_ok=True)
    path = STATE / "history.jsonl"
    replace = replace_tickers or set()
    existing = set()
    kept: list[str] = []
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            key = (row.get("date"), row.get("ticker"),
                   row.get("horizon") or DEFAULT_HORIZON,
                   row.get("slot") or DEFAULT_SLOT)
            if key in existing:
                continue
            existing.add(key)
            if (row.get("date") == trade_date and row.get("ticker") in replace
                    and (row.get("horizon") or DEFAULT_HORIZON) == code
                    and (row.get("slot") or DEFAULT_SLOT) == slot):
                # 被重跑标的的当日旧记录：移除行 + 从去重集合里撤销，
                # 这样下面追加新记录时不会被这个 key 拦下。
                existing.discard(key)
                continue
            kept.append(line)
    if replace:
        tmp = path.with_suffix(".tmp")
        tmp.write_text("".join(f"{line}\n" for line in kept), encoding="utf-8")
        tmp.replace(path)
    with path.open("a", encoding="utf-8") as fh:
        for row in results.values():
            if (row.get("status") != "done"
                    or (trade_date, row["ticker"], code, slot) in existing):
                continue
            fh.write(json.dumps({
                "date": trade_date, "ticker": row["ticker"], "horizon": code,
                "slot": slot, "version": row.get("version"),
                "origin": row.get("origin") or "scheduled",
                "rating": row.get("rating"), "target_price": row.get("target_price"),
                "confidence": row.get("confidence"),
                "validation_passed": (row.get("validation") or {}).get("passed"),
                "ts": datetime.now().isoformat(timespec="seconds"),
            }, ensure_ascii=False) + "\n")


def git_commit(path: Path) -> None:
    """workspace 里留痕；失败只提示，不影响流程。"""
    try:
        rel = path.relative_to(WORKSPACE.parent)
        subprocess.run(["git", "add", str(rel)], cwd=WORKSPACE.parent,
                       check=True, capture_output=True, timeout=60)
        subprocess.run(["git", "commit", "-m", f"portfolio: daily analysis {path.stem}"],
                       cwd=WORKSPACE.parent, check=True, capture_output=True, timeout=60)
        print(f"[git] 已提交 {rel}")
    except Exception as exc:                              # noqa: BLE001
        print(f"[git] 跳过提交：{type(exc).__name__}")


def _now_et() -> datetime:
    """带时区的美东此刻；无 tzdata 时退回本机时钟（仅极老环境会走到）。"""
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo("America/New_York"))
    except Exception:                                     # noqa: BLE001
        return datetime.now()


def _et(now: datetime) -> datetime:
    """把任意时刻换算到美东。naive 输入按北京时间理解（跑批机器在东八区）。"""
    try:
        from zoneinfo import ZoneInfo
        if now.tzinfo is None:
            now = now.replace(tzinfo=ZoneInfo("Asia/Shanghai"))
        return now.astimezone(ZoneInfo("America/New_York"))
    except Exception:                                     # noqa: BLE001
        return now


def us_session_date_at(now: datetime) -> str:
    """us_session_date 的时间可注入版（测试用）。naive 输入按北京时间理解。"""
    now_et = _et(now)
    today = now_et.date()
    if now_et.hour < 16:                              # 当天尚未收盘
        today -= timedelta(days=1)
    while today.weekday() >= 5:                       # 5=周六 6=周日
        today -= timedelta(days=1)
    return today.isoformat()


def us_session_date() -> str:
    """最近一个已收盘的美股交易日（美东口径）——**盘后场**的报告日期。

    两条边界都在这里收口：北京时间早上跑批时美东还是前一天；美东当天
    16:00 收盘前跑批时，当天还没有收盘数据。周末一律回退到周五。
    注意 pre 场不用这个函数（见 report_date）：盘前服务的是「今天」的开盘。
    """
    return us_session_date_at(_now_et())


# ------------------------------------------------------------------ 入口

class _BatchLock:
    """跨进程批次锁：同机同一时刻只允许一个批次在写 my_tools/state。

    2026-11-12：调度时钟移交给 Windows 任务计划程序后，「任务计划触发的
    批次」与「页面手动 Run now」可能同时落地——内存里的互斥看不见别的
    进程。判活用文件 mtime 心跳（批次跑着就有人每 30s 碰它一次），不用
    os.kill 查 PID（Windows 上 os.kill(pid, 0) 是杀进程，不是探测）。
    撞锁不是报错而是**排队**：等前一批写完再跑，串行不丢弃；等满上限
    才放弃退出（exit 6），把「为什么没跑」写进日志而不是无声消失。
    """

    def __init__(self, path: Path, wait_min: int = 240, stale_sec: int = 120):
        self.path = path
        self.wait_min = wait_min
        self.stale_sec = stale_sec
        self._heartbeat: threading.Thread | None = None
        self._stop = threading.Event()

    def acquire(self) -> bool:
        deadline = time.time() + self.wait_min * 60
        while True:
            STATE.mkdir(parents=True, exist_ok=True)
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(fd, json.dumps({
                    "pid": os.getpid(),
                    "since": datetime.now().isoformat(timespec="seconds"),
                }, ensure_ascii=False).encode("utf-8"))
                os.close(fd)
                break
            except FileExistsError:
                age = time.time() - self.path.stat().st_mtime
                if age > self.stale_sec:            # 心跳停了：进程已死，接管
                    print(f"[lock] 前一批次心跳停止 {int(age)}s，视为已退出，接管锁")
                    try:
                        self.path.unlink()
                    except OSError:
                        pass
                    continue
                if time.time() > deadline:
                    print(f"[lock] 等待 {self.wait_min} 分钟仍未轮到（前一批还在写状态），"
                          f"放弃本次执行 exit=6。")
                    return False
                print(f"[queue] 另一批次正在跑（已等 {int((deadline - time.time()) / 60)} 分钟内"
                      f"剩余 {int((time.time() - deadline + self.wait_min * 60) / 60)} 分钟），"
                      f"排队中……")
                time.sleep(60)
        self._heartbeat = threading.Thread(target=self._touch, daemon=True)
        self._heartbeat.start()
        return True

    def _touch(self) -> None:
        while not self._stop.wait(30):
            try:
                self.path.touch()
            except OSError:
                pass

    def release(self) -> None:
        self._stop.set()
        try:
            self.path.unlink()
        except OSError:
            pass


def session_already_done(trade_date: str, code: str, slot: str,
                         expected: list[str] | None = None) -> int | None:
    """该场次当天是否已完整跑完；返回完成只数，未完成返回 None。

    2026-11-13 AtLogOn 补偿触发上线后，每次登录都会唤起两场任务：昨晚 20:30
    跑过的盘前、今早 06:30 跑过的盘后都必须在这里被拦下，否则每登录一次就
    烧一轮模型钱。``aborted_preflight`` 的文件里 results 为空——那正是要补跑
    的缺口，不能算完成。

    2026-12-24 修复：必须传入 ``expected``（本次应覆盖的标的集合）并逐一核对，
    不能只看 decisions 文件里已有的行 ``done == len(rows)``。之前先单跑一只
    BTC（文件里只有 1 行 done）后，整场批次误判「1 只全部完成」直接跳过，
    导致 25 只自选一只都没跑却退出码 0。
    """
    if not expected:
        return None
    path = decisions_path(trade_date, code, slot)
    if not path.exists():
        return None
    try:
        rows = json.loads(path.read_text(encoding="utf-8")).get("results", {})
    except (OSError, ValueError):
        return None
    if not rows:
        return None
    done = [
        t for t in expected
        if isinstance(rows.get(t), dict)
        and rows[t].get("status") == "done"
        and rows[t].get("rating")
    ]
    return len(done) if len(done) == len(expected) else None


def main() -> int:
    # Apply the manifest before the batch lock is created so STATE is already
    # the contract's state dir (otherwise the lock and the outputs diverge).
    _apply_manifest_from_argv(sys.argv[1:])
    lock = _BatchLock(STATE / "portfolio.lock")
    if not lock.acquire():
        return 6
    try:
        return _main_impl()
    finally:
        lock.release()


def _main_impl() -> int:
    global STATE, WORKSPACE, WATCHLIST
    defaults = load_schedule_defaults()
    parser = argparse.ArgumentParser(description="阶段1：持仓批量分析流水线")
    parser.add_argument("--date", default=None,
                        help="分析日期 YYYY-MM-DD；默认取最近一个已收盘的美股交易日")
    parser.add_argument("--profile", choices=("quick", "deep"), default=None,
                        help="快档 market+news / 全档 market+social+news+fundamentals；"
                             "缺省读 schedule.json（默认 deep）")
    parser.add_argument("--analysts", default=None,
                        help="直接指定分析师组合（覆盖 --profile），如 market,news")
    parser.add_argument("--horizon", choices=tuple(horizon.HORIZONS), default=None,
                        help="交易周期：ultrashort 超短 / swing 波段 / position 中线(默认) / "
                             "long 长线；缺省读 schedule.json。整批共用一个周期，"
                             "结果按周期分文件保存")
    parser.add_argument("--slot", choices=SLOTS, default=None,
                        help="场次：pre 盘前（用前一交易日收盘 + 盘前成交快照，"
                             "回答下一场开盘）/ post 盘后（当日收盘复盘，默认）。"
                             "两场各写各的决策文件与日报，互不覆盖")
    parser.add_argument("--scope", choices=("triggers", "all"), default=None,
                        help="triggers=今日触发(受 --limit 限制) / all=全部持仓；"
                             "缺省读 schedule.json（默认 all）")
    parser.add_argument("--limit", type=int, default=None,
                        help="每日最多分析几只（triggers 模式默认 6；all 模式不适用）")
    parser.add_argument("--only", default=None, help="手动指定标的，逗号分隔")
    parser.add_argument("--concurrency", type=int, default=None,
                        help="并发进程数；缺省读 schedule.json（默认 1=串行）")
    parser.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT_MIN,
                        help=f"单只超时分钟数（从该只自己启动时刻算），"
                             f"默认 {DEFAULT_TIMEOUT_MIN}")
    parser.add_argument("--total-timeout", type=int, default=DEFAULT_TOTAL_TIMEOUT_MIN,
                        help=f"整批墙钟上限分钟数，到点不再启动新标的，"
                             f"默认 {DEFAULT_TOTAL_TIMEOUT_MIN}")
    parser.add_argument("--filing-lookback", type=int, default=FILING_LOOKBACK_DAYS)
    parser.add_argument("--stale-days", type=int, default=STALE_DAYS)
    parser.add_argument("--dry-run", action="store_true", help="只筛选，不跑模型")
    parser.add_argument("--resume", action="store_true", help="跳过当天已完成标的")
    parser.add_argument("--fresh", action="store_true",
                        help="忽略并清掉该标的的旧 checkpoint，从头分析（仍写入新 checkpoint）")
    parser.add_argument("--force", "--refresh", dest="force", action="store_true",
                        help="改写今天已经完成的结论（同 session 重跑）。不加这个，"
                             "已完成的行一律保持原判：同一天同一档位只做一个决策，"
                             "重跑不能悄悄把建议翻面")
    parser.add_argument("--report-only", action="store_true", help="不跑分析，只重出日报")
    parser.add_argument("--no-commit", action="store_true", help="不 git commit")
    parser.add_argument("--manifest", default=None,
                        help="OpenAlice run manifest（显式数据契约）；传入后 watchlist/"
                             "档位/路径全部由它提供，不再读宿主数据文件")
    parser.add_argument("--state-dir", default=None,
                        help="覆盖 TA 自身状态目录（缺省用 manifest.paths.stateDir）")
    parser.add_argument("--workspace", default=None,
                        help="覆盖人读日报目录（缺省用 manifest.paths.workspace）")
    parser.add_argument("--watchlist", default=None,
                        help="独立运行时的 watchlist 文件；有 --manifest 时忽略")
    args = parser.parse_args()

    # Apply the contract before anything reads STATE/WORKSPACE/WATCHLIST.
    if args.manifest:
        if _MANIFEST is None:
            apply_manifest(args.manifest)
    if args.state_dir:
        STATE = Path(args.state_dir)
        STATE.mkdir(parents=True, exist_ok=True)
    if args.workspace:
        WORKSPACE = Path(args.workspace)
        WORKSPACE.mkdir(parents=True, exist_ok=True)
    if args.watchlist:
        WATCHLIST = Path(args.watchlist)
    if _MANIFEST is not None and (_MANIFEST.get("options") or {}).get("noCommit"):
        args.no_commit = True
    if _MANIFEST is None and WATCHLIST is None:
        print("[error] 缺少数据契约：请传 --manifest <path>（由 OpenAlice 生成）"
              "或 --watchlist <path>（独立运行）。TA 不再读 ~/.openalice。")
        return 2

    # CLI wins, manifest is the fallback. The host already passes the same
    # values as flags, but a standalone caller with just a manifest must get
    # the identical run shape.
    opt = (_MANIFEST.get("options") or {}) if _MANIFEST else {}
    if not args.only and opt.get("only"):
        args.only = ",".join(str(t) for t in opt["only"])
    if not args.force and opt.get("force"):
        args.force = True
    if not args.resume and opt.get("resume"):
        args.resume = True
    if args.limit is None and isinstance(opt.get("limit"), int):
        args.limit = opt["limit"]
    if not args.horizon and opt.get("horizon"):
        args.horizon = opt["horizon"]
    if not args.date and _MANIFEST and _MANIFEST.get("date"):
        args.date = _MANIFEST["date"]
    if not args.slot and _MANIFEST and _MANIFEST.get("slot"):
        args.slot = _MANIFEST["slot"]

    code = horizon.resolve(args.horizon or defaults["horizon"])
    label = horizon.get(code)
    slot = args.slot or DEFAULT_SLOT
    slot_label = SLOT_LABELS[slot]
    # 报告日期按场次分家（2026-11-12 口径修正）：盘后 = 最近收盘日；盘前 =
    # 此刻的美东日历日（它服务的就是「今天」的开盘）。显式 --date 永远优先。
    if not args.date:
        if slot == "pre":
            now_et = _now_et()
            if now_et.hour >= 16:
                print("[error] 盘前场次必须在美东 16:00 前跑——此刻美股已收盘，"
                      "「开盘怎么办」这个问题已经过时了。复盘今天请跑盘后场。")
                return 5
            args.date = now_et.date().isoformat()
        else:
            args.date = us_session_date()
    # 场次级去重（2026-11-12 post / 2026-11-13 pre）：盘后默认周二~周六，
    # 若用户把星期全开，周一/周日早上的「最近收盘日」仍是周五——周五已在
    # 周六早上复盘过。盘前同理：AtLogOn 补偿触发会在每次登录都唤起两场，
    # 昨晚 20:30 已跑完的盘前必须在这里被拦下。无新收盘/已完成就没有新结论，
    # 跳过并说明，绝不重复烧一轮模型。
    profile = args.profile or defaults["profile"]
    scope = args.scope or defaults["scope"]
    only = [t.strip().upper() for t in args.only.split(",")] if args.only else None
    if not args.force and not args.report_only and not args.only:
        # 只有明确知道「应跑哪些标的」时才允许整场跳过：
        # scope == 'all' 时核对 manifest 里的全部自选标的；scope == 'triggers'
        # 的触发名单要扫描后才知道，交给 run_batch 的逐只 --resume 去重处理，
        # 绝不能因为文件里零星几只已完成就整场跳过。
        expected = ([w["symbol"].strip().upper() for w in read_watchlist()]
                    if scope == "all" else None)
        done = session_already_done(args.date, code, slot, expected=expected)
        if done:
            where = "盘前" if slot == "pre" else "盘后"
            print(f"[skip] {args.date} {where}场 {done}/{len(expected or [])} 只自选标的已全部完成，"
                  f"本次不重复跑。要重出日报用 --report-only，"
                  f"要改写结论用 --force。")
            return 0
    concurrency = args.concurrency if args.concurrency is not None else defaults["concurrency"]
    analysts = ([a.strip() for a in args.analysts.split(",") if a.strip()]
                if args.analysts else analysts_for(profile))
    # A hand-picked batch must not be truncated to the daily default: the
    # caller named exactly the tickers they want analysed.
    limit = (args.limit if args.limit is not None
             else len(only) if only
             else len(read_watchlist()) if scope == "all"
             else DEFAULT_LIMIT)
    print(f"[config] horizon={code}({label.label_zh}/{label.hold_zh}) slot={slot}({slot_label}) "
          f"profile={profile} scope={scope} concurrency={concurrency} "
          f"analysts={'+'.join(analysts)} limit={limit}")

    if args.report_only:
        path = resolve_decisions_path(args.date, code, slot)
        if not path.exists():
            print(f"[error] 没有 {path}")
            return 1
        data = json.loads(path.read_text(encoding="utf-8"))
        rows = {t: _validate(r, code) for t, r in data.get("results", {}).items()}
        report = write_report(args.date, rows, data.get("analysts", analysts), code, slot)
        append_history(args.date, rows, code=code, slot=slot)
        print(f"[report] {report}")
        if not args.no_commit:
            git_commit(report)
        return 0

    picks, broken = select(only, limit, args.date, args.filing_lookback, args.stale_days,
                           scope=scope)
    print(f"[select] {args.date} 选中 {len(picks)} 只"
          + (f"（另有 {len(broken)} 只无行情被排除）" if broken else ""))
    for item in picks:
        tag = " [crypto]" if item.get("asset_class") == "crypto" else ""
        print(f"  {item['ticker']:<6}{tag} score={item['score']:<4} "
              f"{'；'.join(item['reasons'])}")
    if not picks:
        print("[select] 今天没有触发任何标的，什么都不做。")
        return 0
    if args.dry_run:
        return 0

    # 数据源预检（2026-11-11 用户需求）：整批 LLM 开销动辄数小时，若核心
    # 数据源此刻不可用，报告的可信性不配这份开销——直接不启动。预检结果
    # 落盘 preflight-latest.json，驾驶舱可手动触发与查看。
    try:
        from preflight import UNIT_LABELS as _PF_LABELS, run_preflight

        preflight = run_preflight(
            args.date,
            asset_classes=[p.get("asset_class", "equity") for p in picks],
            state_dir=str(STATE),
            only_core=True,
        )
    except Exception as exc:                 # noqa: BLE001 - 预检本身挂掉不该拦批次？
        # 预检内部错误按"无法证明数据可用"处理：保守起见同样不启动。
        print(f"[preflight] 预检执行失败 {type(exc).__name__}: {exc} —— 无法证明核心"
              f"数据源可用，整批不启动。可先手动修复数据源后重试。")
        return 3
    for source in preflight["sources"]:
        mark = "★" if source["core"] else " "
        print(f"[preflight] {mark}{_PF_LABELS.get(source['id'], (source['id'], False))[0]:<16} "
              f"{source['status']:<8}"
              + (f"  {source['error']}" if source["error"] else ""))
    if not preflight["ok"]:
        failed = "、".join(_PF_LABELS.get(c, (c, False))[0] for c in preflight["core_failed"])
        print(f"[preflight] 核心数据源失败：{failed} —— 数据不完整，报告不可信，"
              f"整批分析不启动（浪费 LLM 的钱买一份不可信报告没有任何意义）。"
              f"详情见 my_tools/state/preflight-latest.json")
        # 写一份 aborted 文件让驾驶舱有交代（若当天文件已有内容则不覆盖）
        target = decisions_path(args.date, code, slot)
        if not target.exists():
            target.write_text(json.dumps({
                "date": args.date,
                "horizon": code,
                "slot": slot,
                "data_through": data_through(args.date, slot),
                "generated_at": datetime.now().isoformat(timespec="seconds"),
                "analysts": analysts,
                "status": "aborted_preflight",
                "preflight": {"core_failed": preflight["core_failed"],
                              "timestamp": preflight["timestamp"]},
                "progress": {"total": 0, "done": 0, "running": [], "queued": 0, "failed": 0},
                "results": {},
            }, ensure_ascii=False, indent=2), encoding="utf-8")
        return 4

    results = run_batch(picks, args.date, analysts, max(1, concurrency),
                        max(5, args.timeout), args.resume, force=args.force,
                        total_timeout_min=max(5, args.total_timeout), code=code,
                        slot=slot,
                        origin="manual" if (args.only or args.force) else "scheduled",
                        broken=broken, fresh=args.fresh)
    report = write_report(args.date, results, analysts, code, slot)
    replace = ({t.strip().upper() for t in args.only.split(",") if t.strip()}
               if args.force and args.only else None)
    append_history(args.date, results, replace_tickers=replace, code=code, slot=slot)
    print(f"[report] {report}")
    if not args.no_commit:
        git_commit(report)
    # 退出码如实反映批次战果：计划任务/重试链路靠它感知"跑了个寂寞"。
    # 2026-11-19 之前的盲区：15/22 超时照样 exit=0，resume 链路永远以为成功。
    statuses = [r.get("status") for r in (results or {}).values()]
    failed = sum(1 for s in statuses if s in ("timeout", "failed", "error"))
    total = len(statuses)
    if total and failed == total:
        print(f"[batch] 全部 {total} 只失败（超时/异常）—— exit=2")
        return 2
    if failed:
        print(f"[batch] {failed}/{total} 只失败（超时/异常）—— exit=3")
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
