# 上游检查与同步记录

## 2026-12-18 调查结论

### 上游状态

检查对象：`TauricResearch/TradingAgents`。

- `upstream/main`：**v1.0.3**，最新提交 `1d94c9c`（2026-12-13）。
- v1.0.0（2026-11-24）起是 TypeScript 重写：
  - 引入 `src/`、`package.json`、npm 包；
  - 删除 Python `tradingagents/`、`cli/`、`pyproject.toml`；
  - 新的产品/数据/会话架构，不再是当前本地 Python 图的兼容升级。
- `upstream/0.7.x`：仍在维护的 Python 分支，tip `9fa1196`，包含 `v0.7.1`（`c454491`）。
- 相对本地 0.7.0 基础，上游 0.7.x 有 **29 个提交**；本地有 **58 个定制提交**。

### 决策

- **不合并 `upstream/main` / v1.x**：会删除当前 Python 架构，破坏 OpenAlice 集成和 `my_tools`。
- **合并 `upstream/0.7.x` / v0.7.1**：吸收兼容修复，保持 Python fork 的连续性。
- 同步前先备份推送本地历史。

## 同步前备份

2026-12-18 在合并前完成：

```text
TradingAgents  origin/main  0848ce7  push 成功
OpenAlice      feature/daily-cockpit  5a11a82  push 成功
```

两个仓库均为正常 push，没有 force-push。

## 实际合并

- 命令：`git merge --no-ff upstream/0.7.x`
- 合并提交：`4336110`
- 本地版本：`0.7.1`
- 删除的旧远端分支/tag 仅由 Git fetch 的 prune 维护，不影响本地历史。

### 解决的冲突

共 10 个文件：

1. `tests/test_chatgpt_auth.py`
2. `tests/test_cli_updates.py`
3. `tests/test_sec_edgar.py`
4. `tests/test_suite_isolation.py`
5. `tradingagents/dataflows/vendors/polymarket.py`
6. `tradingagents/dataflows/vendors/sec_edgar.py`
7. `tradingagents/dataflows/vendors/yahoo/snapshot.py`
8. `tradingagents/graph/trading_graph.py`
9. `tradingagents/memory/settlement.py`
10. `tradingagents/reporting.py`

### 关键解决方式

- `polymarket.py`：保留本地 `search_markets()` 和代理适配；引入上游 `_odds()` 精度处理，并保留概率 8 位小数，避免极小概率被四舍五入为 0/100%。
- `sec_edgar.py`：采用上游一行一期间的表结构、untagged 披露和精度修复；保留本地最近 12 季度 / 6 财年的上下文上限。
- `settlement.py`：采用上游最终收盘价、长休市和时区处理；保留本地数据链 `get_closes()`、`today` 注入和测试适配。
- `reporting.py`：保留本地 evidence / macro / integrity 报告结构；加入上游对旧生成报告文件的清理。
- `yahoo/snapshot.py`：保留本地通用 `load_ohlcv`，引入上游 `price_text`。
- `trading_graph.py`：加入上游 `_validate_trade_date`，同时保留本地 instrument/session context。
- 测试：保留本地 Windows/POSIX 兼容和测试辅助函数；适配上游新增的时区、SEC 和升级测试。

## 验证

```text
pytest -q
1674 passed, 6 skipped, 1 deselected
```

跳过项：

- POSIX 文件权限检查；
- `langchain_aws` 未安装；
- Windows 上 POSIX shell 升级命令测试。

另外做过的实际/临时验证：

- 上游/本地结构检查；
- `TradingAgents 0.7.1` 导入版本检查；
- 相关目标文件的定向测试；
- 合并完成后 TradingAgents 与 OpenAlice 的私有远端推送。

## 上游同步操作手册（以后）

当前 Git 的全局 CA 路径指向不存在的 `D:/Program Files/Git/...`，直接 fetch 会报：

```text
error setting certificate verify locations ...
```

实际可用的 CA 文件在：

```text
D:/tools/Git/mingw64/etc/ssl/certs/ca-bundle.crt
```

检查上游：

```powershell
cd D:\work\trade\TradingAgents
git -c http.sslCAInfo='D:/tools/Git/mingw64/etc/ssl/certs/ca-bundle.crt' fetch upstream --tags --prune
git log --oneline --decorate -5 upstream/0.7.x
git log --oneline --decorate -5 upstream/main
```

同步原则：

1. 先确认 `upstream/main` 是否变成新的重写；不要把 1.x 合并进 Python 0.7.x。
2. 只从 `upstream/0.7.x` 拉取兼容修复。
3. 合并前先提交/推送本地 `main` 和 OpenAlice 相关工作分支。
4. 使用 `git merge --no-ff upstream/0.7.x`，逐项人工解决冲突。
5. 不覆盖 `local-fork.md` 列出的能力。
6. 跑完整测试，并检查实际批量/复核入口。
7. 记录 merge commit、冲突、测试结果和推送状态。

## 后续 v1.x 迁移建议

如果用户希望使用 v1.0.3 的 TypeScript 产品，应作为独立迁移项目评估：

- 新产品的数据/会话/CLI 契约；
- OpenAlice 的 `portfolio_run.py` / `screening_verify.py` 接口迁移；
- 本地数据源、代理、memory、报告和 UI 集成；
- 不把 Python fork 直接 merge 成 TypeScript 仓库。

## 文档提交

```text
b3d9935 docs: add current TradingAgents architecture and workflow guide
```

本记录与 `docs/README.md`、`docs/local-fork.md`、`docs/testing.md` 一起构成当前项目文档。
