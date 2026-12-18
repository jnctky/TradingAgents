# 测试与验证

## 运行环境

- Windows
- Python 虚拟环境：`D:\work\trade\TradingAgents\.venv`
- 测试框架：pytest
- 外部集成测试默认不自动运行；需要显式标记/启动外部服务

## 全量测试

2026-12-18 合并上游 v0.7.1 后：

```powershell
cd D:\work\trade\TradingAgents
$env:PYTHONUTF8='1'
$env:PYTHONIOENCODING='utf-8'
.\.venv\Scripts\python.exe -m pytest -q
```

结果：

```text
1674 passed, 6 skipped, 1 deselected
```

本次跳过/排除：

- `test_api_key_env.py`：POSIX 文件权限；
- `test_bedrock_provider.py`：未安装 `langchain_aws`；
- `test_cli_updates.py`：Windows 上 POSIX shell 升级命令；
- 1 个默认 deselected（由项目 pytest 配置/标记决定）。

## 合并后重点回归

```powershell
.\.venv\Scripts\python.exe -m pytest -q `
  tests/test_sec_edgar.py `
  tests/test_polymarket.py `
  tests/test_yahoo_snapshot.py `
  tests/test_memory_log.py `
  tests/test_settlement_window.py `
  tests/test_reporting.py `
  tests/test_chatgpt_auth.py `
  tests/test_cli_updates.py `
  tests/test_suite_isolation.py
```

## 合并 v0.7.1 时修改/适配的测试

- `test_sec_edgar.py`：上游新增“一行一期间”表结构测试；本地 fork 保留 12 季度/6 财年 cap，因此期望值适配到最近 12 个期间。
- `test_memory_log.py`：为本地 pandas 环境补充时区边界转换（`nonexistent="shift_forward"`），并保留上游最终收盘价测试。
- `test_settlement_window.py`：适配上游“窗口未交易就不取价”的保护；更新两个使用 `today` 注入的本地测试。
- `test_polymarket.py`：验证 `_odds()` 对 0.05%、99.95%、99.999999% 的显示。
- `test_chatgpt_auth.py` / `test_cli_updates.py`：保留本地 Windows 兼容，同时接受上游跳过条件。
- `test_suite_isolation.py`：采用上游对 yfinance cache 临时目录前缀的断言，兼容 Windows `%TEMP%`。

## 注意

- 完整测试需要分钟级时间；不对每个小改动都强求跑全量，但每次上游同步/核心路径改动必须跑全量。
- 网络类和真实 LLM 复核不属于 hermetic 单元测试；需要 explicit integration / 人工触发。
- 不要用真实 `.env` 或真实凭证运行无关测试；不在测试输出/日志中暴露密钥。
- 测试通过不等于数据/模型结论正确；数据质量和供应商状态仍需实际运行与报告检查。
