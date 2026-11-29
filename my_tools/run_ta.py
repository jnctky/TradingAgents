"""TradingAgents 启动器：清掉 WorkBuddy 会话注入的内部代理，让项目 .env 里的代理设置生效。

背景：.env 由 python-dotenv 加载，默认不覆盖已存在的环境变量；WorkBuddy 会话会给子进程
注入 http_proxy/https_proxy=127.0.0.1:55xxx（内部代理），Yahoo Finance 走它会被限流。
本脚本在导入 tradingagents 之前删掉这些内部代理变量，使 .env 的 10808 代理生效。

用法（在项目根目录）：
    .venv/Scripts/python.exe my_tools/run_ta.py --ticker NVDA --date 2026-10-20 \
        --analysts market,news,fundamentals --save --no-show
    .venv/Scripts/python.exe my_tools/run_ta.exe 不存在时直接用上面的 python 调用。
不带参数则进入交互式 CLI。
"""

import os
import sys

_INTERNAL_MARK = "127.0.0.1:55"  # WorkBuddy 会话内部代理端口段（55xxx）
for _k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy",
           "ALL_PROXY", "all_proxy"):
    _v = os.environ.get(_k)
    if _v and _INTERNAL_MARK in _v:
        del os.environ[_k]

# 确保项目根在 sys.path，以便 from cli.main 导入
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from cli.main import app  # noqa: E402  (import 顺序有讲究，必须在清理之后)

if __name__ == "__main__":
    app()
