# CartRemedy 技术研究与源码依据

当前采用决策及源码映射见文末“最新补充（96f4c87）”；既有固定 Commit 和参考机制保留，不要求重新研究上游。

本轮最新证据与源码位置见文末「最新精确设计的源码映射（基线 2ec7d25）」；旧基线保留为研究历史。

## 当前优先研究结论（2026-12-17）

固定 CartRemedy 基线 [168d86b](https://github.com/JingleiCui/CartRemedy/commit/168d86b2ddadca5fe8096805d00bce2a4449066f)。研究以单项机制质量、实际公开证据及本地9B适配性为准，不把模型排行榜等同于 Harness 质量，不把官方产品行为推断为闭源内部算法。以下是实施选择，不是新功能已实现的声明。原有 ED-R 源码与历史研究保留在下方。全部采用设计借鉴或现有合法依赖，不复制未审查许可证的源码；没有要求 Coding Agent 再查整个上游仓库。

| 模块 | 核心参考 | 采用机制 | 不采用 |
|---|---|---|---|
| Intent | Codex、Claude Code、Anthropic Commerce | 目标/成功条件与路径分离，用户 steering、只读调查与结构化澄清、真实业务约束 | 不依赖旗舰闭源模型；不声称其内部意图算法已知 |
| Context | Codex、Claude、Pi、Oh My Pi、OpenHands | 请求前统一投影、按需检索、保序压缩、历史引用、原始事件与可见视图分离 | 不复制整个 TS/Rust Runtime，不每轮摘要 |
| Planning | Magentic-One、Codex、Claude | 双账本、停滞检测、局部重规划、目标与计划分离 | 不引入多 Agent 组织、不固定每轮额外 LLM |
| Lab | LangSmith/AgentEvals、Langfuse、Phoenix、Inspect AI | 轨迹评测、数据集/实验版本、调试与独立 scorer、失败转回归 | 不部署云平台，不支付 API，保留自研 Lab |
| 补充 | DeepSeek Harness、Hermes、OpenClaw、Antigravity | 事件来源、结构化提问、Skill 恢复、可审阅计划等针对性参考 | 不做整体仿制；无需为每个项目强行找功能 |

## HR-R01 Codex：Goal、Steering 与长任务

**官方公开产品机制**：[Using Goals in Codex](https://developers.openai.com/cookbook/examples/codex/using_goals_in_codex)、[Run long horizon tasks with Codex](https://developers.openai.com/blog/run-long-horizon-tasks-with-codex)。目标以结果、成功条件、验证方式及停止条件描述；计划可调整，用户干预不必抹掉已有效的进展。采用目标契约、revision、独立完成谓词、局部 steering。源码压缩部分见 ED-R02（固定 commit `d073668a`）。不将这些公开行为冒充 Goal 内部源码的完整分析。CartRemedy 落点 `runtime/state.py`、`api.py`、`worker.py`、`verification.py`；plan §5.2–5.3。

## HR-R02 Claude Code：上下文工程与只读规划

**官方工程文章及文档**：[Effective context engineering for AI agents](https://www.anthropic.com/research/effective-context-engineering-for-ai-agents)、[Effective harnesses for long-running agents](https://www.anthropic.com/research/effective-harnesses-for-long-running-agents)、[How Claude Code works](https://code.claude.com/docs/en/how-claude-code-works)。核心是上下文资源有限，保留高价值信息、按需检索、紧凑工具返回、长期任务通过结构化进展恢复。Plan Mode 可先调查再执行。采用业务 evidence refs、分段预算、任务状态保护和按复杂度选择规划；结合现有工具审批强制治理。闭源内部实现不可据此断言。落点 context.py、runtime/loop.py、worker.py、planner.py；plan §5。

## HR-R03 Microsoft Magentic-One：双账本和停滞恢复

**固定源码已读**：Microsoft Agent Framework 的 Magentic 实现 commit `3a3e3137b454fbf08c73897dc1b23f67b40e0ca9`，[`_magentic.py` L108–247](https://github.com/microsoft/agent-framework/blob/3a3e3137b454fbf08c73897dc1b23f67b40e0ca9/python/packages/orchestrations/agent_framework_orchestrations/_magentic.py#L108-L247)，定位 `ORCHESTRATOR_TASK_LEDGER_FACTS_PROMPT`、`ORCHESTRATOR_TASK_LEDGER_PLAN_PROMPT`、`ORCHESTRATOR_PROGRESS_LEDGER_PROMPT`、facts/plan update prompt；L274 `_MagenticTaskLedger`。上游把任务事实和计划与执行进展判断区分开；采用同一 TaskState 的双账本投影、停滞/局部修订，不搬运多 Agent team 或原 prompt。CartRemedy planner.py、governance.py、worker.py；plan §5.5。确定性资源与依赖门禁是本项目自己的业务适配。

## HR-R04 OpenHands：Event Log 到 Model View

**固定源码已读**：`OpenHands/software-agent-sdk` commit `90a8a717588c938855183e1583d4f2c7fdef4935`。

- [`event/base.py` L76–157](https://github.com/OpenHands/software-agent-sdk/blob/90a8a717588c938855183e1583d4f2c7fdef4935/openhands-sdk/openhands/sdk/event/base.py#L76-L157)：`LLMConvertibleEvent`、`events_to_messages`，将可转换事件组合为模型消息，处理同一响应的多个动作。采用可追溯消息分组。
- [`context/condenser/base.py` L16–181](https://github.com/OpenHands/software-agent-sdk/blob/90a8a717588c938855183e1583d4f2c7fdef4935/openhands-sdk/openhands/sdk/context/condenser/base.py#L16-L181)：`CondenserBase.condense/acondense`、`RollingCondenser.condensation_requirement/get_condensation`；区分可延迟的软压缩和硬要求。采用统一 compiler hook、软/硬预算、事件不删与视图替换；不搬运 SDK。落点 context.py、runtime/loop.py、lab.py；plan §5.4。

## HR-R05 Oh My Pi：分层压缩和会话记录

**固定版本设计文档已读**：`can1357/oh-my-pi` commit `c94a106bd29bdacaab03c7b7b76c84c250f0e2aa`，[compaction.md](https://github.com/can1357/oh-my-pi/blob/c94a106bd29bdacaab03c7b7b76c84c250f0e2aa/docs/compaction.md)（L68 起触发、L253 起工具结果清理、L280 起边界与 split-turn、L331 起摘要），[session.md](https://github.com/can1357/oh-my-pi/blob/c94a106bd29bdacaab03c7b7b76c84c250f0e2aa/docs/session.md)（L125 entry taxonomy、L372 compaction、L396 branch_summary）。借鉴先裁剪低价值结果、按完整回合边界压缩及单独记录摘要来源。当前核实的是固定版本设计说明，不声称逐函数阅读全部 TS 实现。CartRemedy 不实现通用会话树，只记录历史起点分支和策略对比。Pi 基础 Loop 与 hook 见 ED-R01。

## HR-R06 DeepSeek Harness：特定机制的补充来源

**固定版本设计文档已读**：`deepseek-ai/deepseek-harness` commit `d87fa15ef2c744cab21b4684eb7bd3d882c36a39`。[compaction.md L9–40](https://github.com/deepseek-ai/deepseek-harness/blob/d87fa15ef2c744cab21b4684eb7bd3d882c36a39/docs/subsystems/compaction.md#L9-L40) 区分 log-only 事件和模型可见替换事件，并记录来源范围；[plan.md L9–31](https://github.com/deepseek-ai/deepseek-harness/blob/d87fa15ef2c744cab21b4684eb7bd3d882c36a39/docs/subsystems/plan.md#L9-L31) 记录规划模式状态与恢复；[user-questions.md L66–106](https://github.com/deepseek-ai/deepseek-harness/blob/d87fa15ef2c744cab21b4684eb7bd3d882c36a39/docs/subsystems/user-questions.md#L66-L106) 定义问题、请求与回答。只取来源事件、结构化提问、持久交互的补充设计；优先沿用 Codex/Claude 的目标与上下文原则。不引入完整插件架构或宣称整体模型排名。

## HR-R07 LangSmith 与 AgentEvals：轨迹和实验

**官方文档**：[Evaluation types](https://docs.langchain.com/langsmith/evaluation-types)。**固定源码已读**：

- `langchain-ai/agentevals` commit `946ad15b9f2ce9bc9843edd2bb773bd07d78ca7e`，[`python/agentevals/trajectory/match.py` L24–112](https://github.com/langchain-ai/agentevals/blob/946ad15b9f2ce9bc9843edd2bb773bd07d78ca7e/python/agentevals/trajectory/match.py#L24-L112)：`create_trajectory_match_evaluator`、自定义参数 matcher、async 入口。采用可组合的轨迹规则；业务必需偏序/参数/禁止动作要严格，合法替代路径不应被固定序列误杀。
- `langchain-ai/langsmith-sdk` commit `290f06a628dffb2ca690e389dc48b629f5623312`，[`python/langsmith/evaluation/_runner.py` L96–137](https://github.com/langchain-ai/langsmith-sdk/blob/290f06a628dffb2ca690e389dc48b629f5623312/python/langsmith/evaluation/_runner.py#L96-L137) `evaluate`，[L545–629](https://github.com/langchain-ai/langsmith-sdk/blob/290f06a628dffb2ca690e389dc48b629f5623312/python/langsmith/evaluation/_runner.py#L545-L629) `ExperimentResultRow`/`ExperimentResults`。借鉴逐 case 结果与实验 ID；本地自研 runner/数据契约不上传数据，不使用云 SDK。CartRemedy lab.py、evaluation/probes、现有 UI；plan §8.3。

## HR-R08 Langfuse：版本化 Dataset、Experiment 与 Score

**官方文档**：[Experiments Data Model](https://langfuse.com/docs/evaluation/experiments/data-model)、[Compare experiments](https://langfuse.com/docs/evaluation/experiments/compare-experiments)。数据集、策略配置、每个 item run、评分和实验对照分离；同一 case 对齐后展示差异。采用本地 dataset digest、strategy digest、逐样本 paired result、失败标签和人工注释；不引入 Langfuse 服务。文档核对，非全仓源码分析。

## HR-R09 Phoenix：调试工作台

**官方资料**：[Phoenix docs](https://arize.com/docs/phoenix/)、[Phoenix](https://arize.com/phoenix/)；Trace、Prompt Playground、Experiment 的交互形态。采用时间线/模型调用详情/用量/并排实验 UI，现有 OpenTelemetry 和 PG 事件足够；不部署 Phoenix，不对闭源 UI 内部机制做推断。Context Inspector 是 CartRemedy 针对自己 compiler 的额外设计，不声称 Phoenix 已实现相同字段。

## HR-R10 Inspect AI：独立评测契约

**官方文档**：[Tasks](https://inspect.aisi.org.uk/tasks.html)、[Scoring](https://inspect.aisi.org.uk/scoring.html)、[Eval Logs](https://inspect.aisi.org.uk/eval-logs.html)。Dataset、Solver、Scorer 分离，日志保留实际尝试。采用 evaluator 独立 oracle、固定 case/策略/预算、失败样本保留、模型与 scorer 分离；不必接入 Inspect runtime。CartRemedy 现有 τ-bench 和产品 probes 是执行基础，不混用两个分数。

## 最新 CartRemedy 证据与定位（168d86b）

| 机制 | 现状与差距 | 当前实施入口 |
|---|---|---|
| Intent/Planning | build_plan 仍是关键词模板；check_dependencies 与 advance_step_on_read 对明确目标不匹配有回退；真实计划推进证据只表明 gather_candidates 完成 | [planner.py](https://github.com/JingleiCui/CartRemedy/blob/168d86b2ddadca5fe8096805d00bce2a4449066f/src/cartremedy/planner.py)、api.py 190–255、runtime/state.py、worker.py execute_turn_runtime |
| Context | 首轮 assemble_context、近期消息选择、_compact_history；没有逐请求来源 manifest 的完整证据 | [runtime/loop.py](https://github.com/JingleiCui/CartRemedy/blob/168d86b2ddadca5fe8096805d00bce2a4449066f/src/cartremedy/runtime/loop.py)、context.py assemble_context、worker.py |
| Worker | 正常 PG API 已投递真实 job；heartbeat 失败仅 break，record/checkpoint/stage 不全受 job fence；取消 job 不等于取消实际执行 | [worker.py](https://github.com/JingleiCui/CartRemedy/blob/168d86b2ddadca5fe8096805d00bce2a4449066f/src/cartremedy/worker.py)、durable.py 274–297、governance.py 137–176/268–330 |
| Medusa | operation_intent 已持久化，正常远端异常 readback 存在；新 Worker 恢复 intent 无 receipt 路径仍需证明 | [governance.py L341–539](https://github.com/JingleiCui/CartRemedy/blob/168d86b2ddadca5fe8096805d00bce2a4449066f/src/cartremedy/governance.py#L341-L539)、adapters/medusa.py |
| Lab | 已支持 turn_started 业务快照隔离重跑；不是任意中间 checkpoint；真实探针未实际断言 fork 返回的库存，fork_status 字段取错 | [lab.py L138–290](https://github.com/JingleiCui/CartRemedy/blob/168d86b2ddadca5fe8096805d00bce2a4449066f/src/cartremedy/lab.py#L138-L290)、probes/t28_t29_affected_regression.py、[证据](evidence/T28/final-affected-regression.json) |
| 发布 | LICENSE 已有，NOTICES 与实际 commerce manifest 不一致；start-ui 前需准备/构建前端 | upstream/manifest.toml、THIRD_PARTY_NOTICES.md、apps/web.sh、scripts/run-local.sh |

上述参考分为固定源码、固定设计文档、官方产品说明三类；没有证据表明复制任何一项就能使 CartRemedy 达到旗舰整体表现。实际策略收益由本轮新评测证明。既有上游研究记录如下，旧 CartRemedy 基线描述只作历史。


本文件为完整可直接替换稿；研究证据与实际实现分开。本节的 commit、文件路径、行号来自本轮 GitHub 实际读取；为研究快照而非安装版本。只摘取机制，不复制长源码。下列行号绑定指定 commit，不随 main 漂移。本轮已读取 CartRemedy 固定 commit 328f4e2 的关键实现；下文末尾记录实际差距。采用代码前核对 LICENSE、NOTICE、子目录许可、资产与依赖；记录复制文件/修改与来源。代码借鉴不能冒充自研。非逐行源码审计，不承诺上游所有机制都适用。

## ED-R01 Pi：运行时与 hooks（T22）

- MIT（已读取根 LICENSE），commit `f47b24b8b015c9c7c7387425cb863da1becd7cd6`。
- [agent-loop.ts](https://github.com/earendil-works/pi/blob/f47b24b8b015c9c7c7387425cb863da1becd7cd6/packages/agent/src/agent-loop.ts#L172-L341)：`runLoop`；入口 `agentLoop` L47、`agentLoopContinue` L80、`runAgentLoop` L111。`streamAssistantResponse` L390，`transformContext` L399–400；`executeToolCalls` L518、顺序 L540、并行 L592；`prepareToolCall` L708、before hook L737、`runToolCall` L814、`finalizeExecutedToolCall` L862 / after hook L873。已读取源码，定位到实际函数。
- 机制：模型调用前集中上下文转换，工具参数准备、执行、结果整理各有边界；串并行调度与生命周期事件可复用同一工具执行链。CartRemedy 保留 Python RunLoop，用现有 provider/context/governance 形成同等边界；不迁移 TS、不默认允许并行写、不让 hook 越权。测试：相同治理检查同时覆盖串/并行、异常仍匹配 call/result、工具失效不进入执行。

## ED-R02 Codex：上下文替换（T22/T26）

- Apache-2.0（根 LICENSE 已读取），commit `d073668a9141b501cb5e84ac8399e251906da919`。
- [compact.rs](https://github.com/openai/codex/blob/d073668a9141b501cb5e84ac8399e251906da919/codex-rs/core/src/compact.rs#L94-L170)：`build_compaction_replacement_history` L94、`assemble_compaction_history` L111、`run_inline_auto_compact_task` L127、`run_compact_task` L150；实现 L257、替换历史 L471–476、`build_compacted_history` L753。机制为压缩后构造替换历史并交由 session 持久化，而非无限 append。采用：protected state 由服务端重建，必要时才压缩可丢弃历史，保存版本与指纹。不要将 Codex 摘要协议直接用于 Ollama。
- [官方 App Server 设计](https://openai.com/index/unlocking-the-codex-harness/)：Thread/Turn/Item 的应用边界作为概念参考，不宣称本项目实现同协议。现有 SSE/审批事件优先复用。

## ED-R03 Hermes：上下文与事实记忆（T22/T27）

- MIT（根 LICENSE 已读取），commit `1db9d345cc8540b68fd57f3eee1e7a5c403a8753`。
- [context_compressor.py](https://github.com/NousResearch/hermes-agent/blob/1db9d345cc8540b68fd57f3eee1e7a5c403a8753/agent/context_compressor.py#L397-L594)：`StaleHeldHistory` L397、`_archive_watermark_for` L407、`stamp_db_persisted_markers` L439、`drop_shadowed_checkpoints` L477、`salvage_grown_transcript` L553。该文件很大；本轮确认了这些函数与持久化/压缩相关的入口，不将所有压缩细节认定已审计。采用原始证据引用、陈旧 checkpoint 识别、历史压缩与持久状态分离；核心算法由 ED-1 明确，不让实现者通读5054行。
- [memory_tool.py](https://github.com/NousResearch/hermes-agent/blob/1db9d345cc8540b68fd57f3eee1e7a5c403a8753/tools/memory_tool.py#L84-L172)：`_gate_or_stage` L84、`_apply_write_gate` L131、`_validate_single_op` L143；`memory_tool` L222、`_memory_tool` L250、`apply_memory_pending` L356。采用写门禁/待审核/校验/应用分离；PG owner/version/consent/TTL 是 CartRemedy 自有适配设计。禁止未经授权记忆写入。

## ED-R04 Hermes：Skill 治理（T27）

- 同 ED-R03 commit/MIT。[skill_manager_tool.py](https://github.com/NousResearch/hermes-agent/blob/1db9d345cc8540b68fd57f3eee1e7a5c403a8753/tools/skill_manager_tool.py#L50-L216)：`_guard_agent_created_enabled` L50、`_security_scan_skill` L65、`_skill_mutation_lock` L110、`_validate_frontmatter` L166、内容大小校验 L208；文件路径校验 L395、`_guarded_write` L435、`_create_skill` L500、`_edit_skill` L541。采用路径/元数据/内容校验、受控更新、写门禁；CartRemedy 添加隔离评测和 active pointer/版本撤回，不声称这些是 Hermes 原样功能。避免直接执行自动生成技能脚本。

## ED-R05 Anthropic Commerce：领域工具与 grounding（T20/T22/T24/T28）

- Apache-2.0（根 LICENSE 已读取），commit `fdb88e34c4e414671fc87a5df2018ebe3bf1e81d`；此为研究快照，**不替换现有已锁定 Retail revision**。
- [execution.py](https://github.com/anthropics/commerce-agents/blob/fdb88e34c4e414671fc87a5df2018ebe3bf1e81d/commerce-common/commerce_common/execution.py#L175-L330)：`BaseToolExecutor` L179、`execute` L287、`dispatch` L298、`_load_skill` L318；`InvalidArguments` L51、`parse_argument` L77、`clamp_limit` L135、`contracts_by_name` L170。采用 schema/参数验证、统一 dispatch、技能按需加载、结果规范化与领域错误处理。现有治理已验证则保留，不重写审批。产品高层能力可以组合只读接口，官方 benchmark 不可换工具。
- [grounding.py](https://github.com/anthropics/commerce-agents/blob/fdb88e34c4e414671fc87a5df2018ebe3bf1e81d/commerce-common/commerce_common/grounding.py#L84-L116)：`GroundingRule.inputs`、`first_forced_tool`。参考按领域条件保证前置证据的规则接口；不复制英文关键词判断，不将特定任务答案硬编码。权限由 host 决定。
- [prompt_assembly.py](https://github.com/anthropics/commerce-agents/blob/fdb88e34c4e414671fc87a5df2018ebe3bf1e81d/commerce-common/commerce_common/prompt_assembly.py#L34-L124)：`build_system_blocks` L42、`context_message` L65、`build_request_messages` L90；工具 cache control L82 是 Claude-specific，不假设 Ollama 同样支持。采用静态规则与动态上下文的组织，不复制 provider 特定缓存标记。
- [Context Engineering](https://www.anthropic.com/research/effective-context-engineering-for-ai-agents)、[Advanced Tool Use](https://www.anthropic.com/research/advanced-tool-use)、[Building Effective Agents](https://www.anthropic.com/research/building-effective-agents)：概念参考，非源码；按需证据、清晰工具契约、按复杂度选择 Agent/Workflow。

## ED-R07 SQLAlchemy/Alembic：正式数据面（T25-A）

- [SQLAlchemy asyncio](https://docs.sqlalchemy.org/en/20/orm/extensions/asyncio.html)、[Alembic tutorial](https://alembic.sqlalchemy.org/en/latest/tutorial.html)、[psycopg async](https://www.psycopg.org/psycopg3/docs/advanced/async.html)。直接采用成熟依赖及其官方 API：AsyncEngine/async_sessionmaker/AsyncSession 事务、migration revision。版本在 PG 探针锁定；本轮未读取它们的源码或逐项许可证，禁止编造版本。一个并发任务一个 session，模型调用不跨事务；使用短事务/CAS/unique。plan §3 是具体实现契约。

## ED-R08 PostgreSQL：并发与隔离（T25-A/B/T23）

- 官方 [SELECT / locking clause](https://www.postgresql.org/docs/current/sql-select.html)、[transaction isolation](https://www.postgresql.org/docs/current/transaction-iso.html)、[explicit locking](https://www.postgresql.org/docs/current/explicit-locking.html)、[row security](https://www.postgresql.org/docs/current/ddl-rowsecurity.html)、[NOTIFY](https://www.postgresql.org/docs/current/sql-notify.html)。使用数据库原生能力而不是自制锁服务。SKIP LOCKED 仅用于 queue claim，非通用一致性查询；数据库时间租约 + 单调 epoch，实际 effect 事务再验证；远端副作用另行对账。PG 版本目标见 plan，锁定后按对应版本官方文档核对。具体事务与测试见 plan §6。

## ED-R09 pgvector：混合检索（T21）

- pgvector-python MIT（LICENSE.txt 已读取），commit `a8b64959d39fd3d5cd8baa8786a1c1ee379b2d82`。
- [rrf.py](https://github.com/pgvector/pgvector-python/blob/a8b64959d39fd3d5cd8baa8786a1c1ee379b2d82/examples/hybrid_search/rrf.py#L25-L49)：两个 CTE，embedding `<=>` 距离排序，`ts_rank_cd` 文本排序，FULL OUTER JOIN 后按倒数排名加权。可直接使用 RRF 思想与 pgvector 客户端库，保留项目既有真正 BM25；该上游示例全文检索不是 BM25。增加 owner/version 过滤、更新原子性与引用。
- [pgvector](https://github.com/pgvector/pgvector)：HNSW/精确搜索、过滤注意事项；具体部署扩展版本待实际镜像锁定。禁止把 ANN 当完全准确的检索。

## ED-R10 文档解析：避免未经核实的 RAGFlow 源码依赖（T21）

- RAGFlow 研究快照 `692a5a950a5791b2ea9e34fd4ee91314d546f63c`；[README](https://github.com/infiniflow/ragflow/blob/692a5a950a5791b2ea9e34fd4ee91314d546f63c/README.md) 可读取。本轮尝试 `rag/flow/parser/parser.py`、`deepdoc/parser/pdf_parser.py`、`rag/app/naive.py` 均返回 404，不能作为已验证源码位置。仅参考其文档处理产品思路，不要求 Coding Agent 搜整仓或搬重型系统。直接用成熟 [pypdf text extraction](https://pypdf.readthedocs.io/en/stable/user/extract-text.html) 与现有 BM25/embedding；实现契约已在 plan §4 给出。解析器版本/许可证在实际依赖锁定时核对，扫描件明确降级。

## ED-R11 Temporal：重试边界（T23/T25-B）

- samples-python MIT（根 LICENSE 已读取），commit `4ae07500a3ae17f7a6dc7b6ff19e7257343ff863`。
- [hello_activity_retry.py](https://github.com/temporalio/samples-python/blob/4ae07500a3ae17f7a6dc7b6ff19e7257343ff863/hello/hello_activity_retry.py#L20-L47)：`compose_greeting` L20、`GreetingWorkflow.run` L31、Activity timeout 与 `RetryPolicy` L41–42。明确工作流与实际活动、活动超时/重试边界。参考 [Activity definition](https://docs.temporal.io/activity-definition) 的幂等原则；不引入完整 Temporal 服务器，本项目 PG 状态机和副作用事务有清晰范围。不能把 Temporal 的内部保证直接宣称为自建系统保证。

## ED-R12 Medusa：真实业务工作流（T24）

- commit `aacab0037cf8fdf1f1c9c93acae643c66a93688c`（develop 研究快照）。根 LICENSE 明确**仅非 Enterprise 材料为 MIT**；Enterprise 另有许可证。采用社区版官方稳定 release，逐项核对所用模块、资产。
- [store carts complete route](https://github.com/medusajs/medusa/blob/aacab0037cf8fdf1f1c9c93acae643c66a93688c/packages/medusa/src/api/store/carts/%5Bid%5D/complete/route.ts#L13-L50)：`POST` L13，`completeCartWorkflowId` L20，检查 `transaction.hasFinished()` L25；说明订单提交需由业务 workflow 完成、不能直接修改库。
- [admin inventory location levels route](https://github.com/medusajs/medusa/blob/aacab0037cf8fdf1f1c9c93acae643c66a93688c/packages/medusa/src/api/admin/inventory-items/%5Bid%5D/location-levels/route.ts#L11-L45)：`POST` L11、`createInventoryLevelsWorkflow` L20–21、`GET` L40。它证明存在该 create/list 路由，不证明所有库存调整、幂等、售后 API 均可用。部署版本的精确方法、路径和 schema 从 [官方文档](https://docs.medusajs.com/) 与实际 OpenAPI/探针锁定；不虚构接口。T24 使用官方 HTTP API、服务端业务版本及真实独立读回，不复用 Retail 业务真值。

## ED-R13 Langfuse / Agent Improvement Loop（T26/T29）

- Langfuse commit `ada0a303a18b81ca50d337a491ba1266b1fe08c9`，已读取 [README](https://github.com/langfuse/langfuse/blob/ada0a303a18b81ca50d337a491ba1266b1fe08c9/README.md#L75-L89)：OpenTelemetry trace、prompt/skill 版本、datasets/experiments、metrics。只确认公开功能说明，未逐文件审计实现/许可证，不 vendoring。直接用 [OpenTelemetry Python](https://opentelemetry.io/docs/languages/python/) SDK 作为轻量本地 instrumentation；不部署全套 Langfuse 服务。参考 [OpenAI Agent Improvement Loop](https://developers.openai.com/cookbook/examples/agents_sdk/agent_improvement_loop) 的 trace→诊断→开发集回归→策略推广。CartRemedy checkpoint fork 是自定义隔离执行，不宣称源自 Langfuse 实际 fork 源码。

## 复用边界

直接依赖：SQLAlchemy/Alembic/psycopg/pgvector/pypdf/现有检索库/OTel、Medusa 官方服务、既有 Retail 和 τ-bench；跨语言参考 Pi/Codex，机制适配不复制整个运行时。上述研究快照不是上游升级授权。对每个引入的实际依赖/复制文件记录锁定版本、许可证和 attribution；未核实的项目不要求源码复用。任务的源码研究到此有明确入口，Coding Agent 只需核对与实现有关的函数、实际项目签名及可运行接口。


## 历史复用与辅助参考（保持原始项目边界）

- [Anthropic Retail README](https://github.com/anthropics/commerce-agents/blob/main/examples/retail/README.md)、[Backend contracts](https://github.com/anthropics/commerce-agents/blob/main/docs/backends.md)：使用既有上游 pin 的双端 UI、fixtures、业务契约；来源以项目 manifest 和 T01 为准，不替换 pin。
- [τ-bench](https://github.com/sierra-research/tau2-bench)、[自定义 Agent](https://github.com/sierra-research/tau2-bench/tree/main/examples/agents)：官方数据、环境及评价器；T03/T16/T19 实测本地协议。产品与 benchmark 不共享业务数据库，不读取隐藏目标。
- [Ollama Qwen3.5](https://ollama.com/library/qwen3.5)、[Ollama 文档](https://docs.ollama.com/)：模型及原生工具协议；实际 digest、解析故障与恢复见 T02/T18。
- [OpenClaw Session](https://github.com/openclaw/openclaw/blob/main/docs/concepts/session.md)、[Cron](https://github.com/openclaw/openclaw/blob/main/docs/cli/cron.md)：主动任务与会话的公开概念参考，不引入完整 Gateway。
- [MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk)：继续保留既有本地只读工具，权限由 host 强制。Claude Code、Cursor、OpenHands、Grok Build 未开放或未核实的实现不作为已知源码，不要求重研。

## CartRemedy 当前源码核查（2026-12-16）

固定提交 [328f4e2](https://github.com/JingleiCui/CartRemedy/commit/328f4e293c9854bf08985be42fbaedd00d39d02b)。已读取以下文件，不声称全面审计或运行本地环境。采用机制的验收以 plan/tasks 为准。

| 机制 | 实际源文件 | 观察及接下来的处理 |
|---|---|---|
| 正式存储与 Adapter 选择 | [cli.py L44–77](https://github.com/JingleiCui/CartRemedy/blob/328f4e293c9854bf08985be42fbaedd00d39d02b/src/cartremedy/cli.py#L44-L77)、[pyproject.toml](https://github.com/JingleiCui/CartRemedy/blob/328f4e293c9854bf08985be42fbaedd00d39d02b/pyproject.toml) | serve 直接构建 Storage(path) 与 Retail；依赖未列 PG 驱动/ORM/迁移。必须先真正接入正式 PG 数据面与 backend 选择。 |
| PG 事务及租约 | [postgres.py L66–141](https://github.com/JingleiCui/CartRemedy/blob/328f4e293c9854bf08985be42fbaedd00d39d02b/src/cartremedy/storage/postgres.py#L66-L141) | 部分 DDL + claim/commit_receipt_with_fence；客户端时间、初次插入竞争风险，fence 仅见于回执提交方法。不能证明实际效果事务受保护。T25-A/B 补齐。 |
| Agent 计划和上下文 | [api.py L146–274](https://github.com/JingleiCui/CartRemedy/blob/328f4e293c9854bf08985be42fbaedd00d39d02b/src/cartremedy/api.py#L146-L274)、[planner.py](https://github.com/JingleiCui/CartRemedy/blob/328f4e293c9854bf08985be42fbaedd00d39d02b/src/cartremedy/planner.py) | build_plan/local_replan 已调用，plan 保存至 task；run_turn 未显式接收 plan。build_plan 有关键词模板，local_replan 按 action_type 过滤、缺失依赖被移除。T22 重点验证和补齐真实任务推进。 |
| 自动恢复 | [durable.py L90–143](https://github.com/JingleiCui/CartRemedy/blob/328f4e293c9854bf08985be42fbaedd00d39d02b/src/cartremedy/durable.py#L90-L143) | 无回执中断任务被转 partial；等待任务暂停；有回执路径根据 pending plan 判定，不是完整自动调度和独立目标验证。T23 补齐，不否定现有显式续接。 |
| 业务适配 | [medusa.py](https://github.com/JingleiCui/CartRemedy/blob/328f4e293c9854bf08985be42fbaedd00d39d02b/src/cartremedy/adapters/medusa.py)、[T24](evidence/T24/README.md) | Store/Admin HTTP Adapter 与 MockTransport 契约；正常 serve 未选择 Medusa，真实服务未测。T24 实际接入。 |
| Skills | [skills.py](https://github.com/JingleiCui/CartRemedy/blob/328f4e293c9854bf08985be42fbaedd00d39d02b/src/cartremedy/skills.py)、[skill_candidates.py L57–131](https://github.com/JingleiCui/CartRemedy/blob/328f4e293c9854bf08985be42fbaedd00d39d02b/src/cartremedy/skill_candidates.py#L57-L131) | 候选有回归/激活/撤回接口，api.py 使用默认 builtin SkillRegistry；尚未证明 active_for 进入正常模型上下文。T27 验证。 |
| Lab | [lab.py L115–180](https://github.com/JingleiCui/CartRemedy/blob/328f4e293c9854bf08985be42fbaedd00d39d02b/src/cartremedy/lab.py#L115-L180) | fork_task 复制当前 SQLite 文件、创建新 task 并真实重执行；不能由此证明历史 checkpoint 快照恢复及 WAL 一致性。T26 补齐 PG 隔离。 |

这些是定向审查，不需要 Coding Agent 再全仓阅读上游。其他未核验内部接口在实现当前任务时定向检查。原始研究编号 R01–R05 的历史探针仍见 T01–T03；ED-R 编号仅用于本轮源码机制。

## 最新精确设计的源码映射（基线 2ec7d25）

本节补充前文 HR-R/ED-R，不重复搜集项目数量。最新仓库 [2ec7d25](https://github.com/JingleiCui/CartRemedy/commit/2ec7d25801427456ff1bfd528bd1246547f4bb67) 已读取关键源文件与报告。再次从固定 commit 核对 Codex compact.rs 94–170、Pi agent-loop.ts 390–430、Magentic-One _magentic.py 108–247、AgentEvals match.py 24–111 的具体实现；其他公开参考保留原已核实边界，不声称新做全仓逐行研究。以下仅借鉴设计，不搬运上游源码，不因品牌/国家直接评估模型排名。

| 首要机制 / 已核对位置 | 具体机制（上游） | CartRemedy 确定的落点与区别 |
|---|---|---|
| Codex [`build_compaction_replacement_history` / `assemble_compaction_history`](https://github.com/openai/codex/blob/d073668a9141b501cb5e84ac8399e251906da919/codex-rs/core/src/compact.rs#L94-L170) | 从当前 world state 构建初始 context，分离 prefix 与更新后的 context，再放回 compacted history | worker.py 不重复旧拼接；context_compiler.py 的 L0–L5 单一来源、原始 history 与 compiled view 分离；不复制 Rust 实现；plan §13.5 |
| Pi [`streamAssistantResponse`](https://github.com/earendil-works/pi/blob/f47b24b8b015c9c7c7387425cb863da1becd7cd6/packages/agent/src/agent-loop.ts#L390-L430) | `transformContext` 在 convertToLlm/实际请求前执行，带取消 signal | runtime/loop.py 使用统一 compiler hook，在发送前冻结 messages/schemas、验证 digest；不新增第二个 Runtime |
| Claude Code 官方 Context Engineering、Harnesses（HR-R02） | 按需信息获取、紧凑工具结果、长期任务进展持久化；是公开工程原则，不等同内部源码 | L3 证据/Skill/能力选择、`read_tool_page` 按需获取；业务资源版本由 host 校验 |
| OpenHands `events_to_messages` 与 `RollingCondenser`（HR-R04） | 事件日志转换模型消息，区分软/硬压缩 | 原始事件不丢；完整 tool group 与来源 refs；soft/hard budgets；Replay 验证实际投影 |
| Oh My Pi 固定设计（HR-R05） | 分级压缩、完整回合边界、归档来源 | C1–C3 与 source IDs；不建通用会话树 |
| Magentic-One [`ORCHESTRATOR_TASK_LEDGER_FACTS_PROMPT`、`PLAN_PROMPT`、`PROGRESS_LEDGER_PROMPT`](https://github.com/microsoft/agent-framework/blob/3a3e3137b454fbf08c73897dc1b23f67b40e0ca9/python/packages/orchestrations/agent_framework_orchestrations/_magentic.py#L108-L247) | 给定/核实、待查、待计算、猜测分离；规划与进展/循环判断分开，停滞后更新事实和计划 | 单 Agent 结构化候选、双账本共享 TaskState、进展签名与事件触发局部重规划；使用确定性业务谓词，不复制多智能体编排与上游 prompt |
| Codex Goal / Claude Plan Mode（HR-R01/02） | 明确结果、成功条件、用户干预、调查与执行分离（公开机制） | typed Goal Contract、原生 `propose_task_contract` 单候选；无权写入；host 约束和审批；不声称复刻闭源模型意图算法 |
| AgentEvals [`create_trajectory_match_evaluator`](https://github.com/langchain-ai/agentevals/blob/946ad15b9f2ce9bc9843edd2bb773bd07d78ca7e/python/agentevals/trajectory/match.py#L24-L111) | strict/unordered/subset/superset 匹配，可自定义每工具参数匹配 | 轨迹偏序、资源/参数谓词与独立业务 oracle 分离；不强迫唯一合法工具路径；严格 Scorer 不接受 caller 自评布尔 |
| LangSmith [`ExperimentResultRow` / `ExperimentResults`](https://github.com/langchain-ai/langsmith-sdk/blob/290f06a628dffb2ca690e389dc48b629f5623312/python/langsmith/evaluation/_runner.py#L545-L629)、Langfuse/Phoenix/Inspect AI（HR-R07–10） | 按样本记录实验，独立 scorer，Trace 及可视对照 | PG scoped versioned cases/runs/sample results、独立沙箱、实验 UI、人工 annotation；不依赖云端、不部署三套平台 |
| DeepSeek Harness（HR-R06） | 固定设计文档的事件来源/结构化问题 | 仅补充 source refs、question id/revision；不作为主架构或引入其 Runtime |

### 当前仓库必须修改的准确入口

| 现有文件/函数（固定提交） | 证据与本轮决策 |
|---|---|
| [intent.py](https://github.com/JingleiCui/CartRemedy/blob/2ec7d25801427456ff1bfd528bd1246547f4bb67/src/cartremedy/intent.py)：`apply_intent_update`、`detect_complexity` | 实际 deterministic，所有 open question 被任意文本标 answered、删目标仍追加 base_goal。保留合法快路径；Worker 原生候选与严格差量按 §13.3 |
| [api.py L141–244](https://github.com/JingleiCui/CartRemedy/blob/2ec7d25801427456ff1bfd528bd1246547f4bb67/src/cartremedy/api.py#L141-L244)、[runtime/provider.py](https://github.com/JingleiCui/CartRemedy/blob/2ec7d25801427456ff1bfd528bd1246547f4bb67/src/cartremedy/runtime/provider.py) | API 直接规则+模板；真实 `ModelRequest`/`ProposedCall` 可支持 native function 候选，无需另接 LLM 框架；注意 think 重试实际输出预留 |
| [planner.py](https://github.com/JingleiCui/CartRemedy/blob/2ec7d25801427456ff1bfd528bd1246547f4bb67/src/cartremedy/planner.py)：`validate_plan_candidate`、`build_plan`、`check_dependencies`、`derive_progress` | 有校验器但已检查正常调用链仍 build_plan；无 pending 同类/缺 target 的边界，goal_ids 仅最后一项；模板中库存多资源可能生成补货步骤。按 §13.4 强化真实模型候选、资源证据和停滞签名 |
| [governance.py L106–215](https://github.com/JingleiCui/CartRemedy/blob/2ec7d25801427456ff1bfd528bd1246547f4bb67/src/cartremedy/governance.py#L106-L215) | `Controller.schemas` 现有 role/selected，`_read_page` 已按 call_id 查当前 task trace；`_advance_plan_on_read` 主要 status+args 绑定，尚需 actual returned data 与 predicate；复用入口 |
| [worker.py L100–158](https://github.com/JingleiCui/CartRemedy/blob/2ec7d25801427456ff1bfd528bd1246547f4bb67/src/cartremedy/worker.py#L100-L158)、[context_compiler.py](https://github.com/JingleiCui/CartRemedy/blob/2ec7d25801427456ff1bfd528bd1246547f4bb67/src/cartremedy/context_compiler.py)、[runtime/loop.py L84–217](https://github.com/JingleiCui/CartRemedy/blob/2ec7d25801427456ff1bfd528bd1246547f4bb67/src/cartremedy/runtime/loop.py#L84-L217) | 旧 prompt+新 protected block 重复；history 被编译视图替换；schema 多次读取；归档 stub 缺 call ref；估算非实际上界；重复 fingerprint 直接停。按 §13.5 与 progress hook 修复 |
| [verification.py](https://github.com/JingleiCui/CartRemedy/blob/2ec7d25801427456ff1bfd528bd1246547f4bb67/src/cartremedy/verification.py) | CatalogGoal 只需确认任一商品、库存合计等有限 verifier；不能覆盖所有组合目标；按 §13.4 增加真实资源映射和独立完成谓词 |
| [governance.py L390–530](https://github.com/JingleiCui/CartRemedy/blob/2ec7d25801427456ff1bfd528bd1246547f4bb67/src/cartremedy/governance.py#L390-L530) | 先 expiry/version 再 prior_intent，可能拦截已发生远端效果的恢复；早退 checkpoint 与 worker/入队边界见 R1。不是重新写整个事务系统 |
| [lab.py L315–508](https://github.com/JingleiCui/CartRemedy/blob/2ec7d25801427456ff1bfd528bd1246547f4bb67/src/cartremedy/lab.py#L315-L508)、[api.py L467–493](https://github.com/JingleiCui/CartRemedy/blob/2ec7d25801427456ff1bfd528bd1246547f4bb67/src/cartremedy/api.py#L467-L493) | scorer 接收 caller 的布尔，首异常误分类已恢复错误，JSON 存储全局且覆盖同 ID，merchant role 不代表 owner scope；按 §13.6 使用小型 PG 数据模型与现有队列 |
| [gate_f_harness_eval.py](https://github.com/JingleiCui/CartRemedy/blob/2ec7d25801427456ff1bfd528bd1246547f4bb67/probes/gate_f_harness_eval.py)、[harness-v2-comparison.json](https://github.com/JingleiCui/CartRemedy/blob/2ec7d25801427456ff1bfd528bd1246547f4bb67/docs/evidence/T29/harness-v2-comparison.json) | partial+非空 pass；两策略各1 succeeded、1 waiting_user、2 partial；输入 +11.04%。保留旧 smoke，不宣称严格100%或优越性；evaluation §7.4–7.6 |
| [Context screenshot](https://github.com/JingleiCui/CartRemedy/blob/2ec7d25801427456ff1bfd528bd1246547f4bb67/docs/evidence/T30/screenshots/lab-context-inspector-pg.png)、[Experiments screenshot](https://github.com/JingleiCui/CartRemedy/blob/2ec7d25801427456ff1bfd528bd1246547f4bb67/docs/evidence/T30/screenshots/lab-experiments-pg.png) | 实际页面主要原始 JSON，已亲自查看图片；按 §13.6.3 做可操作工作台，保留旧 UI shell，非单纯美化 |

研究结论转化为 §13 明确协议；Coding Agent 只需按任务定位相关源码及实现，不再次浏览所有旗舰仓库。未实测的新机制必须按真实结果更新 architecture/evidence，不能把上游能力直接等同于 CartRemedy 实现。


---

## 最新补充：领域协议复用与 Agent Lab（96f4c87，2026-12-17）

本轮不再扩展研究对象数量，采用已经核实的上游机制与最新实际源码，以下为设计采用决策而非复制代码。已有固定 commit/函数位置见 HR-R01–10、ED-R01–13 和上一轮映射。Claude Code 为闭源产品，依据公开文档，不声称内部源码。LangSmith/Langfuse/Phoenix 为观测评测系统，不声称它们是基础模型。DeepSeek Harness 仅补充事件投影/澄清设计；无需复刻其运行时。

| 来源（已核实入口） | 值得采用的机制 | CartRemedy 本轮明确实现 | 不采用 |
|---|---|---|---|
| [Pi agent-loop.ts](https://github.com/earendil-works/pi/blob/f47b24b8b015c9c7c7387425cb863da1becd7cd6/packages/agent/src/agent-loop.ts)，runLoop/transformContext/tool hooks | 通用 runtime 生命周期与扩展点 | 领域 registry + Controller/Worker统一生命周期，新增 adapter 不改通用 loop | 多套领域 Agent loop、复制 TypeScript 框架 |
| [Claude Code how it works](https://code.claude.com/docs/en/how-claude-code-works)、[context engineering](https://www.anthropic.com/engineering/effective-context-engineering-for-ai-agents) | 工具与模型上下文管理、按需发现 | 仅当前角色和阶段的合法领域 schema、typed evidence lookup、少量候选调用 | 推测闭源内部实现、无条件加载全部工具 |
| [Codex compact.rs](https://github.com/openai/codex/blob/d073668a9141b501cb5e84ac8399e251906da919/codex-rs/core/src/compact.rs)，build_compaction_replacement_history；OpenHands HR-R04 | 原始历史与模型投影视图、上下文重建 | 完整原始事件、可授权引用、结构化查找、真实请求digest/回放 | 反复追加全文摘要、宣称新策略一定省Token |
| Magentic-One HR-R03（已核实 _magentic.py） | 任务账本、进展账本、停滞与重规划 | 共享 TaskState，canonical verified facts/receipts 签名、局部修订 | 多智能体协调框架 |
| [Anthropic Commerce Agents execution.py](https://github.com/anthropics/commerce-agents/blob/fdb88e34c4e414671fc87a5df2018ebe3bf1e81d/commerce-common/commerce_common/execution.py) 与 grounding.py | 领域工具、grounding、业务执行边界 | 以实际 tool/resource/version/approval/receipt 匹配每个计划 step；库存之外不降低门禁 | 直接让模型写DB或自授权 |
| [LangSmith evaluation types](https://docs.langchain.com/langsmith/evaluation-types) + 已核实 AgentEvals trajectory/match.py (HR-R07) | dataset 实验与 baseline 比较，轨迹评价独立 | 统一 Oracle registry，case-level 两策略比较，允许等价工具路径，独立结果核验 | LangSmith SaaS、只用LLM judge评估状态 |
| [Langfuse good trace](https://langfuse.com/docs/observability/best-practices)、[Experiments via UI](https://langfuse.com/docs/evaluation/experiments/experiments-via-ui) | observation→trace→session 层级、版本/模型/请求 metadata，逐项并排与 trace side panel | run/case/request关联、比较表+同屏轨迹、配置/版本差值、失败筛选、保存评审 | 整套部署、伪造父子 span 或延迟 |
| [Arize Phoenix](https://arize.com/docs/phoenix/)、[Inspect AI eval logs](https://inspect.aisi.org.uk/eval-logs.html) | 调试/回放与独立评分协议 | 原始事件追溯、真实 replay/fork、typed oracle、未评分明确显示 | 接入付费观测平台、自动激活策略 |

上述公开设计资料于本轮核对；新增 UI 参考是设计综合，不是声称逐行研究产品前端内部代码。统一领域 registry、typed lookup 与多 Oracle 是 CartRemedy 基于垂直业务的自有技术设计，不能将它们归称某旗舰产品的内部算法。当前 upstream/manifest 和第三方归属不需重选许可证。

### 实际源码与证据映射（固定 96f4c87）

| 入口 | 已确认行为 | 具体采用/修复 |
|---|---|---|
| [task_contract.py L22–260](https://github.com/JingleiCui/CartRemedy/blob/96f4c8751e6f452ab91a50f3933be8b8ffc4403a/src/cartremedy/task_contract.py#L22-L260) | inventory_stock/unresolved，真实 Provider complete native candidate，规则校验数量和资源 | 复用通用候选和预算；按可信类型化 adapter 扩展，不新建模型服务 |
| [worker.py L92–345](https://github.com/JingleiCui/CartRemedy/blob/96f4c8751e6f452ab91a50f3933be8b8ffc4403a/src/cartremedy/worker.py#L92-L345) + [governance.py L263–334](https://github.com/JingleiCui/CartRemedy/blob/96f4c8751e6f452ab91a50f3933be8b8ffc4403a/src/cartremedy/governance.py#L263-L334) | structured_inventory 特判、模型结构化写仅 manage_inventory | registry dispatch/ready effect/审批回读；必须保留 fenced 事务 |
| [commerce.py L274–435](https://github.com/JingleiCui/CartRemedy/blob/96f4c8751e6f452ab91a50f3933be8b8ffc4403a/src/cartremedy/adapters/commerce.py#L274-L435) | quote总额含运费、真实 cart/order/inventory；aftercare政策和条件回退 | 复用 `_checkout_quote`、`_aftercare_quote`、真实 order/disposition，独立 Oracle 不依赖模型文本 |
| [merchant.py L46–85](https://github.com/JingleiCui/CartRemedy/blob/96f4c8751e6f452ab91a50f3933be8b8ffc4403a/src/cartremedy/adapters/merchant.py#L46-L85) | listings全量或单SKU、safe SQL/structured rows/version | 名称绑定、typed lookup、聚合 verifier，不绕过 AST 安全 |
| [context_compiler.py](https://github.com/JingleiCui/CartRemedy/blob/96f4c8751e6f452ab91a50f3933be8b8ffc4403a/src/cartremedy/context_compiler.py)、[governance.py L206–231](https://github.com/JingleiCui/CartRemedy/blob/96f4c8751e6f452ab91a50f3933be8b8ffc4403a/src/cartremedy/governance.py#L206-L231) | C2 preview/ref、1000字符分页、实际长任务round_limit/partial | 从授权完整事件提取typed lookup，留原始分页与来源，独立名称目标完成 |
| [strict_scoring.py](https://github.com/JingleiCui/CartRemedy/blob/96f4c8751e6f452ab91a50f3933be8b8ffc4403a/src/cartremedy/strict_scoring.py)、[lab_store.py](https://github.com/JingleiCui/CartRemedy/blob/96f4c8751e6f452ab91a50f3933be8b8ffc4403a/src/cartremedy/lab_store.py) | inventory strict、PG单case两策略、SQLite隔离 | Oracle union、多case、frozen dataset和独立结果、synthetic shopping隔离权限 |
| [workspace.tsx L565–736](https://github.com/JingleiCui/CartRemedy/blob/96f4c8751e6f452ab91a50f3933be8b8ffc4403a/apps/overlay/workspace.tsx#L565-L736)、[真实截图](https://github.com/JingleiCui/CartRemedy/tree/96f4c8751e6f452ab91a50f3933be8b8ffc4403a/docs/evidence/T26/r4-browser) | LabPanel普通表单；context图无manifest；实际实验/审核已实现 | 全宽Lab工作台、真实数据映射/DOM断言；详见 plan §14.5 与 reference HTML |

完整实施规范见 plan §14；无需 Coding Agent 重查上游仓库，除非发现实际版本不兼容；不能以参考项目名称替代本项目的真实调用链验证。
