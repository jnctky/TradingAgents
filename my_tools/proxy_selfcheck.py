"""代理三类通道契约自检（只读、无网络副作用、无第三方导入）。

2026-11-27 Bug-05：代理策略曾散在 6 处，NO_PROXY 变成「发现一个超时域名就
加一个」的补丁式黑名单。07:19 批次把 api.binance.com / gamma-api.polymarket.com
列进 NO_PROXY，反而触发 urllib.proxy_bypass() 强制绕回直连，造成 12 次
Binance WinError 10061。本脚本把契约固化成可执行检查，防止再次漂移：

  A 直连（必须列入 NO_PROXY）：大陆可达域名 + 本地回环
  B 显式代理（禁止列入 NO_PROXY）：Yahoo / Reddit / StockTwits / Polymarket / Binance
  C 本地回环：永远直连

用法：
    .venv/Scripts/python.exe my_tools/proxy_selfcheck.py
退出码：0 = 全部通过；1 = 有违规；2 = 文件缺失/解析失败。

设计约束（避免引入新问题）：
  * 纯文本解析，不 import tradingagents，不触发 load_dotenv，不改进程 env；
  * 不发起任何网络请求（运行期代理探活由 preflight.proxy_health() 负责）；
  * 只报告，不修改任何文件。
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ENV = ROOT / ".env"
ENV_EXAMPLE = ROOT / ".env.example"
NET_PY = ROOT / "tradingagents" / "dataflows" / "vendors" / "_net.py"

#: B 类：代码用 _net.opener() / requests_proxies() 显式钉到 10808 的域名。
#: 一旦列入 NO_PROXY 就会被 proxy_bypass() 绕回直连 —— 严禁列入。
MUST_PROXY_HOSTS = (
    "api.binance.com",
    "gamma-api.polymarket.com",
)

#: A 类：实测直连可达（且走代理反而 4.3s CONNECT 超时）的域名，必须在白名单。
MUST_DIRECT_HOSTS = (
    "ark.cn-beijing.volces.com",
    "api.stlouisfed.org",
    "data.sec.gov",
    "www.sec.gov",
    "api.nasdaq.com",
    "localhost",
    "127.0.0.1",
)

#: Yahoo Finance 直连被限流 403，必须走代理；任何 yahoo 域名都不得进 NO_PROXY。
MUST_PROXY_PATTERNS = (re.compile(r"yahoo", re.IGNORECASE),)

CONTRACT_START = "# --- 网络出口契约：三类通道，.env 为唯一真源（2026-11-27 固化） ---"
CONTRACT_END = "# 规则：NO_PROXY 只允许列 A + C。自检入口：my_tools/proxy_selfcheck.py"


def parse_assignments(path: Path) -> dict[str, str]:
    """只读解析 KEY=VALUE（跳过 # 注释与空行）；不解码、不外发文件内容。"""
    out: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if "=" not in stripped:
            continue
        key, _, value = stripped.partition("=")
        out[key.strip()] = value.strip()
    return out


def contract_block(text: str) -> list[str] | None:
    """截取契约注释块（起止标记之间，含边界行），供两文件逐字比对。"""
    lines = text.splitlines()
    start = end = None
    for i, line in enumerate(lines):
        if line.strip() == CONTRACT_START and start is None:
            start = i
        elif line.strip() == CONTRACT_END and start is not None:
            end = i
            break
    if start is None or end is None or end < start:
        return None
    return lines[start:end + 1]


def default_proxy_from_source() -> tuple[str | None, int | None]:
    """从 _net.py 文本提取 DEFAULT_SENTIMENT_PROXY，不 import 该模块。"""
    try:
        text = NET_PY.read_text(encoding="utf-8")
    except OSError:
        return None, None
    m = re.search(r'^DEFAULT_SENTIMENT_PROXY\s*=\s*"([^"]+)"', text, re.MULTILINE)
    if not m:
        return None, None
    raw = m.group(1)
    pm = re.search(r":(\d+)\b", raw)
    return raw, (int(pm.group(1)) if pm else None)


def proxy_port(value: str) -> int | None:
    m = re.search(r":(\d+)\b", value)
    return int(m.group(1)) if m else None


