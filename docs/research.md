# CartRemedy 源码研究与复用依据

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
