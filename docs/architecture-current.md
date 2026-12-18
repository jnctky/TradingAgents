# TradingAgents 架构与工作原理

> 范围：`D:\work\trade\TradingAgents` 当前 **Python fork**，版本 **0.7.1 + 本地定制**。  
> 上游 `TauricResearch/TradingAgents` 的 `main` 已到 **v1.0.3**，但 v1.0.0 起换成了 TypeScript 重写；本文描述的是本地仍在使用的 Python 多 Agent 图，不是 v1.x 产品。  
> 图示源文件：[architecture-current.svg](assets/architecture-current.svg) · [PNG](assets/architecture-current.png)

相关文档：[项目文档索引](README.md) · [本地 fork 定制](local-fork.md) · [上游同步记录](upstream-sync.md) · [测试](testing.md)

![TradingAgents 当前架构](assets/architecture-current.png)

---

## 1. 一句话概括

TradingAgents 是一套**把“投研流程”做成有状态 Agent 图**的系统：

> 入口准备标的、日期、周期和上下文 → 数据层按时间点和供应商链取证 → LangGraph 驱动多个角色并行分析、辩论、交易、风控和组合决策 → 把评级、目标价、决策文本、报告、证据和记忆落盘。

它不是一个自动下单引擎，也不是一个单 Prompt 的“让模型选股”脚本；它主要解决的是：**让多个不同职责的 LLM 角色围绕同一份可追溯证据工作，并在成本、时间、数据质量不确定的情况下产出可复核的研究结论。**

## 2. 分层结构

### 2.1 入口与编排层

- **CLI / WebUI**：`cli/run.py`、`main.py`、`my_tools/webui.py`，负责交互式选择和单次运行。
- **Python API**：`TradingAgentsGraph.propagate()`，这是单只标的、单个交易日的核心入口。
- **OpenAlice / 批量层**：`my_tools/portfolio_run.py` 读取 watchlist / manifest，选择当天需要分析的标的，逐只启动图或检查恢复点，最后生成 `decisions-*.json` 和日报。
- **Screening verification**：`my_tools/screening_verify.py`，对确定性的机会扫描 Top N 做选择性 TA 复核；这不是日常批量 pipeline，也不写 daily decisions。

外层编排还负责交易日/盘前盘后场次、持有周期、并发、超时、预检、失败隔离和产物版本；模型内部的“判断”不负责调度。

### 2.2 数据与证据层（0 LLM）

`tradingagents/dataflows/router.py` 的 `route_to_vendor` 是统一数据入口：

1. 工具层先告诉路由器需要什么类别（行情、指标、基本面、新闻、宏观、预测市场）。
2. 路由器按默认配置和 tool/category override 选出 vendor 链。
3. 先尝试配置的主源，再按可用 vendor 回退。
4. 每次调用写入 trace / cache；报告阶段再把 trace、行情、新闻链接、数据完整性汇总成 evidence。
5. 任何“没有数据 / 被限流 / 数据过期”都要变成明确的 sentinel 文本，让 Agent 报告缺口，而不是自己编数字。

核心约束是 **point-in-time**：`as_of` / `as_of_window` 用运行日期截断所有有日期语义的输入；`trade_date` 之后的新闻、价格、财报和宏观数据不可见。这是回测和复盘可信度的基础。

数据源不是单一的 Yahoo：

- 美股价格/指标：AkShare sidecar、OpenBB、Yahoo、Alpha Vantage 等；
- 公司基本面：SEC EDGAR（按 filing date/period 过滤）、sidecar、OpenBB、Alpha Vantage；
- 新闻/社交：Yahoo News、Alpha Vantage、sidecar、Reddit、StockTwits；
- 宏观/事件：FRED（vintage 约束）、OpenBB、预测市场（Polymarket）；
- 加密：Binance 与 sidecar；
- 本地 fork 额外使用 AkShare sidecar 和 OpenBB 平台来适配国内网络与本地平台数据。

### 2.3 LangGraph 主图

主图节点与边由 `tradingagents/graph/setup.py` 构建，状态由 `agents/state.py` 的 `AgentState` 承载：

```text
START
  ↓
Macro Analyst
  ↓ ┌──────────────┬──────────────┬──────────────┐
    Market         Social/        News           Fundamentals
    Analyst        Sentiment      Analyst        Analyst
    (各自子图)     Analyst        (各自子图)     (各自子图)
    └──────────────┴──────────────┴──────────────┘
                  │  并行 Memory Log
                  ↓
          Bull / Bear 多空辩论
                  ↓
          Research Manager
                  ↓
                Trader
                  ↓
       Aggressive / Conservative / Neutral
                  ↓
          Portfolio Manager → END
```

关键点：

