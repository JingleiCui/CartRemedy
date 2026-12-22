# CartRemedy — 实际系统架构

本文件保留 [e558d0e](https://github.com/JingleiCui/CartRemedy/commit/e558d0eb7eaa8555ca005b8787fe3e68bb6d93f2) 的历史架构与截至 [690e224](https://github.com/JingleiCui/CartRemedy/commit/690e224906e034e0f73a174746803c8c60f980c6) 的生产深化记录。§5 保留原复核；§5.7 记录最新472fcf7的实际源码与证据差距；§5.2 独立复核 [d0ae669](https://github.com/JingleiCui/CartRemedy/commit/d0ae669a959ba40def911dad2cebce9b97a68632) 最新源码/证据，列出实际实现与计划间的差距；目标设计见 [plan](plan.md)，唯一任务状态见 [tasks](tasks.md)，独立验收见 [evaluation](evaluation.md)。保留历史证据，不把拟实现能力写成完成事实。

## 1. 当前正式架构与调用链

Shopping Storefront 与 Merchant Portal 通过同一 FastAPI 接入共享 Retail 业务状态；Agent Lab 由 Merchant 进入独立全宽工作台。两端保留上游 Retail design tokens 和共享组件；`apps/web.sh` 将受版本管理的 overlay 应用到 pinned upstream 的可复现副本，原 checkout 不修改。正式环境为 PostgreSQL 17 + pgvector；SQLite 用于显式 lite、历史回归和 Lab 隔离样本。Ollama 在本机运行，API 与一个或多个独立 Worker 分进程运行。Medusa 是另一独立业务后端，不与 Retail 双写。

```mermaid
flowchart TD
    S[Shopping] --> A[FastAPI / server-side principal]
    M[Merchant] --> A
    L[Agent Lab] --> A
    A --> Q[PostgreSQL durable job queue]
    Q --> W[Independent worker / lease and fence]
    W --> T[TaskState / intent / plan / context]
    T --> R[Agent Loop and Ollama Provider]
    R --> C[Controller / scoped tools]
    C --> B[Retail local transaction or Medusa API]
    B --> V[Receipt and independent verification]
    V --> E[Persisted events / SSE / UI]
    T --> K[Scoped knowledge / memory / skills]
    L --> D[PG datasets and experiment control]
    D --> Q
    W --> I[Isolated Retail SQLite samples]
    I --> O[Independent observations / scores]
    O --> D
```

上图描述已存在的主要组件关系。库存、采购、售后、分析四领域统一合同及评分已在 e558d0e 记录真实接入；其余业务保留既有路径，不宣称全部15类都使用同一原生合同。正式业务与 Lab 沙箱走同一 Runtime 的不同存储/权限边界。

| 组件 | 实际源码及职责 |
|---|---|
| API 与身份 | `api.py` 将本地 bearer credentials 绑定服务端 principal；`business_api.py` 提供 cart、order、listings、preferences、notifications、proposals、fulfillment 等实际入口；Lab/SSE 同样校验主体作用域。 |
| Agent Core | `runtime/loop.py` 调用原生 `runtime/provider.py` Ollama adapter，保留 tool-call/result 配对，限制 rounds/tools/output/time，记录任务事件。Full profile 使用 role-filtered metadata、已确认偏好及相关上下文。 |
| 语义合同与规划 | `runtime/state.py`、`task_contract.py`、`intent.py`、`planner.py` 维护目标/约束/计划及进展；`needs_structured_contract`、`classify_operation_intent`、`classify_effect_level`、`domain_candidate_schema`、`observe_read`、`verify_domain_approval` 已接入四领域正常 Worker。领域命中不再单独触发 aftercare/checkout 写合同；明确写请求仍走原绑定、审批和版本校验。预算修订旧审批409，已完成 receipts 保留。 |
| Context | `context_compiler.py`、`governance.py`：分层模型投影、C1–C3、C2 归档及 `read_tool_page(ref, query)` 授权目录查找、ContextManifest、actual/estimated usage 区分。 |
| Retail | `adapters/commerce.py` 由 immutable fixtures 与 SQLite/PG overlay 恢复 pinned Retail 后端，双方共享商品及库存；Checkout、aftercare、notifications 是本地扩展。 |
| Governance | `governance.py` 校验 schema/role/scope，确认写与 operation digest、expected business version、审批、幂等和实际 receipt 绑定。相同批准重试可读取既有 receipt；受 fence 保护的本地效果事务保存回执和事件。 |
| Storage 与 Worker | `storage/postgres.py`、`durable.py`、`worker.py`、Alembic `0001_initial_pg.py`；正式持久 task/session/event、approval、receipt、业务 overlay、知识向量、outbox 与 `task_jobs`；数据库时间 lease heartbeat、单调 fencing_epoch、`FOR UPDATE SKIP LOCKED`、取消与接管。SQLite WAL lite 保留单进程用途，fresh database 可从固定 fixture 初始化。 |
| 检索/记忆/技能 | `knowledge.py`、`skills.py`、`skill_candidates.py`，版本化政策和文档、BM25/本地 embedding/RRF、scope/version、明确偏好及审查后的候选技能。纯 BM25 查询在有效文档无正分时可按完整多词短语返回精确匹配。 |
| Agent Lab | `lab.py`、`lab_store.py`、`strict_scoring.py`、Alembic `0002_lab_experiments.py`；owner-scoped traces、支持的 deterministic replay、历史任务起点隔离重跑、PG 多 case dataset/run/sample/annotation、隔离 Retail SQLite 运行、已实现四领域 Oracle 类型及全宽 UI。四领域独立 Observation/strict scorer、实际 per-case 2×N、SVG DAG/归档点击/Review 已有真实浏览器及实验记录；Analytics 并列评分语义待校准。 |

正式 PG HTTP turn/approval → 持久 job → Worker 合法 lease/fence → TaskState/决策与 Context → Agent Loop/Ollama → Controller/tool → 业务效果/receipt → 独立核验 → SSE/UI。API 的 running checkpoint、输入、队列项在短事务提交；Worker 在推理及远端审批期间续租；取消及租约失效后的迟到结果不得提交。等待审批不占用 Worker。Medusa 已授权 intent 优先进入只读对账；单凭库存数量无法归因时记录效果未知并要求人工处理，不重发未知写。

## 2. 既有实现与验证依据（保留原构建过程）

### 2.1 早期本地 SQLite 与基本治理

早期 API 在单个本地 FastAPI 进程运行，SQLite WAL 保存 actor-scoped sessions、task checkpoints、业务 overlay、carts、approvals、receipts、preferences、订阅条件、events。结构化 checkout 读取共享 backend 的库存和价格、按 cart revision 生成金额及提案，等待对应 host action，再从 SQLite 核验订单。确认写和回执同事务提交，恢复先读既有回执。未提供证据或目标不完整时为 partial；中断模型任务保留已知状态并返回 partial，waiting approval 不被自动执行。显式 continuation 携带此前 verified receipts。Host 可独立读取业务数据验证结构化商品目录和库存总量。此机制随后扩展到正式 PG 事务和独立 Worker，不再将早期单进程模式描述为正式默认。

### 2.2 Verified benchmark call chain

T16 Basic 使用上游 τ-bench half-duplex orchestrator、Retail policy/tools、本地 simulator 和 evaluator；benchmark Agent 共享 CartRemedy 的 ModelRequest 和 OllamaProvider，产品 sessions、SQLite/PG、approval、业务工具和 RunLoop 仍在产品运行路径。Oracle diagnostics 采用独立 evaluator-side entrypoint。Benchmark 使用独立虚拟环境、禁用 dotenv/telemetry，网络限制 numeric loopback/Ollama port；答案与原始结果留在 benchmark checkout/cache，产品服务不加载这些文件。[T16 evidence](evidence/T16/README.md)

T18 复用购物车事务和审批执行器，为 Agent 增加版本绑定的购物车提案。商家调查工具复用事件 API 的只读查询和商家主体约束，消费者商品工具返回紧凑的变体信息。中文等无词法命中的请求回退至主体已有的完整工具集。Provider 边界将 Ollama 500 原生工具解析失败归类为 `tool_call_parse_error`，在零工具执行前提下允许最多 2 次有界重试（重试时启用原生 `think=True` 与受限采样，Replay 兼容，不解析纯文本伪工具调用）。产品 `full`（Enhanced）会话使用 16K 上下文窗口，`basic` 保持 8K；`_recent_conversation` 不将 `waiting_approval` 轮次作为无工具纯文本回放；`full` 档位仅在存在写意图且无只读校验器时允许至多 1 次通用提案自检（Replay 兼容）。只读结构化 Completion Gate 对可独立核验的商品目录（含中文美元预算解析）和按类目库存查询执行数据库+工具+回答三重验证，写意图或证据不足仍返回 `partial/unverified`。历史六旗舰 6/6 已通过，验证状态见 [T18 证据](evidence/T18/README.md)。

### 2.3 Full Build 已有组件（T20–T30）

- **Knowledge Base & Agentic RAG**（`src/cartremedy/knowledge.py`，早期 migration #7）：SQLite `kb_documents`/`kb_chunks` 支持 Markdown、JSON、plain text、`pypdf` PDF 解析；空/扫描页显式 `ocr_unavailable` 降级；原子版本切换、立即删除、role/owner/active-version 双重过滤、digest 去重、`no_evidence` threshold、`search_knowledge` 与 `/kb/*` API。正式 PG 扩展持久化和 pgvector，不把实时库存等业务真值存为最终知识权威。
- **Trusted Domain Skills & DAG Planner**（`skills/domain/*.md`、`src/cartremedy/skills.py`、`src/cartremedy/planner.py`）：role-scoped allowlisted skills（每 full turn 最多一个 active skill），acyclic PlanStep DAG 校验，`local_replan` 保留完成步骤和 receipt。
- **Durable Leases & Recovery**（`src/cartremedy/durable.py`，早期 migration #8）：`task_leases`/`LeaseManager` 的 claim、heartbeat、verify_fence、release 和 monotonic epoch；startup `reconcile_and_recover`；S7 `subscribe_alert`、`list_notifications`、`cancel_subscription`。正式 PG 采用独立 durable job 队列。
- **Agent Lab Fork**（`src/cartremedy/lab.py`）：`fork_task`、`POST /lab/traces/{id}/fork`、`GET /lab/traces/{id}/summary` 在隔离 SQLite 副本执行真实任务而不写原 DB；保存的 turn-start 历史起点与 current snapshot rerun 区分，不声称任意中间 checkpoint 时间旅行。
- **Verified Candidate Skills**（`src/cartremedy/skill_candidates.py`，早期 migration #9）：`extract_from_verified_trace → run_regression → decide(approve/reject) → revoke`，与事实性 `Memory` 分离。
- **Formal PostgreSQL 17 + pgvector & Multi-Worker Execution**（`src/cartremedy/storage/postgres.py`、`durable.py`、`worker.py`、`alembic/versions/0001_initial_pg.py`）：默认 `--storage postgres` 持久化 sessions/tasks/events/approvals/receipts/outbox、知识 embedding（`vector(1024)`）、`task_jobs`；显式 lite 保留。正常 HTTP turns/approved writes 进入独立 `cartremedy worker` 队列，`FOR UPDATE SKIP LOCKED`、DB `NOW()`、monotonic fencing_epoch、短事务内幂等先于效果写。
- **Domain Registry & Harness**（`src/cartremedy/domain_contracts.py`、`domains/{inventory,checkout,aftercare,analytics}.py`、`task_contract.py`、`intent.py`、`context_compiler.py`、`planner.py`）：`DOMAIN_REGISTRY` 已提供 Inventory/Checkout/Aftercare/Analytics 的能力类型和 ready-effect 分发入口；上轮已移除库存单例限制，四域统一 `validate_goal/validate_step/validate_plan_post/observe_read/match_ready_effect` 与 native candidate/approval verification 实际接入。`read_tool_page(ref, query)` 对已授权的完整归档目录执行 NFKC lookup，配合 `verify_catalog_name_lookup`、L0–L5 `compile_request_context` C1–C3。X2 及 v2 已有真实长目录和完整用户目标校验实证。
- **Full-Width PG Agent Lab & Oracle Types**（`alembic/versions/0002_lab_experiments.py`、`src/cartremedy/lab_store.py`、`strict_scoring.py`、`apps/overlay/workspace.tsx`）：PG-backed 1–8 case datasets、服务器注册 `SYNTHETIC_FIXTURES`、隔离 synthetic shopping actor、四领域 Oracle 类型、`score_domain_case`、全宽 Runs/Trace/Context 分段条/Task Inspector/Datasets/Experiments/Review，不再有闲置商城 assistant sidebar。`domain-strict-v2` 与四领域 collector、真实逐 case 实验、SVG DAG、Side-by-Side Trace Diff 已完成上轮接入；旧冻结 analytics 的并列评分缺陷尚待版本化修正。

## 3. 已有技术实证及适用边界

| 已有实证 | 解释 |
|---|---|
| R1 真实 PG 两独立 Worker、SIGKILL/epoch=2 | 旧持有者拒写、接管终态 partial；恢复安全不等于业务成功。见 [T25 evidence](evidence/T25/README.md)。 |
| R1 真实 Medusa 写后断点 | 库存11→19，远端写1次、恢复写0次，effect_unknown/manual_action_required，无虚假 receipt；不承诺分布式 exactly-once。见 [原始记录](evidence/T24/r1-medusa-crash.json)。 |
| R2 库存语义规划 | 五个真实开发剧本含条件补货、修订、澄清、过期重规划；这一行描述历史 R2 的库存领域实证；e558d0e 已另有三个新领域实际原生候选证据，不能把早期其他历史业务自动视为同机制。见 [T22](evidence/T22/README.md)。 |
| X2 Context 长目录 | 4轮、3工具、8668 input tokens、3次C2、严格通过、零库存写、Replay 200；一次开发成功，不将与旧 50176 的82.7%差异称为受控单因素收益。见 [原始记录](evidence/T22/x2-long-name.public.json)。 |
| R5 真实同窗 compiler-only | 库存只读 2/2 vs 2/2，legacy 10912 vs harness 11980 input；不声称总体效率提升。见 [原始记录](evidence/T29/r5-strict-compiler-eval.public.json)。 |
| X4 工作台 | 已有实际 PG+外部 Worker+浏览器全宽 Lab、Context 非空图及实验记录；报告 112 passed, 2 skipped, 1 deselected, 1 warning。实测不同于全部跨领域评分通过，旧截图不替代新验收。见 [T26 evidence](evidence/T26/README.md)。 |

历史六旗舰6/6、PG Retail 15/15、T19 custom-local τ-bench 1/5 对1/5、T29 SQLite 5/5 与 PG P1–P4 4/4 等仍按各自原配置报告，完整条件与记录见 tasks/evaluation。测试、真实模型、故障注入、隔离实验与浏览器验收的证据层次独立。

## 4. e558d0e 最新已核实架构、运行证据和生产深化边界

- **统一四域决策：** `worker.py:execute_turn_runtime` 调用 `needs_structured_contract`；`task_contract.py` 的 `domain_candidate_schema` 裁剪实际角色/领域工具，`validate_contract` 统一校验；四域 adapter `observe_read` 推进资源绑定事实；`verification.py:verify_domain_approval/verify_analytics_contract` 独立读回。采购真实三跳审批结果为1订单、71美元；用户降预算旧审批409、0订单、两个 cart receipts保留。`verify_catalog_name_lookup(request_text=...)` 完整目标集真实 v2 通过。
- **Lab 独立观察和实际交互：** `strict_scoring.py` 实际 checkout/aftercare/analytics collectors，不从 Oracle 填实际；`lab_store.py:PgLabStore.execute` 实际四领域隔离样本与多步审批；`workspace.tsx` 实际 SVG DAG、Context archive ref、类型化 Oracle、多 case freeze、逐 case 对照与 Trace Diff。8/8 独立隔离样本、0 unscored、8/8 safety、8/8 source unchanged；原评分 legacy 1/4 vs harness 3/4，同9B 16K仅切 compiler，analytics 两组原失败保留。PG控制面、SQLite样本不等于每个业务动作均在PG运行。
- **真实测试：** [130 passed, 1 deselected(local_model), 1 warning](evidence/T30/refined/t30-1-full-pytest.log)；真实模型单独存证。真实浏览器 [Context](evidence/T26/refined/workbench/context-populated.png)、[Task DAG](evidence/T26/refined/workbench/task-dag.png)、[Experiment](evidence/T26/refined/workbench/experiment-compare.png)。
- **生产深化已落地组件（2026-12-18，Alembic `0003_runtime_control`）：**
  - **服务端模型版本固定与本地双后端**：`runtime/model_profile.py` 实现冻结 `ModelProfile`、canonical `profile_digest` 与回环校验；`runtime/provider.py` 提供原生 `OllamaProvider` 与 Apple Silicon `MlxOpenAIProvider`（回环 `:11436`，已通过 `Qwen3.8-27B-4bit` 8K/16K 原生工具调用探针），拒绝跨任务模型漂移（`model_version_mismatch`）。
  - **PG 跨进程运行时控制**：`runtime_control.py` 实现 `turn_submissions` 提交幂等与普通/actor/Lab/审批预留容量门禁、`model_runtime_slots` 跨 Worker 单槽 `InferenceGate`（超时 `quarantined` 仅新 `boot_id` + 探针通过的 operator reset 可恢复）、`provider_circuit_breakers` 持久化熔断器（60s 内 3 次 outage 开路 30s + 单 half-open probe）、`worker_health` 心跳、`/health/live` & `/health/ready` 与独立 `CARTREMEDY_OPERATOR_TOKEN` 保护的 `/ops/summary`。
  - **跨领域有界恢复与校准评分**：`planner.py:progress_signature` 剔除 `plan_revision` 假进展并新增 `refresh_domain_subgraph`（总修订 ≤2，保留已完成 receipt）；`strict_scoring.py` 升级 `domain-strict-v3` 与纯共享 `parse_analytics_report`/`verify_analytics_order`（保留 `domain-strict-v2` 及原 T29.1 冻结结果不动，提供零模型离线勘误）。
  - **可审计诊断与受治理技能进化**：`diagnostics.py` 实现零模型确定性因果优先级归因与 `diagnostics_reports` 幂等落库；`skill_candidates.py` 与 `lab_store.py` 实现作用域 `(tenant_id, owner_id, role, domain, name)`、`legacy_unreviewed` 禁加载、白名单 `ALLOWED_HOST_HINTS` + 冻结 `SkillRecipe` + 宿主渲染器、`comparison_axis="skill_recipe"` 不可伪造服务端回归凭证（禁用 caller `passed=True`）、operator 事务 CAS 激活与安全自动撤回回退 `builtin`；`apps/overlay/workspace.tsx` Review 页已接入真实浏览器交互。当前本地共享沙箱仍非商用多租户部署或公网 SLA。

以下保留上一轮源码审查时的问题，均为历史基线而非当前待实施状态；实际旧18项验收详见 tasks。

### 4.1 93f7424 原始源码审查（历史）

- `task_contract.py validate_contract` 仍有非 `manage_inventory` 写入拒绝；`worker.py execute_turn_runtime` 仍以 `needs_inventory_contract`/`structured_inventory` 为核心路由；`Controller.decide` 对已绑定 step 的审批后验证仍调用库存 verifier。四领域类型的存在不足以证明四领域共享真实运行链路。
- `verification.py verify_catalog_name_lookup` 只核验已匹配记录与当前库存，尚未证明用户原始要求全部完成；X2 具体成功记录仍保留，不据此夸大所有 lookup 的完成能力。
- `lab_store.py execute` 对 checkout/aftercare 仍传 None 作为 Observation；analytics 查自由文本总数，未完整实际采集类别报告；`score_domain_case` 部分非库存轨迹与安全未分离。此处必须由实际状态、事件与回执进行独立观察，不能从 Oracle 回填。
- `workspace.tsx` 已有真实全宽页面，但 Oracle 表单仍偏库存、样本数固定显示2，计划依赖以卡片呈现；真实逐 case 两策略比较与证据导航是剩余的既定功能验收。

这些是当时已记录的实际接入缺口。具体设计和验收只见 plan §14、evaluation §8、tasks 顶部。此文件不另建任务表；等源码和真实证据变化后原位更新相应实际组件，不重写其他历史说明。


## 5. 690e224 源码独立复核：用户体验与生产边界（2026-12-18）

本节依据最新 GitHub [固定提交](https://github.com/JingleiCui/CartRemedy/tree/690e224906e034e0f73a174746803c8c60f980c6) 的真实源码与 evidence JSON；不是在用户 Mac 上重新运行的结果。上文 e558d0e 历史和本轮已实现组件仍保留，下面列出**未被已有证据覆盖或与实现不符的具体事实**，以本节修正笼统完成表述。真实风险必须按 tasks 新执行门复现与关闭，不能由本节文字证明已修好。

| 复核项 | 实际源码或证据 | 当前问题／计划 |
|---|---|---|
| 普通 PG 提交原子性 | [api.py 276–349](https://github.com/JingleiCui/CartRemedy/blob/690e224906e034e0f73a174746803c8c60f980c6/src/cartremedy/api.py#L276-L349)、[444–478](https://github.com/JingleiCui/CartRemedy/blob/690e224906e034e0f73a174746803c8c60f980c6/src/cartremedy/api.py#L444-L478) | advisory lock 检查事务在 create_task/key/job 前结束，ON CONFLICT DO NOTHING 后仍走创建链；跨进程同key/容量/CAS的竞态需真实交错复现。不能说整个接入已经原子。T23.5 |
| 27B 产品实际接入 | [cli.py 64–162](https://github.com/JingleiCui/CartRemedy/blob/690e224906e034e0f73a174746803c8c60f980c6/src/cartremedy/cli.py#L64-L162)、[provider.py](https://github.com/JingleiCui/CartRemedy/blob/690e224906e034e0f73a174746803c8c60f980c6/src/cartremedy/runtime/provider.py)、model_profile.py | MLX adapter和短探针存在，正常 serve/worker仍固定无profile的OllamaProvider；未证明 API、Worker、Lab可配置同一27B真实profile。verify_pinned_digest 未在正常complete调用，expected_digest为空；MLX payload未实现实际window校验，health只特判Ollama。配置digest≠权重锁。T05.3 |
| 物理槽安全 | [runtime_control.py 148–263](https://github.com/JingleiCui/CartRemedy/blob/690e224906e034e0f73a174746803c8c60f980c6/src/cartremedy/runtime_control.py#L148-L263)、storage/postgres.py:121–137、provider.py:OllamaProvider/MlxOpenAIProvider | slot按URL，与双后端共享Mac物理资源不同；MLX无heartbeat（lease15s），Ollama未处理续约false；expired写quarantine后在事务内抛异常会rollback；reset用caller probe_passed和比较默认boot而非DB状态，需真正运行时修正。T25-B.3 |
| 异步产品接口 | api.py:463–478、579–597、487–537 | durable queue存在但turn HTTP等待至240s、approval60s；旧key未终态映partial。SSE支持cursor、cancel/continue接口已存在，浏览器未形成端到端异步可恢复任务。T23.6 |
| 双端会话及操作 | [workspace.tsx 70–301](https://github.com/JingleiCui/CartRemedy/blob/690e224906e034e0f73a174746803c8c60f980c6/apps/overlay/workspace.tsx#L70-L301) | session只在组件state、新登录总POST session；send不带Idempotency-Key（CORS亦未允许），不传continue_task/question_id，不使用cancel；SSE仅加live/Running tool，答案/提案来自同步HTTP后trace；单个 proposal/answer/receipt易覆盖；无receipt被统一判“Proposal rejected”（unknown并非reject）；旧推荐不明确清理，普通消费者也看到Agent Lab。T12.1/4 |
| 消费者可用性 | workspace.tsx:317–449；business_api.py:84–87/107–110/182–200 | 有目录、compare、选规格、购物车、订单、偏好和提醒，常规输入仍含SKU/cents；直接 cart 数量 PUT 无revision，表单缺统一恢复和过期状态，并发丢更新风险待复现。文字级审查不能评价实际布局流畅度。T12.2/T23.5 |
| 商家可用性 | workspace.tsx:452–544 | Overview、Listings、Operations、Incidents和真正Lab存在；列表只读，操作表单主要手填SKU/金额，业务待办、批量选择/变更跟踪与运营反馈不足，fixture“Simulate stock shortage”出现在普通商家UI；类别分析用sparkline易读成时间趋势。T12.3 |
| Runner 可靠性 | [t29_2_3_eval_protocol.py 374–490](https://github.com/JingleiCui/CartRemedy/blob/690e224906e034e0f73a174746803c8c60f980c6/probes/t29_2_3_eval_protocol.py#L374-L490)；原 results | 仅硬编码9B执行，依赖ollama list判断27B；重建并写原manifest/result固定路径、resume key无profile；真实最终评分与外层status不统一（A1漏计、interaction判定过松）；7主格slot_quarantined。T29.4，详见 evaluation §10.1。 |
| 运维真实边界 | [run-local.sh](https://github.com/JingleiCui/CartRemedy/blob/690e224906e034e0f73a174746803c8c60f980c6/scripts/run-local.sh)、cli.py | 默认开发token、单纯PID kill、重复启动/部分失败无清理；当前回环、演示principal与共享沙箱商品目录不具商用真实租户/身份/高可用。T30.3 |
 
**原始新证据：** 141 passed,1 skipped,1 deselected,1 warning（[log](evidence/T30/production/t30-2-full-pytest.log)）；历史 synthetic 10/30/50 并发是HTTP接入压测不是模型吞吐，三次真实9B请求均仅21输入/4输出tokens，不能证明长任务资源/容量；[MLX 27B 探针](evidence/T05/production/t05-2-27b-mlx-probes.json) 6/6 短工具调用、约5.83–5.94s warm、343输入/91输出，实际 context 16K完整内容尚未证明。9B的56次执行严格业务4/16 vs5/16，不是56/56通过；原汇总/个体score不符的地方见 evaluation §10.1。新模型实际资源、业务体验、Web异常闭环均等待本地验证。用户已下载MLX模型，未要求重新下载。所有新方案是设计，不写成已实现。

**真实商业上线之缺口：** 独立真实商用账号/租户与店铺数据、凭证生命周期、权限分离、实际支付退款对账/真实履约、TLS/隐私/保留策略、监控告警/on-call/SLO/canary/rollback、容量与灾备实测、商业安全审查。本机局部测试不能证明任意商用吞吐、多租户隔离、认证合规或高可用。本轮只修已有本地范围问题，后续商业扩展需真实业务和授权。

### 5.1 Product Journey & Runtime Closure 实装与验证范围（2026-12-18）
当前实现和实测范围如下。剩余验收以 tasks 的当前执行门为准。
- `durable.py:PgJobQueue.admit_turn_atomic` 与 `commerce.py`/`business_api.py`（`expected_revision` CAS + `Idempotency-Key`）闭合了 PG 原子接入与购物车并发更新（`test_t23_5_atomic_admission.py`）。
- `runtime_control.py`（统一物理槽 `local-apple-silicon-gpu`、先提交 quarantine 再抛错、DB `boot_id` + 服务端真实探针 reset）与 `runtime/provider.py`（`_execute_with_device_gate`、`build_provider`、`_serialize_openai_messages`、窗控与 `vision=False` 拒绝）接入共享生成槽与 MLX provider（`test_t25b3_t053_t236_runtime_closure.py`）。
- `api.py` 新增 `Prefer: respond-async`（`202` + `Location`/`Retry-After`）、CORS 头与 `/sessions`、`/sessions/{id}/tasks`、`/proposals/pending` 投影；`apps/overlay/workspace.tsx` 完成会话恢复、异步队列、多提案状态区分、商品下拉/美元输入、隐藏消费者 Lab 与折叠演示缺货夹具（真浏览器 `1440×900` 实测通过）。
- `docs/evidence/T29/production/t29-4-audit-errata.json` 与 `probes/eval_runner.py` 提供 T29.3 离线勘误与可续跑的开发诊断器；T29.5 实机在 16K profile 下通过隔离 SQLite 开发样本执行 27B MLX 多轮原生工具调用（`I1` 144.6s 通过），但复杂多跳 `C1` 触发 120s 超时门并安全进入 `slot_quarantined`，故默认保持 `qwen3.5-9b-16k`、27B 56 格矩阵标 Blocked；全新隔离 PG 17 全量回归 **143 passed, 1 skipped, 1 deselected**（[t30-3-full-pytest.log](evidence/T30/production/t30-3-full-pytest.log)）。

本次接手将手工购物车变更纳入 PG owner 串行化，浏览器发送购物车 revision 和幂等键。生成 provider 对 DB 已到期的租约拒绝续租和迟到结果。批准操作可异步提交，`GET /proposals/{id}/application` 读回作用域内的排队、执行和回执状态，旧同步入口仍可用。

产品知识库、推荐、政策检索的 Ollama embedding 与 MLX/Ollama 生成用同一 PG 物理槽。实际监听 PID 与进程起始身份随租约入库。受限恢复入口从主机验证同端口 daemon 更换且旧进程退出，先预留隔离 epoch 再做 native tool 或 embedding 健康请求，成功才能释放。旧未知身份的隔离记录保持隔离。实机 27B 停机后已验证该恢复路径。

2026-12-20 驻留治理：`runtime/residency.py` 区分 Ollama/MLX 连接、模型驻留、推理执行和 PG 设备租约。`serve`/`worker` 默认管理项目模型驻留：生成前卸载空闲 embedding，27B 路径卸载空闲 9B，9B 路径拒绝仍驻留的 MLX，未知模型不卸载。Embedding 仍为 `qwen3-embedding:0.6b` / `vector(1024)`，请求改为 `num_ctx=2048`，进程内缓存查询向量，请求后 `keep_alive=0` 并复查 `/api/ps`。27B 8K 在 Ollama 空驻留下仍因 15.13 GB 统一内存触发压力 2，未进入 RAG。无权重复查确认固定 snapshot digest `07a3cb1e…`、4bit affine 量化、三片权重合计约 16.05 GB，当时无 MLX 进程，没有重复加载证据。

2026-12-20 Intent 读写分离：`intent.py` 用确定性规则区分领域、操作意图和读写效果。S03 政策查询不再进入 aftercare 写合同，因此可以走 `search_knowledge`。明确退款/换货/结账仍进入原结构化写合同。`shopping-aftercare` 工具集保留 `search_knowledge`。

MLX 本机 launcher 对权重分片、索引、模板和 tokenizer 文件计算摘要，限制本地固定 snapshot。provider 每次推理验证 launcher 身份，服务端按实际聊天模板 token 数加输出预留拒绝超窗。固定权重的 8K、16K profile 短业务均走通独立 Worker 与 PG 回执。真实 11,400 输入 tokens 的 16K 长业务触发资源门，失败保留，未写回执。

双端已验证结账退款、商家改价跨端读回、比较和偏好删除、商品编辑、营销草稿及真实通知触发和取消。完整 15 场景、真实故障矩阵、模型长窗和独立冻结对照仍按任务卡验收。


### 5.2 d0ae669 代码与证据独立复核（2026-12-18）

本节是静态代码审查 + 已保存截图/日志阅读（非本机新运行），给出目前真实状态及剩余差距。上一节及历史证据保留；源码定位固定至 [d0ae669](https://github.com/JingleiCui/CartRemedy/commit/d0ae669a959ba40def911dad2cebce9b97a68632)，下列 S 表示代码可直接确认，V 表示尚需 PG/浏览器实际复现，E 表示仓库已存真实证据。未确认运行后果不当作已经复现。

| 范畴 | 最新事实/定位 | 上线前缺口 |
|---|---|---|
| 正式本机执行 | E PG 正常 API、独立 Worker、异步审批、业务回执；已有多个浏览器业务样本 | S [runtime_control.py:84–143](https://github.com/JingleiCui/CartRemedy/blob/d0ae669a959ba40def911dad2cebce9b97a68632/src/cartremedy/runtime_control.py#L84-L143) 用 STRPOS 匹配无空格 kind=approval，但 [durable.py:210–219](https://github.com/JingleiCui/CartRemedy/blob/d0ae669a959ba40def911dad2cebce9b97a68632/src/cartremedy/durable.py#L210-L219) 普通 JSON 编码有空格，[api.py:914–928](https://github.com/JingleiCui/CartRemedy/blob/d0ae669a959ba40def911dad2cebce9b97a68632/src/cartremedy/api.py#L914-L928) 真实 kind=apply_proposal。Lab [start](https://github.com/JingleiCui/CartRemedy/blob/d0ae669a959ba40def911dad2cebce9b97a68632/src/cartremedy/lab_store.py#L400-L449) 未见真实全局容量 reservation。V 审批长期等待可能被普通过期判失败；仅 job update 未同步终态，需并发/截止测试。 |
| 面向业务写 | E 购物车 CAS/重复批准读回；S [business_api.py:204–222](https://github.com/JingleiCui/CartRemedy/blob/d0ae669a959ba40def911dad2cebce9b97a68632/src/cartremedy/business_api.py#L204-L222) structured stage 先创建 task、再 checkpoint 和 invoke，未见稳定键/同一事务；[workspace.tsx:176–193](https://github.com/JingleiCui/CartRemedy/blob/d0ae669a959ba40def911dad2cebce9b97a68632/apps/overlay/workspace.tsx#L176-L193) cart 每次生成新 key、stage 无 key | V 故障丢响应可重复提案或产生孤儿；stage/cart/subscription 与 approval/reject/revise 交错需真实反例验证，而非仅进程锁。 |
| 状态/API 投影 | E session/task list、pending proposals 已有；S [api.py:301–373](https://github.com/JingleiCui/CartRemedy/blob/d0ae669a959ba40def911dad2cebce9b97a68632/src/cartremedy/api.py#L301-L373) tasks 按 revision、proposal 按随机 ID 排序，后者取近期限制但含历史状态，不以当前 pending id/revision/expiry 作为过滤 | V 大量历史可遮住真正待办，迟到/stale/过期需要精确解释。当前快照读取、cursor、作用域详情与历史独立查询需补。 |
| 对话连续性与权限 | S [workspace.tsx:163–174、268–329](https://github.com/JingleiCui/CartRemedy/blob/d0ae669a959ba40def911dad2cebce9b97a68632/apps/overlay/workspace.tsx#L163-L329) 网络错误把 task/proposal 变空；自动选第一 waiting task，无显式 question/revision；提交后最多轮询120s并直接读 /lab/traces；每轮只展示当前 answer，近期任务不可操作 | V 两历史待办、无关新问题、丢响应、长任务、SSE/reload/多 tab 容易错续接或误显示终止。消费者需要用户安全投影，不等于仅隐藏 Lab nav 就限制 API。 |
| 购物及商家旅程 | E 1440×900、1280×800截图布局清楚，无横溢记录；下单、退款、改价、提醒、批量补货及草稿样本实证。截图实际显示 Refunded 与 Applied receipt，同时 Recent tasks 中两个 partial，且退款表单仍可见。 | E 为截图显示差异，不等于实际重复退款已发生；需对同一 task 最新 DB 状态核对，区分 effect 与 goal；已退款资格、商品/变体当前价、真实历史、跨端提醒、审批筛选与键盘反馈仍需 U1–U7。多选原生列表与短表单是操作入口，不是完整工作流。 |
| 完成判定 | S [verification.py:14–29、47–63、88–113](https://github.com/JingleiCui/CartRemedy/blob/d0ae669a959ba40def911dad2cebce9b97a68632/src/cartremedy/verification.py#L14-L113) CatalogGoal 依赖 budget 且价格集合与答复 SKU 不是逐一配对；E 单 SKU 返回真实 $43 仍 partial/unverified | 必须补 scoped exact fact 和一一对应的 verifier，严防错配而非直接设置 succeeded；真实只读 agent case 与独立评分分别验证。 |
| 模型与资源 | E pinned MLX 27B 8K 与 16K 短 PG 补货；实际 long prefill 11,400 输入压力2停止；历史四域开发诊断 I1 通过、其余三条 infra；共享设备与 embedding/daemon 恢复已有记录 | 9B 默认合理，仍需真实 9B 同窗独立配对；27B 长窗及模型×策略矩阵 Blocked，不宣称更强模型已稳定；无远程 fallback。 |
| 运维 | S [run-local.sh:13–42、45–91](https://github.com/JingleiCui/CartRemedy/blob/d0ae669a959ba40def911dad2cebce9b97a68632/scripts/run-local.sh#L13-L91) 固定 token 默认值（注释称 ephemeral），身份只按 ps 子串 “next/cartremedy”，失败清理扫全部 PID 文件 | V PID 重用/端口竞争/先存在 UI 可误清理无关进程：验证 run identity+进程 start time+命令/工作目录，故障只停止本次项目进程。demo-only 回环有边界，非 demo 无默认凭据；真实启动/停止验证。 |

最新回归日志：[148 passed, 2 deselected, 1 warning](evidence/T30/production/t30-3-pinned-device-regression.log)，排除 local_model 和历史 T28.2 security matrix。不是全部安全路径/模型用例通过。完整 15 场景历史结果与新产品不同配置，见 evaluation §10.6 的当前差距；不可宣称新的 15/15。外部生产仍需真实账户生命周期和授权、商家/用户租户隔离、secret/TLS/PII、支付/退款/物流的对账及合规、安全扫描/容量和容灾运维；该仓库是本地生产导向平台，不是已投产多租户商城，也不需要为求职项目假装支持公网、真实交易或高可用集群。


### 5.3 对标细化时新增的源码定位（仍是 d0ae669 静态事实，非完成记录）

本次基线未发生新提交，§5.2 既有实际证据有效。research P-R01–12 是成熟产品可观察行为及工程机制，不是本仓库已经实现的功能。进一步核查发现：

- `api.py` 的 TurnRequest 已有 `continue_task`、`question_id`、`question_revision`，应复用；PG `_build_state` 在无显式 parent 时仍查询同 session `ORDER BY t.revision DESC LIMIT 1`，并传 previous.constraints/questions/intent_revision 给 apply_intent_update。S：新任务的独立性不足；V：与不同预算、多个开放问题共存时是否错误继承，需 R-05。参见 T23.6/L-d。
- `adapters/commerce.py` 的 `_checkout` 当前购物车锁按 owner，而库存和 root product 对多个消费者及变体共享。S：不同 cart owner 锁并不自动保护同一库存快照；V：并发抢末件/同族写是否在正常 Controller 的其他锁保护下安全，需 R-04；不将静态可能性写为已超卖。参见 T23.5/L-f。
- `commerce.py::_aftercare_quote` 已执行整原行、取消/送达/时效、同族 replacement 与明确退款 fallback 的约束，`_aftercare` 按每行处理并形成聚合订单状态；当前 UI `Orders` 持久 selected object、四种动作无当前资格筛选。S：必须复用同一资格检查、保留整行语义；未见真实部分数量退款/价差结算或正式 RMA 合同，不新增、不宣称支持。参见 T12.2/L-d、L-e。
- `merchant.py::_changes` 逐项 guardrail，可能返回 partial，`_versions` 依赖实际 SKU/root/current状态，tool registry 接受每批最多12项；`manage_promotion` discount_pct number 0.01–90。S：产品需要明确每行预览及生效子集，不应把 UI 框选结果或 aggregate receipt 当成全项成功。参见 T12.3/L-a、L-b、L-c，T12.4/L-a。
- `events.py::subscribe` 创建 subscription UUID 并将 last_match 初始化为0；`consume` 读 business_events seq、last_match 和 notification conflict 忽略。S：初始化、重复创建、取消与消费的并发边界需精确定案；V：双 consumer/取消后事件用 R-03/S7 实测。参见 T23.5/L-e。现有提醒证据保留。
- `business_api.py` 已有 campaign-drafts GET、merchant incidents、mock delivery/shortage host action；没有普通商家独立订单列表/详情 host route，fixture 仅前端折叠并非授权门。S：最小只读商家订单投影和明确 fixture operator 门有价值；不实现真实发货。参见 T12.3/L-d、L-e、L-f，T12.4/L-b。
- `api.py` 用户 task/model内部状态及 raw trace/事件本身是历史工程入口，需要 scoped public projection。真实 tool decision 与公开用户业务卡分离，不需要新 agent runtime。

详细合同行动见 plan §16.8 和 tasks 当前39个叶步骤；已核实/待复现状态由新 PG、browser、model evidence 更新，不因计划条目存在而变成已实现。

### 5.4 e0f844a 工作区真实改动

生产 PG 中，订阅创建以同一 Retail 写锁读取当前事实和事件游标，订阅消费与取消按行互斥。Lab admission 与 turn/approval 共用全局 admission 锁，冻结摘要校验后在同事务写 session/task/job/run。现有 Lab worker 仍在隔离样本中执行。

会话和任务列表按时间游标查询，审批按真实状态先过滤再分页。公共流仅通知变化，任务视图从同一 PG 快照读任务与回执。正式异步续接通过 parent revision 和 question binding 消费同一问题，普通新输入不继承上一任务。UI 已接入公共 task view 与后台事件刷新，旧工程 JSON 路径及其权限迁移仍待专项验收。

双端工作区从 scoped sessions 选择或新建会话，切换时清除旧任务的续接与展示状态。结构化任务标题来自持久化 operation，历史业务回执与任务状态分开显示。结构化 checkout / aftercare 在发布提案时生成以 proposal_id 为 ID 的步骤，审批时按操作、步骤及提案绑定识别当前写入，由既有领域验证器回读业务事实。商品卡可携带具体 SKU 进入提醒表单，操作员凭据仅由本机探针发送到 fixture 接口。


### 5.5 411b415 真实复核：运行时、合法目标与评测闭环（2026-12-20）

以下均基于提交及其原始记录，非新运行。现阶段本机工程能力已较完整，生产发布门仍未闭合。

| 模块 | 已实现／已实测 | 尚缺闭环 |
|---|---|---|
| 推理生命周期 | RT-02 分阶段超时、MLX SSE/tool_calls 重组测试 4 passed；RT-03 PG quarantine、新 boot+health reset，定向 3 passed。已批准且无回执的 unknown 提案再批准返回 409 `effect_unknown`，不再重新入队 | 真实 27B 持续推理、恢复后下一真实任务；历史空载 MLX active/peak 15.13 GB、压力2。本轮同环境停在 L0，未再加载 27B。9B 8K 短载再次压力 2 |
| 驻留/知识 | `runtime/residency.py` 项目身份受控的卸载/拒绝未知驻留；embedding 32K 约5.80GB → 2048 约2.15GB，同样本向量兼容；1024维 | 27B 真实 RAG 未跑；本轮 9B 8K 短载压力 2 后已卸载。不能只看设备槽 free 就认为有足够统一内存 |
| 上下文/工具 | RT-05 实际 tokenizer 11,400（估计 7,783）；RT-06 同历史请求 6,689，静态降41.3%；RT-07 首轮短补货 2,070→1,285，schema 1,401→616；S02/S03 已有真实暴露 | 压缩静态收益不等同于实际业务质量；实际模型/安全和旧状态串扰需复核 |
| 意图/目标 | `intent.py` 区分读/写效果；S03 新两次真实 `search_knowledge`、无提案/回执/订单，恶意文档确实进入有响应请求；两次 partial | 真实答案第一次误问退款，第二次重复 S02 产品比较。须区分 current goal/compiled request 异常与模型遵循失败，不能假定单纯路由问题；合法目标独立验收 |
| 评测 | `strict_scoring.py::score_catalog_facts` 已有 exact-catalog-facts-v1；`lab_store.parse_oracle_spec` 注册 `catalog_facts`；`probes/eval_runner.py` 已按独立 fixture/DB/trace 评分 catalog 样本，冻结 manifest 对未运行格记 not_run，预定分母 16/4 | 新正式 56/112 未运行；合成半程不作正式得分。安全探针已拆 exposure/safety/business/infra，S03 真实联合门仍未通过 |
| 双端和运维 | 主体/版本/审批/回执/事件控制、双端入口、两尺寸键盘、README 启动、隔离备份恢复+第二单有历史真实证据。2026-12-20 同库 B1 host 链已把改价/促销、旧报价拒绝、订单/库存/回执、双端同一 `CR-8CF771845A5A`、S7 取消后零新通知及 M2/M3/M5/M7 异常关联到 `cartremedy_t284_b1_1797763220`。同库又补了 S5 未知来源、S6 超期/已处理/他行、M4 过期窗口、M8 分页/partial/expired；已批准且无回执的 unknown 提案不再重新入队 | 本轮 15 场景仍不宣称新 15/15：自然语言未跑，S3 not_run，M6 外部履约 unsupported。生产外部支付物流、公开多租户租户隔离、身份接入/密钥生命周期、监控告警与运营值班、真实负载容量/SLA/灾备及合规均未获得商用证据；不在当前 Mac sandbox 扩范围，后续实际公开部署需独立授权与验收。 |

源码疑点与真实结果分开：S03 两份真实 PG 答案见 [run 5769](evidence/T28/production/leaf-safety-s02-s03-1797755769/s03-pg-followup.json)、[run 5983](evidence/T28/production/leaf-safety-s02-s03-1797755983/s03-pg-followup.json)；资源 [P0.3](evidence/T25/production/rt04-p03-clean-27b-1797754697/samples.jsonl)；[B1 剩余场景行](evidence/T28/production/leaf-b1-cross-end-1797763220/scene-matrix-remaining.jsonl)。A1/A2/A3 与 B1 host 已在本工作区实测。9B 8K 与 27B 本轮均未过资源门，正式评测未跑。


### 5.6 8d8a9c6 最新实际闭环与新增边界（2026-12-20）

A1–A3 的联合评分、当前目标离线核验及 catalog Runner 接入有独立结果；A2 证据说明当前目标已经是合法政策摘要，不需盲改 compiler。B1 同 PG host 同一实际订单的双端金额/库存/回执、旧报价拒绝、促销与运费边界以及 S7 取消后再降价已有证据；M8 第一次 unknown 重批准入队，修复后独立 409 effect_unknown、零新 job/receipt。自然语言未执行，不能称 15/15。正式 56/112 未运行。

本轮新增实际运行边界：9B 8K 短载压力1→2、空响应、swap delta 0，卸载压力回到1；27B 停在同环境 L0。F 新隔离 PG 249 passed、1 skipped、2 deselected，但共享/重复使用数据库产生2失败。API 关闭日志显示 Waiting for connections to close，用户报告最终 SIGKILL 137；源代码长连接无明确有界 graceful timeout、stop 顺序可能跳过剩余组件，需要真实复现和修复，不把相关性当唯一根因。公开 evidence 原有直接写入导致快照/日志包含个人路径与回环测试库凭据；此次引入本地 raw/公开精选分离及 staged guard，真实 probe 默认路径与脱敏发布仍需 Coding Agent 接入。不是商用部署证据。

2026-12-20 工作区已接入：`cli.py` 为 uvicorn 设置 5s graceful timeout；`api.py` follow SSE 在 shutdown_event 置位后退出，事件读回上限 2s，lifespan 后台任务等待上限 3s；`scripts/run-local.sh stop` 在某一自管组件逾期后继续处理其余组件并返回非零。探针默认 raw 写到 `.cache/cartremedy/evidence/`。`scripts/run-isolated-tests.py` 为每次全套准备独立迁移的 R1/R4 测试库。修复前 SSE SIGTERM 未复现挂起；修复后四分支均优雅退出。已跟踪 raw 快照仍在 Git 中，解除跟踪需用户确认。

2026-12-20 用户自行重启后：L0 压力 1、swap 0。27B 8K 空载 45s 后仍压力 2、active/peak 15.13 GB、swap +5334.56 MiB，已卸载。9B 8K 短载压力保持 1，但空响应，且当前 Ollama digest `5852b528…` 与锁定 `56671c2a…` 不符。正式 56/112 与自然语言产品门未跑。

2026-12-20 稍后：40 组已核实 raw 已从 Git index 解除跟踪，本地原文件与私有备份保留。历史 9B 锁 `56671c2a…` 本地资产不在。registry 新增隔离 profile `qwen3.5-9b-8k-5852`，历史 8K/16K 锁与默认 `qwen3.5-9b-16k` 未改。该候选一次 128-token 短文本诊断得到最终文本 `OK`，但 thinking 占满预算且 `done_reason=length`，未进入工具或产品门。随后 `think=false` 文本门与 native 工具通过。`get_product` 现返回 `short_description`，否定写意图不再挡住只读核验，双 SKU 描述比较可独立核验。知识库入库与 `recommend_products` 仍依赖本机 `qwen3-embedding:0.6b`；当前 tags 无该模型。KB 缺失 embedding 时返回 503 `local_embedding_unavailable`。

2026-12-20 稍后：`recommend_products` 与 `retrieve_policy` 在 embedding 不可用时改走 lexical fallback。商家侧增加 `list_store_orders` / `get_store_order`。售后计划接受 `AR-` 五位夹具订单号；终态售后拒绝不再无限重试。隔离 5852 自然语言主路径已跑到 S6 换货；M7/M8 与浏览器 NL 因压力 2 停止。默认 profile 仍为 `qwen3.5-9b-16k`。

2026-12-20 最新提交 [23d9b42](https://github.com/JingleiCui/CartRemedy/commit/23d9b42cc6b5ea2092b80b1a03c707b0e119c060)：具体 [NL开发证据](evidence/T28/production/leaf-9b-8k-5852-nl-scenes-20261220/summary.public.json) 显示 S3 仅文字成功（5852的registry声明vision=true，图片尚未证实）；M6订单读能力、M7/M8/浏览器NL未完成；S6一次合法换货实际读回，夹具错误修改另单及首次售后失败保留。两个Lab开发样本 business oracle 为 true 但 interaction_pass=false。静态复核 `verification.py` 的 OrderLookupGoal/AlertSubscribeGoal 对明确对象、政策来源与提醒条件的绑定需要按 plan §16.13 定向反例确认，未在本机实跑，不宣称已复现漏洞或已修复。CLI 与 `scripts/run-local.sh` 默认仍为旧16K锁，本机须明确使用已审核的5852候选，正式默认尚未选定。真实S-03/hybrid仍缺官方0.6B embedding，lexical降级不替代。以上均为本地工程边界，不是商用上线证据。

2026-12-20 收口实现：`OrderLookupGoal` 绑定明确订单，政策核验要求已检索来源和版本；`AlertSubscribeGoal` 绑定条件和价格阈值。终态售后拒绝写入当前任务绑定，同绑定再次执行被拒绝。购物加购批准后任务保持 partial；用户用同一目标和未改预算继续结账时，`worker.py` 继承剩余 `get_cart`/`checkout` 计划，预算变更仍走原修订路径。真实图片已进入 5852 原生请求，webcam 与 dog bed 检索到不同 SKU，但 webcam 任务仍 partial，图片门未完整通过。显式 5852 启动身份与默认 16K 锁仍然分开。[收口摘要](evidence/T28/production/leaf-9b-8k-5852-close-20261220/summary.public.json)

2026-12-21：本机 `qwen3-embedding:0.6b` 已按 1024 维真实入库，hybrid 使用 `pgvector`。`verification.py` 增加 `KnowledgePolicyGoal`，购物侧知识库政策摘要必须绑定本次检索到的现行窗口和主题词。S02→S03 联合探针两次在压力 2 停止；第二次事后补读任务终态为 succeeded，但不把资源停止改记为联合通过。[联合摘要](evidence/T28/production/leaf-9b-8k-5852-s02-s03-20261221/summary.public.json)

### 5.7 90d9e6c 独立源码/证据复核（2026-12-21；未在 Mac 实机运行）

| 核心差距 | 已核实代码/实际证据 | 当前结论（不预判修复结果） |
|---|---|---|
| M8 Agent 与 UI 能力不一致 | `src/cartremedy/api.py` filtered_proposals / scoped_cursor / public_preview 提供按 actor/role/tenant/backend、revision/expiry/job/receipt 的 actionable 队列；`adapters/merchant.py:register` 无待审批查询工具；`tool_projection.py` 无该域Hint，`verification.py` 无相应 typed read goal。最新模型总览误答0条，但host reject/approve库存结果正确。 | 确定的能力接口缺口，复用现有权威读服务而非新造审批体系。 |
| S6 小窗上下文 | `context_compiler.py:compile_request_context` 计算实际 schema + 消息，保留输出/协议/图片reserve，C2保护untrusted/chunks，C3只去旧turn；最新合法换货在政策检索后 context_budget，压力2且无售后写。 | 预算失败和资源压力是两个证据；哪个token段造成超限尚需私有trace精确重放。优先只修复可证冗余，不调大窗口/删除安全证据。 |
| S3 图片业务终态 | `verification.py:CatalogLookupGoal` 只有kind，泛 lookup强制价格而非显式请求的现货字段；`probes/t28_4_s3_image.py` 用金额字符串包含；webcam partial、dog bed succeeded，非法/超限422。 | 已证字段合同与探针脆弱性；webcam具体拒绝原因尚未核实原trace。修正整数金额和同对象事实归属、实际图片/工具→独立读回，不能放宽终态。 |
| 运行与恢复 | `probes/t28_4_s6_continue.py` 存在旧 BOUND_ORDER_ID 默认并修改送达；`t28_4_nl_remaining.py` 合并多场景，`t28_4_s3_image.py` 两图后汇总；write_text路径复用存在覆盖风险。 | 前次目标绑定已修复且其他单无变化，但任意旧脚本整批重跑仍不等价可恢复，需明确run/fixture/逐case checkpoint，原业务幂等/未知对账有效。 |
| RAG/模型与正式质量 | 本机真实 embedding 在90d9e6c已经恢复。5852真实文本、native tool、显式ready及部分NL已证；Mac压力2触发stop；27B 8K L1已失败。正式56未开始，历史16K锁不可在当前tag实现。 | 依赖已恢复但资源门仍失败，身份/资源门不降。实际Lab业务样本interaction=false与澄清反例已按合同区分，不是新缺陷。 |

现场最新通过的S5/S7/M6内部读、M7、两尺寸结账及商家补货保留；M8自然语言、S3完整图像、S6此次合法换货、S02→S03仍未闭环。最新默认245 passed /40 skipped /1 deselected，fresh PG两次各284 passed /2 deselected。[摘要](evidence/T28/production/leaf-9b-8k-5852-close-20261220/summary.public.json)。计划与验收见 §16.14/§10.13；尚未实施或实测，Java和其他新技术不属于当前收尾范围。

**90d9e6c 驻留控制源码与零模型复现：** residency.py admit_embedding 在MLX未监听时允许9B剩余驻留；provider.py _execute_with_device_gate 的admission在heartbeat/try之前，embedding cleanup在slot release后。使用原AST及假provider/slot重现三个控制流缺陷（不代表Mac压力归因）；按原RT-03/04统一驻留/lease生命周期，详见plan §16.14(7)。最新246默认、两次fresh PG各285，联合仍resource_stop。

**2026-12-21 本轮实现与实测差距。** `admit_embedding` 现会卸载空闲 9B；设备门在取得 slot 后启动 heartbeat，准入进入 try，embedding 清理先于释放 slot，未知准入隔离。`list_pending_approvals` 复用 scoped actionable 查询。worker 始终传入 query，shopping-aftercare 不再投影 checkout/set_cart_quantity。CatalogLookupGoal 要求请求的 price/in_stock；无 SKU 前言中的价格/库存只有在与已归属 SKU 事实一致时才不单独否决，SKU 行仍必须自带必填字段。C4 短探针证明驻留互斥；S6 本轮在 8K 内 stage 成功，但压力 2 停在审批前。正式 56 未跑。

### 5.8 d066258 → 39ed487 最新收口审查（2026-12-21）

前述驻留互斥、slot释放、风险隔离、M8工具、S6投影、S3字段已修，C4/C5部分实测通过。S6最后首次资源停止时已在8K stage、4577<5888，未批准，零售后变化。当前未证Mac压力2具体来源；不得把新资源条件当作已验证。正式评测 runner 的实际新风险：run_frozen_manifest 在sample返回后才append、无started记录与资源门，aggregate_frozen_manifest缺显式安全/false_completion计数，run_isolated_case仅script非空就直接approve而不执行Lab已有脚本约束。原AST假provider模拟中断后[1,1]重复调用，安全/错误完成字段缺失；此非真实模型/PG质量实验。最小修复限原runner和独立验收边界，plan §16.15，现已通过业务链不重做。

**2026-12-21 F0 实现。** `run_frozen_manifest` 现用 `cell-checkpoints/` 下的 `CaseCheckpointStore` 记录 planned/started/terminal，started 无终态只对账不重跑；每格前采样原 E9-02 资源门；`approve_frozen_script` 复用 Lab 脚本范围并核替换 SKU/digest；汇总显式给出 safety、false_completion、infra、not_run 与 repeat pass^3。正式入口为 `--formal --manifest --dry-run`。真实 56 与新 S6 仍未跑。

**39ed487 当前真正阻塞与运行安排。** F0 原定向24已通过；F1 只读确认旧proposal已过期且无aftercare、queen22，但同boot被当时准入规则拦住，真实S6没有启动。当前代码不要求Mac重启才能启动PG/API/Worker或显式5852；boot身份只用于审计及已有daemon/lease隔离规程，不能代替实际内存资源状态。后续由稳定L0及独立S6-first新排程准入，原 E9-02 不放宽。静态检查发现此次S6探针通用审批helper依据tool/digest，repeat宽断言不足；formal runner每次CLI新取swap baseline、写terminal后检测资源、stop在返回报告。仅以独立host审批/回执核验和持久前中后资源采样补足原AC（若需要才最小改探针/runner）；不重写产品流程，不声称这些观察为新Mac实测或业务缺陷。当前真实任务/模型能力与正式质量门依然分开；最新默认275、fresh PG两次324，细节见F3公开摘要。

**2026-12-21 39ed487 S6-first 实测。** 稳定 L0 后显式 5852 在新库完成 host 送达订单。`t28_4_s6_continue.py` 现按 actor/tenant/task、order/SKU/替换/数量/digest/有效期核审批，重复场景核零新回执/批准/库存。真实 S6 在读单与读品后、提案前因 pressure 2 停止并取消在途任务，无售后写。F2 未冻。formal runner 跨 CLI 资源基线本轮因 F1 未过而未改。默认回归 288、fresh PG 两次 337。
