# CartRemedy — 实际系统架构

本文件记录截至 [93f7424](https://github.com/JingleiCui/CartRemedy/commit/93f74247e8ec60beca13ab8608c076c0218fe7b1) 的实际组件与证据。目标设计见 [plan](plan.md)，唯一任务状态见 [tasks](tasks.md)，独立验收见 [evaluation](evaluation.md)。保留早期 SQLite/benchmark 实现依据和后续正式 PG 设计演进；不把拟实现能力写成完成事实。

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

上图描述组件关系，而不是宣称所有领域均已完成统一模型合同。正式业务与 Lab 沙箱走同一 Runtime 的不同存储/权限边界。

| 组件 | 实际源码及职责 |
|---|---|
| API 与身份 | `api.py` 将本地 bearer credentials 绑定服务端 principal；`business_api.py` 提供 cart、order、listings、preferences、notifications、proposals、fulfillment 等实际入口；Lab/SSE 同样校验主体作用域。 |
| Agent Core | `runtime/loop.py` 调用原生 `runtime/provider.py` Ollama adapter，保留 tool-call/result 配对，限制 rounds/tools/output/time，记录任务事件。Full profile 使用 role-filtered metadata、已确认偏好及相关上下文。 |
| 语义合同与规划 | `runtime/state.py`、`task_contract.py`、`intent.py`、`planner.py` 维护目标/约束/计划及进展；库存原生候选和局部修订有实证，四领域 registry 已存在，正常 Worker 通用决策/写后验证仍需接通。 |
| Context | `context_compiler.py`、`governance.py`：分层模型投影、C1–C3、C2 归档及 `read_tool_page(ref, query)` 授权目录查找、ContextManifest、actual/estimated usage 区分。 |
| Retail | `adapters/commerce.py` 由 immutable fixtures 与 SQLite/PG overlay 恢复 pinned Retail 后端，双方共享商品及库存；Checkout、aftercare、notifications 是本地扩展。 |
| Governance | `governance.py` 校验 schema/role/scope，确认写与 operation digest、expected business version、审批、幂等和实际 receipt 绑定。相同批准重试可读取既有 receipt；受 fence 保护的本地效果事务保存回执和事件。 |
| Storage 与 Worker | `storage/postgres.py`、`durable.py`、`worker.py`、Alembic `0001_initial_pg.py`；正式持久 task/session/event、approval、receipt、业务 overlay、知识向量、outbox 与 `task_jobs`；数据库时间 lease heartbeat、单调 fencing_epoch、`FOR UPDATE SKIP LOCKED`、取消与接管。SQLite WAL lite 保留单进程用途，fresh database 可从固定 fixture 初始化。 |
| 检索/记忆/技能 | `knowledge.py`、`skills.py`、`skill_candidates.py`，版本化政策和文档、BM25/本地 embedding/RRF、scope/version、明确偏好及审查后的候选技能。 |
| Agent Lab | `lab.py`、`lab_store.py`、`strict_scoring.py`、Alembic `0002_lab_experiments.py`；owner-scoped traces、支持的 deterministic replay、历史任务起点隔离重跑、PG 多 case dataset/run/sample/annotation、隔离 Retail SQLite 运行、已实现四领域 Oracle 类型及全宽 UI。实际非库存评分采集尚有缺口。 |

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
- **Domain Registry & Harness**（`src/cartremedy/domain_contracts.py`、`domains/{inventory,checkout,aftercare,analytics}.py`、`task_contract.py`、`intent.py`、`context_compiler.py`、`planner.py`）：`DOMAIN_REGISTRY` 已提供 Inventory/Checkout/Aftercare/Analytics 的能力类型和 ready-effect 分发入口；原 `_validate/_stage` 库存单例部分已替换，通用模型合同和 approval completion 尚未全部接通。`read_tool_page(ref, query)` 对已授权的完整归档目录执行 NFKC lookup，配合 `verify_catalog_name_lookup`、L0–L5 `compile_request_context` C1–C3。X2 已有真实长目录实证，完整用户目标校验仍需补强。
- **Full-Width PG Agent Lab & Oracle Types**（`alembic/versions/0002_lab_experiments.py`、`src/cartremedy/lab_store.py`、`strict_scoring.py`、`apps/overlay/workspace.tsx`）：PG-backed 1–8 case datasets、服务器注册 `SYNTHETIC_FIXTURES`、隔离 synthetic shopping actor、四领域 Oracle 类型、`score_domain_case`、全宽 Runs/Trace/Context 分段条/Task Inspector/Datasets/Experiments/Review，不再有闲置商城 assistant sidebar。已有真实浏览器证据，真实 checkout/aftercare observation、严格 analytics/trajectory、完整多 case 操作仍未全验收。

## 3. 已有技术实证及适用边界

| 已有实证 | 解释 |
|---|---|
| R1 真实 PG 两独立 Worker、SIGKILL/epoch=2 | 旧持有者拒写、接管终态 partial；恢复安全不等于业务成功。见 [T25 evidence](evidence/T25/README.md)。 |
| R1 真实 Medusa 写后断点 | 库存11→19，远端写1次、恢复写0次，effect_unknown/manual_action_required，无虚假 receipt；不承诺分布式 exactly-once。见 [原始记录](evidence/T24/r1-medusa-crash.json)。 |
| R2 库存语义规划 | 五个真实开发剧本含条件补货、修订、澄清、过期重规划；原生候选实证局限于库存领域，不将其他历史业务自动视为同机制。见 [T22](evidence/T22/README.md)。 |
| X2 Context 长目录 | 4轮、3工具、8668 input tokens、3次C2、严格通过、零库存写、Replay 200；一次开发成功，不将与旧 50176 的82.7%差异称为受控单因素收益。见 [原始记录](evidence/T22/x2-long-name.json)。 |
| R5 真实同窗 compiler-only | 库存只读 2/2 vs 2/2，legacy 10912 vs harness 11980 input；不声称总体效率提升。见 [原始记录](evidence/T29/r5-strict-compiler-eval.json)。 |
| X4 工作台 | 已有实际 PG+外部 Worker+浏览器全宽 Lab、Context 非空图及实验记录；报告 112 passed, 2 skipped, 1 deselected, 1 warning。实测不同于全部跨领域评分通过，旧截图不替代新验收。见 [T26 evidence](evidence/T26/README.md)。 |

历史六旗舰6/6、PG Retail 15/15、T19 custom-local τ-bench 1/5 对1/5、T29 SQLite 5/5 与 PG P1–P4 4/4 等仍按各自原配置报告，完整条件与记录见 tasks/evaluation。测试、真实模型、故障注入、隔离实验与浏览器验收的证据层次独立。

## 4. 当前源码已核实的支持边界

- `task_contract.py validate_contract` 仍有非 `manage_inventory` 写入拒绝；`worker.py execute_turn_runtime` 仍以 `needs_inventory_contract`/`structured_inventory` 为核心路由；`Controller.decide` 对已绑定 step 的审批后验证仍调用库存 verifier。四领域类型的存在不足以证明四领域共享真实运行链路。
- `verification.py verify_catalog_name_lookup` 只核验已匹配记录与当前库存，尚未证明用户原始要求全部完成；X2 具体成功记录仍保留，不据此夸大所有 lookup 的完成能力。
- `lab_store.py execute` 对 checkout/aftercare 仍传 None 作为 Observation；analytics 查自由文本总数，未完整实际采集类别报告；`score_domain_case` 部分非库存轨迹与安全未分离。此处必须由实际状态、事件与回执进行独立观察，不能从 Oracle 回填。
- `workspace.tsx` 已有真实全宽页面，但 Oracle 表单仍偏库存、样本数固定显示2，计划依赖以卡片呈现；真实逐 case 两策略比较与证据导航是剩余的既定功能验收。

这些属于现有需求的实际接入缺口。具体设计和验收只见 plan §14、evaluation §8、tasks 顶部。此文件不另建任务表；等源码和真实证据变化后原位更新相应实际组件，不重写其他历史说明。