- **Macro Analyst 先执行**：结算当天宏观、经济日历、政治新闻和预测市场，所有分析师共享同一背景。
- **分析师并行**：每个分析师是独立子图，拥有私有消息历史和自己的 ToolNode；只把最终 report 写回主状态，避免工具调用历史互相污染。
- **Memory Log 与分析并行**：结算过去已经到期的决策，读取历史教训；只有 Portfolio Manager 消费 `past_context`。
- **每个分析师有最大工具轮次**：超过 `max_tool_rounds` 后强制进入“wrap up”，防止模型无限调工具撞到 recursion limit。
- **多空辩论**：Bull/Bear 轮流，达到 `max_debate_rounds` 后交 Research Manager。
- **风险三方辩论**：Aggressive / Conservative / Neutral 轮流，达到 `max_risk_discuss_rounds` 后交 Portfolio Manager。
- **Research Manager / Trader / Portfolio Manager 使用结构化输出**：Pydantic schema 定义评级、理由、战略行动、交易方向、入场/止损、目标价依据、信心、最终评级等；原生 structured output 不可用或解析失败时回退为自由文本（可由 `structured_fallback` 控制是否二次调用）。
- **所有决策最终渲染成 Markdown 文本**：结构化值是真相，渲染文本供记忆日志、报告、CLI 展示和下游读者使用。

### 2.4 轻量复核图

`screening_verify.py` 启用 `screening_verification` 后，`GraphSetup` 构建的是：

```text
START → Macro Analyst → [Market / News 等所选分析师] → Screening Brief → Trader → Portfolio Manager → END
```

它**不运行** Bull/Bear、Research Manager、Risk 三方和 Memory Log；`Screening Brief` 用确定性逻辑拼装已有分析师报告，不额外调用模型。该图用于按照扫描页的范围设置速度档位，在最终 Top N 上只对勾选标的进行复核。机会扫描本身是 0 LLM 的确定性筛选，TA 复核是显式的第二步。

### 2.5 支撑与输出层

- **Checkpointer**：`graph/checkpointer.py` 用 SQLite 保存 LangGraph 状态；thread id 由 ticker、date、图结构和运行配置签名组成。超时/中断后可续跑；成功后清理，避免状态污染。
- **Memory**：`memory/log.py` 是对人类可读的 Markdown 决策日志；`memory/settlement.py` 用实际价格窗口结算过去决策；`memory/reflection.py` 通过 LLM 写复盘。支持按时间点过滤历史教训。
- **Horizon**：`horizon.py` 控制回看窗口、动量/质量/估值权重、目标价允许区间、止损和事件窗口。同一标的同一天不同周期各存一份结果。
- **Portfolio context**：`portfolio.py` 把当前持仓和现金渲染到图状态；组合经理因此可以做仓位/组合视角，而不是只看单只股票。
- **Report / Evidence**：`reporting.py` 写报告目录，`report_assets.py` 汇总价格/宏观/新闻/调用 trace 与数据完整性，`report_html.py` 生成单页 HTML，`charts/` 生成 SVG。
- **Run metadata**：报告头包含版本、模型及 quick/deep provider、analysts、辩论轮数、horizon、数据源等；写的日志/报告可复现。

## 3. 一次单标的运行怎么走

以 `TradingAgentsGraph.propagate("NVDA", "2026-12-17")` 为例：

1. **构造**：按配置创建 quick/deep 两个 LLM tier，创建 Memory、ConditionalLogic、GraphSetup、Propagator、Reflector。
2. **状态初始化**：校验日期；解析标的风险/公司身份；注入 `instrument_context`、`portfolio_context`、`session_context`、`horizon`、`prior_call`。session context 用于盘前/盘后场次，避免把盘前快照误当收盘。
3. **执行图**：
   - Macro 先跑并落日期背景；
   - 分析师并行调用工具取数据、写各自 report；
   - Memory 并行读取/结算；
   - Bull/Bear 辩论；
   - Research Manager 形成 `investment_plan`；
   - Trader 形成交易提案；
   - Risk 三方辩论；
   - Portfolio Manager 输出 `final_rating` 和 `final_trade_decision`。
4. **落盘**：写 `full_states_log_<date>.json`，把决策追加进 Memory（pending），并返回 `(final_state, rating)`。如果调用方是批量层，继续写 decisions JSON、历史流水和日报。
5. **后续结算**：后续运行或批处理结束时，到期的 pending 决策会用最终收盘价结算，并生成反思写入日志；尚未到期的窗口保持 pending。

## 4. 核心技术

