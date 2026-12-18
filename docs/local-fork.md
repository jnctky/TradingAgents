# 本地 Fork 定制与升级注意点

本地相对上游 Python 0.7.0 有 **58 个提交**（2026-10-21 至 2026-12-18，不含本轮同步合并）。这些改动服务于 OpenAlice 的本地数据链、每日批量分析、记忆结算、机会扫描复核和报告审计。升级上游时必须把这些能力当作保留项。

## 1. 数据源与网络

- 新增/接入 **OpenBB Platform** vendor，提供行情、新闻、宏观等平台数据。
- 接入 **AkShare sidecar** 作为国内优先数据链；sidecar 提供行情、基本面、新闻等路由。
- 加密价格优先 Binance，并经本地代理通道；结算路径也使用对应数据链。
- Reddit / StockTwits / Polymarket 等走统一代理与浏览器指纹；失败有明确 sentinel。
- vendor 路由记录调用 trace，供报告的数据来源/完整性面板使用。
- 运行入口清理宿主注入的临时代理，保留 `.env` 的精细分流。
- 修复 MiniMax 的 `max_tokens` 和 tool-call 指令兼容性；新增 Ark（Volcengine）OpenAI 兼容 provider，支持流式调用。
- 统一 thinking effort 5 档（max > high > medium > low > none），Ark 默认 low；修复 stale keepalive 长时间挂起。

## 2. 每日批量 / OpenAlice 集成

- `my_tools/portfolio_run.py`：watchlist/manifest → 选股/预检 → 逐 ticker 运行 → decisions/history/日报。
- 支持 `--dry-run`、`--resume`、`--force/--refresh`、`--only`、`--scope`、`--profile`、`--horizon`。
- 盘前/盘后双场次：`pre` / `post`，使用盘前成交快照与前一交易日收盘；两场各自保存，互不覆盖。
- 支持持仓组合、指数期货/市场 tape、批量锁、单只超时和整批墙钟预算。
- 与 OpenAlice 通过显式 run manifest 解耦；TA 不再硬编码宿主数据路径。
- OpenAlice 的 OS 计划任务入口通过 `run_pipeline.bat` 唤醒后端，不把业务时钟放回后端进程。
- 日报和 decisions 产物包含 run meta、数据完整度、校验结果、版本链和历史流水。
- 本地数据路径/运行参数兼容 `my_tools/state` 与自定义 state dir。

## 3. 记忆与结算

- 只有当前分析的 ticker 结算自己的 pending decisions（可用 scope 扩展）。
- 结算必须等窗口真正交易完，使用最终收盘价；不能把盘中的 live bar 或未来价格当成已结算结果。
- 处理长休市、夏令时跳过午夜、不同市场时区、停牌/无有效收盘价等情况。
- 结算失败保留 pending 并在报告中记录 `memory_note`。
- 同 ticker/date 的决策幂等；重跑不会重复写入记忆。
- 本地 fork 的总线体验：memory log 结算与分析并行，不阻塞分析师。

## 4. 目标价、周期与策略约束

- `horizon` 随图配置/状态传播：`ultrashort / swing / position / long` 影响回看窗口、因子权重、目标价允许区间、止损和事件窗口。
- Portfolio Manager 不能自行改持有期；输出中的 `time_horizon` 由运行配置写入。
- Target basis 区分 `valuation / consensus / structural / none`；target 是“move ends”而不是“thesis breaks”。
- 目标价越出允许区间、空间不足、结构目标等均需说明；无依据时允许不提供目标。
- 组合经理的 confidence 进入 pipeline；反方向翻转要解释新证据。
- 统一 schema 对占位字符串、百分比/绝对价格、格式数字做规范化；structured output 失败可回退自由文本。
- 本地修复了列表型 prompt 未追加 tool directive 的问题，并增加 `structured_fallback` 开关。

## 5. 报告、证据与数据完整性

- 报告增加 `0. Evidence & charts`、宏观/日期 backdrop、政治/日历/预测市场、数据完整性条目。
- 有 per-run meta、版本、模型、analysts、horizon、数据源、耗时和 trace。
- 证据包记录价格/指标图、宏观序列、新闻链接、工具调用和数据缺口；失败不阻塞主报告。
- 报告写出后清理被本次运行取代的旧生成文件，但保留其他人工文件。
- 本地报告内容可使用中文；避免旧价格、旧结论和缺失数据被静默继承。

## 6. 机会扫描复核

- `my_tools/screening_verify.py` 提供 `fastest / fast / standard / thorough` 四档。
- `fastest` 用轻量图：Macro → 所选分析师 → Screening Brief → Trader → Portfolio Manager；跳过多空、Research Manager、风险三方和 Memory。
- 轻量图只对确定性筛选后的候选调用 LLM；Top N 和复核选择由 OpenAlice 侧控制。
- 复核不写 daily `decisions-*.json`，不改 watchlist，不并发跑候选。
- structured output 可禁用回退以控制调用次数，避免低能力模型产生额外 LLM 调用。

## 7. 需要保留的本地文件/目录

- `my_tools/`：生产脚本和批量/复核入口（含 `run_daily.bat`、`run_pipeline.bat`、`portfolio_run.py`、`screening_verify.py`）。
- `tradingagents/dataflows/vendors/openbb/`
- `tradingagents/dataflows/vendors/sidecar/`
- `tradingagents/agents/analysts/macro_analyst.py`
- `tradingagents/agents/tools.py` 的 point-in-time 注入与 verified snapshot 工具
- `tradingagents/agents/schemas.py` 的本地目标价/confidence/评级扩展
- `tradingagents/graph/setup.py` 的轻量 screening 图分支
- `tradingagents/memory/settlement.py` 的最终收盘价和本地数据链适配
- `tradingagents/reporting.py` / `report_assets.py` 的本地报告/证据扩展
- `tradingagents/default_config.py` 的本地默认配置项（不要覆盖成上游默认）

## 8. 升级时的冲突热点

在 2026-12-18 合并 v0.7.1 时，以下文件发生了内容冲突，需要人工合并而不是简单取任意一边：

```text
tests/test_chatgpt_auth.py
tests/test_cli_updates.py
tests/test_sec_edgar.py
tests/test_suite_isolation.py
tradingagents/dataflows/vendors/polymarket.py
tradingagents/dataflows/vendors/sec_edgar.py
tradingagents/dataflows/vendors/yahoo/snapshot.py
tradingagents/graph/trading_graph.py
tradingagents/memory/settlement.py
tradingagents/reporting.py
```

冲突类型主要是：

- 本地新增 proxy/vendor 链或证据字段，上游同时重构同一函数；
- 本地给 SEC 报表加了最近 12 季度/6 财年的上限，上游改为一行一期间；
- 本地 memory/settlement 适配自定义数据链和 `today` 测试注入，上游增加最终收盘价/长休市/时区处理；
- 本地 reporting 加了 evidence/macro/integrity，上游加了旧生成文件清理；
- 测试对 Windows/POSIX 权限和时区行为的处理不同。

## 9. 本地维护原则

1. 不要直接合并 `upstream/main`。
2. 只从 `upstream/0.7.x` 获取 Python 兼容修复，并逐项解决冲突。
3. 不要把供应商密钥、`.env`、本机路径写进 tracked 文件。
4. 保留 `my_tools/` 的 OpenAlice 契约和批处理行为；它们不属于上游。
5. 每次同步后跑完整测试，并做一次真实批量/复核的实际表面验证。
6. 如果未来要迁移 v1.x，单独评估 TypeScript 产品、数据模型和 OpenAlice 接口，而不是在 Python fork 上直接合并。
