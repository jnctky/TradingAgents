# TradingAgents 项目文档（本地 Python fork）

本目录记录当前本地仓库的结构、工作原理、本地定制和上游同步状态。  
最后调查日期：**2026-12-18**。

## 当前定位

- 代码：`D:\work\trade\TradingAgents`
- 当前分支：`main`
- 当前版本：**0.7.1**（Python fork）
- 私有远端：`jnctky/TradingAgents`
- 上游参考：`TauricResearch/TradingAgents`
- 本地基础：上游 **0.7.0** + 58 个本地提交；2026-12-18 合并上游 **0.7.x / v0.7.1**
- 生产入口主要面向 OpenAlice 的批量/每日分析和机会扫描复核

> **重要：不要直接合并 `upstream/main`。**  
> 上游 v1.0.0 起已经重写为 TypeScript 产品（`src/`、`package.json`，删除 Python `tradingagents/`/`cli/`/`pyproject.toml`）。本地需要的是 Python 0.7.x 的兼容修复，不是 v1.x 重写。

## 文档目录

| 文档 | 内容 |
|---|---|
| [architecture-current.md](architecture-current.md) | 当前 Python fork 的架构图、图执行流程、核心技术和解决的问题 |
| [local-fork.md](local-fork.md) | 本地相对上游的主要定制、冲突热点和升级时必须保留的能力 |
| [upstream-sync.md](upstream-sync.md) | 上游版本调查、0.7.1 合并记录、冲突处理、验证结果和后续同步流程 |
| [testing.md](testing.md) | 测试入口、本次验证结果、跳过项和合并后的测试注意事项 |
| [assets/architecture-current.svg](assets/architecture-current.svg) | 可编辑的架构图源文件 |
| [assets/architecture-current.png](assets/architecture-current.png) | 可直接查看的架构图 |

实际文件位于本目录及 `assets/` 下；本文档中的相对链接以 `docs/` 为根。

## 快速阅读

1. 想先理解系统：看 [architecture-current.md](architecture-current.md)。
2. 想改代码或升级上游：先看 [local-fork.md](local-fork.md) 和 [upstream-sync.md](upstream-sync.md)。
3. 想跑验证：看 [testing.md](testing.md)。

## 仓库关键入口

| 位置 | 作用 |
|---|---|
| `tradingagents/graph/trading_graph.py` | `TradingAgentsGraph`：运行、checkpoint、记忆、报告入口 |
| `tradingagents/graph/setup.py` | LangGraph 主图和轻量 screening 复核图 |
| `tradingagents/agents/` | 分析师、研究员、交易员、风控、组合经理和 structured schemas |
| `tradingagents/dataflows/router.py` | vendor 路由、fallback、trace；所有数据工具的总入口 |
| `tradingagents/memory/` | 决策日志、结算、反思 |
| `tradingagents/reporting.py` / `report_assets.py` | 报告、证据包和图表落盘 |
| `my_tools/portfolio_run.py` | OpenAlice 批量分析流水线（watchlist/manifest、场次、日报） |
| `my_tools/screening_verify.py` | 机会扫描 Top N 的轻量 TA 复核 |
| `my_tools/run_daily.bat` / `run_pipeline.bat` | 每日分析和流水线的 Windows 入口 |

## 当前状态摘要

- `upstream/main`：**v1.0.3**，TypeScript 重写；**不合并**。
- `upstream/0.7.x`：Python 兼容修复分支；已合并 `v0.7.1` 到本地。
- 本地合并提交：`4336110`。
- 上游调查和同步文档提交：`b3d9935`（架构文档）；本目录索引/拆分文档在后续文档提交中。
- 全量 Python 测试：**1674 passed, 6 skipped, 1 deselected**。
- 同步前已推送本地历史：TradingAgents `0848ce7`，OpenAlice `5a11a82`。
- 同步后的 `main` 已推送到私有 `origin/main`。