| 技术 | 作用 |
|---|---|
| LangGraph `StateGraph` | 把多角色流程变成可编译、可恢复、可流式观察的状态机；显式节点/边/条件路由。 |
| 并行子图 | 分析师各自运行私有消息子图，最后只回写 report；宏观看板先结算，减少重复取数。 |
| Tool calling + `InjectedState` | 工具自动拿到当前 ticker、trade_date；模型不能自行把时间窗改成未来。 |
| 供应商路由 / fallback | 同一数据类别按配置的主备顺序取数，失败输出可解释的 `NO_DATA`/`DATA_UNAVAILABLE`。 |
| Point-in-time / vintage | 按分析日期截断行情、新闻、财报、宏观；防止未来信息泄漏。 |
| Data integrity / trace / evidence | 记录每个工具调用和数据缺口；报告先展示完整性，再做结论。 |
| 结构化输出（Pydantic） | 关键决策字段跨 provider 统一；失败回退自由文本，避免流程阻塞。 |
| 两档 LLM（quick/deep） | 分析师/Trader 用 quick，宏观/Research Manager/PM 用 deep；降低总成本，也支持不同 provider/model。 |
| Memory settlement + reflection | 决策不是一次性文本；未来会用实际市场结果评价并转成可复用教训。 |
| Checkpoint / resume | 长任务中断或超时后，从完成的节点恢复；配置签名防止用不同设置复用旧状态。 |
| Horizon / target validation | 让持有期、目标价和风险约束随策略周期变化，避免把短线目标写到长线结论里。 |
| 批量编排 / screening verify | 外层对 watchlist、盘前盘后、机会扫描 Top N 做调度，LLM 只用于经过确定性筛选的候选。 |
| Report assets / evidence pack | 把“读过什么、算了什么、缺了什么”以图表和 JSON 审计包呈现，而不是只给结论。 |

## 5. 解决了什么问题

1. **单一模型/单一 Prompt 的认知瓶颈**  
   分析师、研究员、交易员、风控和组合经理各有职责和证据视角；多空辩论迫使相反证据显性化。

2. **模型编造数字和数据泄漏**  
   工具层强制交易日期和 point-in-time 截断；verified snapshot、data integrity 和 evidence pack 让“数字从哪来”可检查。

3. **复杂流程的不可恢复性**  
   LangGraph 状态、checkpoint、签名和逐 ticker 失败隔离，让长批次在超时/崩溃后能续跑，避免重复付费。

4. **一次性的决策文本无法积累经验**  
   Memory log 把决策变成 pending，再按真实价格结算、反思、形成历史教训；后续 PM 会看到同标的和历史跨标的教训。

5. **成本与时间不可控**  
   quick/deep 两档模型、轻量 screening graph、按需选 analyst、最后 Top N 才做 TA 复核、工具缓存/日期级缓存，让昂贵调用集中在信息增益最大的环节。

6. **多数据源在中国网络环境下不稳定**  
   vendor fallback、AkShare sidecar、OpenBB 适配、代理分流、明确失败 sentinel，避免单个 vendor 故障导致整批误判或假装有数据。

7. **报告不可复盘**  
   运行元数据、完整状态 JSON、Markdown/HTML 报告、evidence charts、trace 和 memory 一起保存；结果不是一段不可追溯的聊天记录。

## 6. 边界与风险

- 这是**研究/决策支持系统**，不是执行系统；它不会替用户自动下单。
- LLM 输出不是保证收益的预测；评级是研究意见，不是自动交易指令。
- 数据源可能有延迟、修订、覆盖缺口；系统会标注，但数据质量仍取决于 provider。
- 结构化输出失败、模型能力差异、工具轮数上限和 provider 限流都会影响结果。
- 本地 fork 在 Python 0.7.x 上叠了数据、记忆、目标价、检查点、批量 pipeline 和 screening 等定制；它和上游 v1.x 的 TypeScript 架构不是同一条代码血统。

## 7. 上游检查与本次同步结论

- 原始仓库：`TauricResearch/TradingAgents`。检查时 `upstream/main` 为 **v1.0.3**（2026-12-13），但 v1.0.0 是 TypeScript 重写（`src/`、`package.json`），并移除了 Python 的 `tradingagents/`、`cli/`、`pyproject.toml`。
- 本地 fork 的基础是 Python **0.7.0**，已有 58 个本地提交（OpenAlice 数据链、sidecar/OpenBB、宏观、batch pipeline、screening verification 等）。
- **不合并** `upstream/main` 的 1.x：那会删除现有 Python 架构和本地集成，不是兼容升级。
- 上游仍维护 Python **0.7.x 分支**。已将 `upstream/0.7.x`（含 v0.7.1）合并进本地 fork，并逐项处理冲突；本地版本现在是 **0.7.1**。
- 吸收的主要修复包括：SEC 报表一行一期间且有单位/精度处理、接近到期/停牌/长休市的最终收盘结算、按决策日期排序的记忆轮转、报告目录旧生成文件清理、组合数值/别名校验、回测 run id、工具日期校验、Yahoo 精度、Claude/Azure 兼容、Polymarket 极端概率显示等。
- 验证：TradingAgents 全量 Python 测试 **1674 passed, 6 skipped**；合并后推送私有远端 `jnctky/TradingAgents`。OpenAlice 的 `feature/daily-cockpit` 也在同步前推送。
- 结论：**建议继续跟进 0.7.x 的兼容修复；暂不迁移 1.x**。如果未来要使用 v1.x，应作为独立 TypeScript 产品的迁移项目评估，而不是这次代码合并。