def run_checks() -> list[tuple[bool, str]]:
    """返回 (通过?, 说明) 列表。任何异常都转成一条失败，绝不抛出。"""
    checks: list[tuple[bool, str]] = []

    def add(ok: object, msg: str) -> None:
        checks.append((bool(ok), msg))

    missing_files = [p for p in (ENV, ENV_EXAMPLE, NET_PY) if not p.is_file()]
    for path in missing_files:
        add(False, f"缺少文件：{path}")
    if missing_files:
        return checks

    env_text = ENV.read_text(encoding="utf-8")
    example_text = ENV_EXAMPLE.read_text(encoding="utf-8")
    env = parse_assignments(ENV)
    example = parse_assignments(ENV_EXAMPLE)
    src_proxy, src_port = default_proxy_from_source()

    # 1) 契约注释块在 .env 与 .env.example 逐字一致（模板可上传，是唯一真源载体）
    blk_env = contract_block(env_text)
    blk_example = contract_block(example_text)
    add(blk_env is not None, f".env 契约注释块存在（{len(blk_env) if blk_env else 0} 行）")
    add(blk_example is not None,
        f".env.example 契约注释块存在（{len(blk_example) if blk_example else 0} 行）")
    add(blk_env == blk_example and blk_env is not None,
        "两份文件的契约注释块逐字一致")

    # 2) NO_PROXY / no_proxy 必须成对且同值（Windows 大小写不敏感，但库会分别读）
    nop_upper = env.get("NO_PROXY")
    nop_lower = env.get("no_proxy")
    add(bool(nop_upper) and bool(nop_lower), ".env 同时定义 NO_PROXY 与 no_proxy")
    add(nop_upper == nop_lower and bool(nop_upper), "NO_PROXY 与 no_proxy 值一致")
    hosts = {h.strip().lower() for h in (nop_upper or "").split(",") if h.strip()}

    # 3) B 类域名禁止列入 NO_PROXY（这正是 07:19 批次 12 次 Binance 失败的真因）
    leaked = [h for h in MUST_PROXY_HOSTS if h.lower() in hosts]
    add(not leaked, f"B 类显式代理域名未误入 NO_PROXY（泄漏：{leaked or '无'}）")
    yahoo_leaked = [h for h in hosts if any(p.search(h) for p in MUST_PROXY_PATTERNS)]
    add(not yahoo_leaked, f"Yahoo 域名未误入 NO_PROXY（泄漏：{yahoo_leaked or '无'}）")

    # 4) A 类直连域名必须齐全
    missing = [h for h in MUST_DIRECT_HOSTS if h.lower() not in hosts]
    add(not missing, f"A 类直连域名齐全（缺失：{missing or '无'}）")

    # 5) 三个代理入口指向同一个端口（消除 10808 的重复/漂移定义）
    add(src_proxy is not None, f"_net.DEFAULT_SENTIMENT_PROXY 可解析：{src_proxy}")
    hp, hl = env.get("HTTPS_PROXY", ""), env.get("HTTP_PROXY", "")
    sp = env.get("TRADINGAGENTS_SENTIMENT_PROXY", "")
    ports = {"HTTPS_PROXY": proxy_port(hp), "HTTP_PROXY": proxy_port(hl),
             "TRADINGAGENTS_SENTIMENT_PROXY": proxy_port(sp) if sp else src_port}
    add(bool(hp) and bool(hl), ".env 定义 HTTPS_PROXY / HTTP_PROXY")
    distinct = {v for v in ports.values() if v is not None}
    add(src_port is not None and distinct == {src_port},
        f"所有代理入口端口一致 = {src_port}（实际 {ports}）")

    # 6) 模板里不得出现生效赋值（.env.example 必须是纯注释模板）
    active_in_example = [k for k in example
                         if k in ("NO_PROXY", "no_proxy", "HTTPS_PROXY", "HTTP_PROXY",
                                  "TRADINGAGENTS_SENTIMENT_PROXY")]
    add(not active_in_example,
        f".env.example 无生效代理赋值（越权键：{active_in_example or '无'}）")

    # 7) 不再残留过期的行号引用（曾因插入注释从 :566-568 漂移到 :579-588）
    stale = [f for f, t in ((".env", env_text), (".env.example", example_text))
             if re.search(r":566-568|:566\b|:567\b|:568\b", t)]
    add(not stale, f"无过期 :566-568 行号引用（残留：{stale or '无'}）")

    return checks


def main() -> int:
    try:
        checks = run_checks()
    except Exception as exc:  # noqa: BLE001 - 自检本身永不崩
        print(f"[proxy_selfcheck] [FATAL] {type(exc).__name__}: {exc}")
        return 2
    for ok, msg in checks:
        print(f"[proxy_selfcheck] [{'PASS' if ok else 'FAIL'}] {msg}")
    failed = [m for ok, m in checks if not ok]
    print(f"[proxy_selfcheck] 结果：{'PASS' if not failed else 'FAIL'} "
          f"({len(checks) - len(failed)}/{len(checks)})")
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main())
