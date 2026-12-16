# CartRemedy 技术实施计划

## 1. 产品目标、基线与最终实施顺序

CartRemedy 是唯一的全场景电商智能体平台：Shopping、Merchant、Core、Lab，覆盖15类业务和6旗舰；不迁移旧项目、不新增商城功能。本轮是已建成产品的核心 Harness 深化与可靠性收尾，不是重建底座或引入新版本。固定基线 [168d86b](https://github.com/JingleiCui/CartRemedy/commit/168d86b2ddadca5fe8096805d00bce2a4449066f)。正式 PG17/pgvector、Medusa v2.18.0、独立 Worker、RAG、Skill 复用、历史起点隔离重跑均已有代码与实测记录；T18 6/6、T28 PG Retail 15/15、T29 P1–P4 4/4、历史 T19 1/5、81 项离线回归均保留为原配置下结果。它们不证明新策略的质量。

实施顺序：T23/T25-B 与 T24 的安全收尾先于新状态写入；T22 内依次统一契约、Intent、Context、Planning；T26 将真实事件接入 Lab 和实验；T28/T29 联合回归及对照；T15/T30 完成交付准备。T25-A、T21、T27 等正确实现直接复用，不重跑历史独立集。任务编号与既有依赖不改，按 tasks 顶部本轮子门推进（基础依赖使用历史已通过版本，避免 T22 与 Worker 互相等待）。不再新增业务或框架；最后以实际验收冻结。

## 2. 架构与不变量

| 层 | 组件与数据流 |
|---|---|
| 应用 | 上游 Retail Next.js 双端 UI 与自有 overlay、Generative UI、SSE、审批卡、Lab；不重写完整商城 |
| 接入 | FastAPI 负责身份、session、事件、任务提交、取消、host 审批；统一 API 和服务端主体，不由模型决定身份 |
| Harness | 现有 Python RunLoop、Ollama Provider、Domain Profile、Intent/Goal、Context Compiler、Skills、Tool Registry、Evidence Router、Completion Gate |
| 执行 | 持久 job/step、Worker、lease/heartbeat/fencing、事务、outbox、proposal/approval/receipt、独立验证 |
| 数据 | 正式 PostgreSQL + pgvector；SQLite 显式 lite；Retail 本地业务与控制面共享同一事务域；Medusa 独立业务 DB/API |
| 横切 | OpenTelemetry、Trace/Replay/Fork、策略版本、回归与评测；τ-bench 进程及业务数据独立，只复用实际已验证的 Provider/协议 |

Python 3.12、uv、FastAPI、asyncio、Pydantic、httpx、SQLAlchemy 2（现有同步 QueuePool；阻塞数据库操作明确线程边界）、psycopg 3、Alembic、pgvector、pypdf、已有 BM25、Ollama、本地 MCP SDK、pytest、Playwright、Docker Compose。PG 17 为首选目标，实际可用兼容版本与镜像 digest 在探针锁定，不猜测版本；Medusa 使用稳定社区版与官方 starter。Ollama 原生 host 运行以利用 Apple Silicon，默认无远程付费模型。Redis/Celery/ES、独立 OCR、cross-encoder、ANN、多 Agent 等仅有实际价值才采用；不因技术栈数量重构。所有已锁定上游依赖不擅自升级。

**不变量：** 服务端角色与 owner/tenant/backend scope；所有业务事实有来源、对象版本、有效期；程序确定性检查金额、库存、资格；敏感变更必须先 staging 再 host 批准，审批绑定操作摘要与业务版本；写入、回执、事件与真实目标验证分离；等待审批和用户澄清不自动执行；模型输出不是授权；RAG、工具结果、Skills 不能扩大权限。已验证的 F2/F3/F6 提案与续接机制不回退。所有付费 API 禁用，无真实支付、发货、营销投放。

## 3. T25-A 正式 PostgreSQL 数据底座

### 3.1 当前底座（保留）

PostgresStorage、Alembic、PG17/pgvector 与正式 CLI 已有真实证据（T25-A）；不再迁移整套存储或重装已可用环境。若本轮新增状态/实验元数据，采用最小向后兼容字段/迁移，在独立测试库验证。正式 PG fail-closed、lite 显式选择，历史数据保留。

### 3.2 存储归属、逻辑数据契约

| 数据 | 核心字段与约束 | 归属 |
|---|---|---|
| Session / Task / Checkpoint | 服务端主体、backend、profile、task revision、status、goals、constraints、step、预算、版本 | PG 正式控制面 |
| Events / Outbox | event id、session 单调 seq、task/trace、类型、时间、payload ref、消费去重键 | PG 同事务 append；SSE 游标补发 |
| Proposal / Approval / Receipt | 操作与参数 digest、owner、对象版本、有效期、审批决定、幂等键、回执和业务版本 | PG；批准与业务效果按事务验证 |
| Retail 业务 | catalog overlay、cart、order、inventory、pricing/promotion、履约、售后及版本 | 正式 PG 同库，lite SQLite 单独运行 |
| Knowledge / Evidence | 文档版本、chunk、向量、owner/role/tenant、来源/页码、digest、有效期 | PG/pgvector |
| Memory / Skill | owner、来源、授权、状态、版本、内容 digest、撤回 | PG；技能文件可作为可信初始来源 |
| Subscription / Notification / Job | 条件、事件游标、状态、可用时间、owner/lease/epoch、去重键 | PG |
| Medusa | 独立商品、购物车、订单、库存与业务工作流 | 独立 Medusa DB；CartRemedy 只保存外部引用、提案及可核验回执 |

优先沿用现有 Pydantic 类型、ID、唯一键及业务契约；只有缺失字段才增加。明确每个旧表和直接 SQL 调用的迁移映射，避免同时维护两个权威库。不同 backend 必须有独立 scope，不能仅凭资源 ID 判定归属。对任务/事件/提案/回执使用唯一约束、外键、必要索引及 revision CAS；业务金额用整数 cents/Decimal。历史数据若需要迁移，先备份只读导入新库，核对行数、关系、业务谓词；seed/reset 只操作隔离环境，不能清空用户旧库。

### 3.3 Repository 与事务边界

统一 Storage/Repository 接口覆盖 CLI、API、business_api、governance、commerce、knowledge、durable、lab、skill_candidates 及 verification。正常服务启动按显式 storage/backend profile 选择。默认 PG 缺连接即健康失败，不静默回退；lite 明确选择。使用现有 SQLAlchemy/psycopg QueuePool，Alembic 版本化 migration；稳定 SQL 可复用但必须共享 Unit of Work。每个并发任务独立事务/session，禁止在模型推理或外部 HTTP 期间持有数据库锁或共享数据库连接或 session。同步库调用不阻塞 ASGI event loop；已有同步模块先明确线程/异步边界再迁移。

本地批准操作事务内：锁定合法资源和任务，核验主体/版本/摘要/幂等键；执行业务效果，保存回执、审批状态、任务进展及事件/outbox；失败整体回滚。重复审批只有同摘要、同主体、同业务命名空间才能返回原回执。未知外部效果不在本地伪造成功。只读查询使用安全快照、参数化查询及权限过滤；模型 SQL 仅允许只读受限 view、单 SELECT、AST/函数/表白名单、timeout/limit，数据库权限纵深防御。

### 3.4 验收

真实 PG migration/seed/reset、正常 API 实际读写与独立数据库读回、权限和 CAS、事务回滚、重复审批及重启、真实 F2/F5 基础闭环；核对 PG 模式不存在 SQLite 隐式权威状态。lite 关键回归通过。T25-A 的交付是可运行的正式数据底座而非只有 PG DDL。T25-B 在任务调度就绪后完成并发部分。

## 4. T21 领域知识库与 Agentic RAG

保留 knowledge.py、pypdf、现有导入和 `/kb/*`、search_knowledge、BM25/RRF，迁移存储和真实向量检索，不重新做 RAG Demo。文档支持 PDF、Markdown、已有 JSON/Text；扫描件无 OCR 时准确返回降级信息。文档/chunk 记录 source、页码/位置、owner、scope、版本、hash、embedding 模型及维度。新文档先解析、切分、embedding 与完整性检查，旧版本在构建期间继续服务；短事务原子激活新版本；删除时立即排除检索并处理索引失效。Embedding 与解析不在 DB 长事务内。初始切分400–600 tokens、重叠约60–80作为历史候选参数，沿用已有有效配置，按开发集调整。

两路召回先按权限及 active version 过滤：稀疏为现有真正 BM25，密集为 pgvector 余弦等与当前 embedding 匹配的距离；两路各取适量候选，按相同 chunk ID 用 RRF 融合（倒数排名，k 初始60），可选重排必须有开发集对照。BM25 版本缓存按索引快照与权限失效；禁止跨租户混用。精确向量召回是基线，HNSW 在实际数据规模和延迟证明需要时才使用；记录过滤后召回完整性。引用包含 chunk/source/version/page，返回前再次核验，过期证据不参与写入。独立事实从真实 API/SQL 读取，不将知识库价格或库存当实时真值。无答案、权限拒绝、解析失败返回清晰状态，外部文档不得作为操作指令。

证据路由：政策/说明→知识库；商品属性→结构化 filter+语义；实时订单/库存/金额→业务 API；分析→只读 SQL；偏好→Memory；操作知识→可信 Skills。真实图像属性提取沿用已有能力，不冒称独立以图搜图。验收版本切换并发、删除、权限、实际 pgvector 检索与 PDF 引用模型问答、同义/硬负例/无答案独立检索；分别报告 BM25/Dense/RRF 及已启用重排 Recall@K、MRR、延迟。历史4条检索数据不能外推为普遍质量。

## 5. T22：统一任务认知与决策 Harness（本轮主设计）

### 5.1 目标、保留边界与调用链

基线固定为 168d86b。已有 `runtime/loop.py` 的原生工具调用、预算、有限解析重试，`context.py` 的约束合并和历史选择，`planner.py` 的领域模板/DAG，`worker.py` 的真实运行时，`governance.py` 的提案/审批、`verification.py` 的独立读回全部复用。现状是关键词模板覆盖有限、上下文主要首轮组装/字节裁剪，plan 的资源匹配有错误回退。目标不是模仿旗舰产品外观，而是将经过核实的 Goal/Steering、Context Projection、Progress Ledger、Trajectory Evaluation 机制转化成同一条真实业务调用链。

正常 HTTP turn/显式续接/主动事件 → 现有 PG job → 独立 Worker → 读取权威 TaskState → 意图差量更新 → 复杂度选择 → 需要时计划 → 每次模型调用前编译 Context → 原生模型工具调用 → 确定性治理 → 证据/进展更新 → 下一轮。等待澄清或审批时释放 Worker；下一次合法输入/审批另起持久 job。任何执行路径均使用同一 scope、预算、fencing、事件与 Completion Gate。Lab 读取这些真实事件，而非另造一套 agent。基本模式保留；深化策略作为 full 内部可配置策略（旧 full 保留用于公平对照），不是新产品版本。

### 5.2 权威状态与持久化协议

以现有 `runtime/state.py` 的 Goal、Constraint、PlanStep、TaskState、Event、Budget 为唯一权威任务状态；新增必要字段或小型附属记录，避免重复的 Intent/Plan/Progress 表。字段为逻辑契约，按实际 Pydantic/Storage 最小迁移实现，PG 与 lite 都能读取旧任务，旧数据无新字段时明确默认/未知，不制造历史证据。事件是审计事实、TaskState 是当前权威投影、业务数据库是业务真值；不要求把全系统重写成 Event Sourcing。事件 append 与状态 CAS 在短事务中绑定相同 revision；运行时不能只相信旧 prompt。

| 对象 | 必需信息与规则 |
|---|---|
| Goal | 稳定 ID、用户目标、具体资源或未解析指代、来源消息 ID、显式性、优先级、完成谓词、状态、revision。结果目标与达成路径分离。 |
| Constraint | 类型、规范化值/单位、hard 或 preference、作用目标/对象、来源、有效/被替代/待确认；用户明确修改才替换；安全策略不允许由用户覆盖。 |
| Intent revision | 当前/前一 revision、目标/约束增删改差量、未决问题、用户确认、引用来源、授权边界；自然语言不能改变 principal/角色或审批权限。 |
| PlanStep | 稳定 step ID、goal IDs、动作或能力、资源选择器/绑定 ID、参数约束、依赖、条件谓词、状态、证据/receipt ID、版本。允许计划未确定资源但禁止把任意资源的读取当已绑定对象完成。 |
| Progress | 已核实事实引用、待调查问题、无进展计数、下一步候选、阻塞原因、已完成效果与仍未满足目标；从同一 TaskState 和事件派生。 |
| Evidence | source type、source ID、对象 ID/version、scope、freshness、摘要/内容引用、digest；文档、实时业务事实、工具错误区分。 |
| Question | question ID、task/intent revision、所缺字段、问题文本、可选项（必要时）、状态、回答事件；不把澄清等同审批，不因猜测自行填硬约束。 |
| Context manifest | run/attempt、model request ID、task/intent/plan revision、策略版本、分段来源、工具 schema digest、保留/裁剪/归档理由、估算 token、实际 provider usage（分别记录）、约束校验结果。 |

事件至少覆盖 intent.updated/clarification.requested/answered、plan.created/revised/step_transition、context.compiled/compacted、progress.assessed、model_request/response、tool_call/result、proposal/approval/effect/receipt、verification。沿用当前命名规范映射，不复制已存在事件。事件关联 session/task/job/epoch/turn/request/step，敏感信息脱敏，禁止将 hidden reasoning 作为必要证据。状态变更具备 CAS 和幂等键；旧 lease、过期 revision、已取消任务不得写权威进展。

### 5.3 Intent Engineering：目标契约与动态用户干预

参考 Codex 的 Goal 与 steering（HR-R01）、Claude Code 的只读澄清（HR-R02）、Anthropic Commerce 的业务 grounding（ED-R05），DeepSeek Harness 的结构化用户问题为补充（HR-R06）。不引入每轮 Intent LLM。简单明确请求保留现有直接路径与确定性解析；存在多目标、条件、跨轮指代、约束变更、歧义或复杂写入时，优先在当前正常模型决策中以结构化内部能力提交 Intent delta；若当前 provider 无法可靠输出该结构，允许一次按需原生结构化提取，失败最多一次纠正后返回澄清或保留旧状态，不正则猜 JSON 或把文本直接当授权。模型负责语义候选，服务端验证 Schema、单位、范围、来源、资源引用、冲突和权限。内部能力不产生业务副作用。确定性规则用于金额/数量/明确硬条件和领域模板先验，不以关键词匹配作为唯一复杂意图入口。

处理顺序：先确认输入属于当前任务还是新任务（显式 continue_task 优先；不明确时询问，不合并陌生任务）；读取有效目标和约束；提取用户增删改及指代；校验来源和冲突；将有效差量 CAS 持久化；仅使受影响的证据/未执行计划/旧提案失效；保留已完成回执，并在需要逆操作时提出新提案。指代优先引用用户明确选定的卡片/资源 ID 或最近合法事实；两个候选无法区分且影响结果时询问。多约束冲突优先显式新值和安全规则，无法确定优先级则暂停澄清。偏好不能覆盖硬预算，未明确的支付/库存事实必须读真实接口，不能由模型补齐。

执行中 steering 不需要新 websocket/多 Agent：利用现有 session、事件和 continue 入口；增加或复用 revision 绑定的修改事件与取消/安全边界。对于正在运行的任务，将修改排入持久输入，在下一安全边界使旧计划停止继续提案并读取新 revision；若暂不支持运行中无缝更新，可先安全暂停旧 job 再合法续接，明确 UI 提示。用户变更发生于真实外部 effect 之后不能自动撤销已执行操作；unknown effect 先对账。审批绑定 intent revision、proposal digest、业务版本、principal/backend；旧审批失效时显示理由，不把修改 intent 当批准操作。

验收：中文和英文未匹配现有关键词模板的组合任务；两个不同对象的多目标；后续修改预算、移除一个目标但保留其他约束；歧义指代需要真实用户回答后恢复；安全规则、身份、授权不因文本被覆盖。以真实 TaskState 差量、事件、实际工具调用和独立业务结果验收，不仅检查提取函数输出。见 evaluation 的 H-INT 用例族。

### 5.4 Context Engineering：每次推理前构建模型视图

参考 Codex compaction（ED-R02）、Claude 按需加载（HR-R02）、Pi transformContext（ED-R01）、OpenHands 事件视图及 Condenser（HR-R04）、Oh My Pi 历史裁剪/分支摘要（HR-R05），DeepSeek 的来源范围记录仅作为辅助。上下文不等于全量事件、数据库或长期记忆；每次调用模型前从最新权威任务状态与授权事件投影，保持原始事件可追溯。不要重写存储和 provider；在现有 run_turn 请求构造前建立统一 compiler hook，worker 提供 task/skill/evidence 读取器、governance 提供合法工具及结果引用；记录模式、回放兼容及可选策略开关。计划推进、澄清、证据变更时下一轮能看到新状态，不能只拼首轮 prompt。

| 分段 | 选择和保护规则 |
|---|---|
| 稳定指令 | 角色与业务边界、工具契约和不可覆盖安全规则；稳定顺序有助于缓存，但没有实测不声称缓存命中收益。 |
| 保护状态 | 当前目标、hard constraints、待澄清、有效 proposal/receipt、已确认事实和计划 ready/blocked 步骤；保留结构化值及来源，摘要不得替代。 |
| 当前证据 | 根据当前 goal/step/resource 选取真实、合法且未过期的事实；按需读 API/SQL/RAG，不盲目预加载完整商品表。 |
| 工具、Skills、Memory | 首先过滤 principal/backend/role，再按阶段/任务相关性选；保留必要调查、审批/澄清/恢复能力，候选不足有限扩展；每次加载记录版本及依据。 |
| 近轮与历史引用 | 完整保留当前未闭合 assistant/tool 组、当前用户输入及必要近轮；已完成且无关的大结果归档，保留可检索授权引用。 |

预算策略：按实际 provider context_window 计算输入容量，扣除输出预留、协议和视觉预留；若有模型对应 tokenizer 则使用，否则使用可验证的保守估算（记录 estimator/version），不得把 UTF-8 字节直接当 token 或假报精确分段。实际 provider prompt/completion usage 单独记录；将估算与实际比较，必要时调整保守余量。初始 soft 阈值设可配置为输入容量的 75%，hard 阈值为输入容量；不是跨模型通用最优值。每轮检查而非只在 overflow 后处理，保护内容超预算则明确停止/澄清，不删除 hard constraints 或强塞错误请求。默认 full 16K、basic 8K；公平实验固定同一窗口。

分级压缩：C1 去重、字段投影、紧凑结构，C2 完整已闭合工具组归档并保留 source event IDs、摘要和分页引用，C3 从 TaskState/receipts/必要事件重建上下文并重新加载合法 Skills，C4 仅仍超过软阈值且有可丢弃历史时调用受预算约束的语义摘要；摘要必须保存来源范围、标记衍生信息、不改变约束/权限/业务事实，无法验证就回退确定性投影或安全停止。禁止跨工具配对切断、删除最近用户输入、把过期数据当实时事实；禁止每回合固定摘要。记录压缩前后估算、策略、source IDs 与 invariants。大工具结果先投影和现有分页接口，必要时按 ID 重新拉取；外部内容只作数据，不能注入指令或工具权限。

验收：构造长历史、重复大结果、旧价格/约束与最新更新的冲突；确认模型实际收到重建后的最新 hard constraints、计划和当前事实；验证全部原生 tool 消息配对，缺失引用时可重新读取且不越权。运行实际模型的长任务对照与小型同窗口消融；不以截断更多或 context 未触发作为改进证据。记录 Context Manifest 并在 Lab 实际查看。

### 5.5 Planning Engine：目标导向混合计划与双账本

借鉴 Codex Goal/Plan 的分离、Claude 只读调查、Magentic-One 的 Task Ledger/Progress Ledger（HR-R03）。只学习双层协调、停滞检测和局部更新，不引入多 Agent 或每轮额外规划器。简单查询直接 ReAct，普通领域任务沿用 Skill，复杂多目标/条件/依赖采用动态 DAG，敏感写始终走现有确定性治理；长任务使用现有 PG Worker。计划模板是领域先验和兜底，不是任意语义计划的替代。复杂任务的模型在实际决策中提交结构化 plan candidate（或一次按需规划调用），服务端校验 DAG、能力/目标/资源映射、预算、条件和授权；失败有限纠正或要求澄清。不得直接生成或执行 Python/SQL 任意代码，不以候选计划批准业务写入。

Task Ledger：已知事实（带证据）、待调查事实、假设（未核实）、目标/约束与当前 DAG。Progress Ledger：当前 ready/blocked、已验证结果、最新状态变化、未满足目标、停滞原因及候选下一步。两者是同一权威 TaskState 的投影和事件，不复制数据库真值。只读探索可在合法范围进行；高风险写的资源、必需依赖、证据、版本和审批由程序强制校验。读成功只有匹配 step ID/action/resource/谓词才完成；明确资源不匹配必须不推进，不回退至其他资源。未绑定的探索步骤只能按明确规则绑定一次，绑定需有真实返回 ID/证据。提案状态是 staged，不是 completed；审批回执推进其对应计划 step，不另造无关重复 step，真正目标仍须独立验证。依赖未知或环拒绝，条件分支的 guard 必须来自可信业务证据；未满足条件不执行该分支。未匹配计划的高风险工具不可绕过依赖，进入合法补计划或澄清；简单任务无显式计划时仍执行现有业务前置规则。

每个工具结果、拒绝/澄清、用户修改或业务版本变化后重新评估进展。无进展信号：相同规范化工具参数和等价结果连续重复、没有新证据或 step 推进、明确前置失败、业务状态变更。默认连续两次无进展进入一次有限诊断/局部重规划（阈值可配置，计入总预算）；重新规划仅修改受影响的未完成步骤，保留仍有效的已完成步骤和 receipts；已完成的历史效果不抹除，证据过期时另加重新调查步骤。无可行路径或预算耗尽，返回带依据的 waiting_user/partial/failed，不假称完成。不要用字符串中出现某个数字、模型自报成功或 plan 无待办代替独立目标验证。

验收：真实模型从未见开发输入生成非硬编码的多资源 DAG；故意先调用依赖未满足的写工具被拒；读取 A 不推进 B；真实业务变化或预算变更触发局部 replan 并保留不受影响的已完成回执；错误工具重复导致可解释停止或有证据的新动作；复杂任务实际使用 ready steps/最新证据，简单任务不新增 Planner 模型调用。无需把所有15种业务写成固定模板。

### 5.6 与已有安全机制和可观测性的集成

将 worker/job 持有权传递给执行上下文，所有权威状态、提案、进展、终态与业务写提交时校验 fence/revision；过期 worker 只能产生明确标为非权威的诊断（可直接丢弃），不得更新有效 trace/task。取消或心跳失败停止模型/工具调度，不能保证撤回已提交或在途远端效果，须保留回执并对账。具体见 §6–7。所有新增策略事件与现有 Trace API、SSE 和 Lab 同源；同一模型响应的调用与结果相关联，独立验证器不暴露测试答案。验收见 tasks 和 evaluation；实际运行证据才能关闭任务。

## 6. T23/T25-B Durable Execution 与多 Worker

### 6.1 持久任务状态机

已有 PgJobQueue、AgentWorker 和正常 API 投递；保留自动接管和显式续接。补齐活跃 job 与启动扫描一致性、取消、租约失效时状态写治理。正常 API 持久提交 job、输入、task revision、预算、step checkpoint 和所需证据引用；Worker 读取合法 job，安全边界保存进展。核心状态为 ready/running、waiting_user、waiting_approval、effect_unknown、verifying、succeeded/partial/failed/cancelled；状态迁移由事件、CAS 和谓词控制。等待用户/审批释放 Worker；批准、澄清、事件或取消以持久且去重的消息驱动，SSE 从事件游标读取。订阅通知用 durable cursor、outbox 和去重键。恢复顺序：读取当前状态和回执→核对独立事实→调度尚未完成且可恢复的步骤；等待审批不自动执行，未知效果先对账。模型非确定性决策只在未提交边界重新生成，已完成副作用不重放。仅有回执不能推断全部目标完成；预算、原约束及已验证步骤跨重启保留。

### 6.2 多 Worker 数据契约与竞争算法

PG job 具有 job ID/task ID、priority、available_at、status、owner、lease expiry、单调 epoch、attempt_count、最大运行时重试、输入与 revision、时间和唯一去重键。领取时在短事务中从就绪或租约已失效的 job 选择一条并锁定，跳过其他 Worker 已锁行（SKIP LOCKED）；更新 owner/expiry/epoch/attempt 并返回持有权，提交后才调用模型。使用数据库时钟，避免客户端时间漂移；已有 job 原子领取避免缺失 lease 行并发插入。心跳只有合法未过期 owner/epoch 可以续租；过期持有者不得复活。等待审批、取消、终态释放持有权；epoch 不因删除 lease 行重置，退避、最大尝试和公平性有明确策略。

### 6.3 Fencing 和效果原子性

实际本地副作用事务同时核验当前 owner/epoch/expiry、任务版本、授权 digest、对象版本、操作幂等键；必须拒绝过期 Worker 的业务写，而不是只拒绝回执提交。效果、回执、审批状态、进度、事件/outbox 同库事务提交。若数据库或网络故障使响应丢失，读取持久 receipt 并对账，不默认重放。Medusa 在不同事务域，使用可核验 operation intent、官方业务接口、可证明的幂等能力和独立读回；本地 epoch 无法替外部 API 实现 fencing，不能声称跨系统 exactly-once。没有安全对账能力时失败关闭/人工介入。Worker 并发执行和模型推理并发分离，模型按本机内存使用有界 semaphore，真实多 Worker 不等于同时载入多个模型。

### 6.4 真实验证

T23 先真实 PG 单 Worker：写前/模型前/写后响应丢失 kill/restart、自动恢复无需点击、待审批不写、事件重放去重、取消/SSE；T25-B 再两个独立进程抢同一 job、初次领取、过期接管、旧 Worker 复活写入拒绝、长任务续租、并发隔离、重复审批、故障事务回滚、独立业务读回。离线双线程只是历史回归，不替代真实 PG。记录实际进程、DB 状态、故障时点、效果数量与耗时；不持锁等待 LLM。

### 6.5 本轮可靠性修复（先于 T22 新状态写入）

基线 `worker.py` 的 heartbeat 失败只 break，run_turn 仍可能继续；`governance.py` 的 staging 与读后进展、Worker 的 record/checkpoint 未统一携带 job fence；`durable.py.cancel_task_jobs` 取消 job 不等于停止模型，且启动扫描可能触及合法活跃任务。实现最小共享 execution context：每个 job 的 owner/epoch/revision 在状态、事件、预算、提案和最终提交的短事务中验证，涉及业务效果仍复用原审批事务；心跳失败/取消立即停止调度并取消可取消请求，已在途操作按已提交/unknown 处理。状态更新与 job 终态一致，取消操作不能把已发生真实效果伪装回滚。PG 过期、取消、被接管、最大重试耗尽明确状态；启动扫描只处理无有效租约的任务，task 与 enqueue 的崩溃间隙要原子提交或可检测安全补投，不让孤立任务永久运行。Worker 循环对单 job 错误记录并继续服务，不能让普通失败杀死整个 Worker。保留历史部分完成和已确认回执。

验收：两个真实独立 PG Worker，在模型/提案阶段暂停旧 Worker、租约过期接管后恢复旧进程；检查旧进程不能提交有效事件/状态/提案，合法 worker 正常推进。真实 API cancel 后旧模型响应不能产生有效提案，重复取消与终态一致；有回执的操作保留。kill/restart 和活跃 Worker 并存启动时不得错误中断活跃任务。保持已有真实审批/幂等/多 Worker 测试，不依赖只调用队列 callback 的测试。

## 7. T24 Medusa 独立真实后端

复用 adapters/medusa.py、现有 ToolRegistry 与治理、HTTP 契约测试；正常 CLI 已接入真实 backend selector；保留已有真实读写闭环。固定社区版 starter 和实际依赖/许可证，独立 PG 数据库、区域/货币、销售渠道、商品规格、库存 location、测试支付 seed。参考 research ED-R12 的官方 cart complete 及 inventory route，按实际安装版本校验 API schema 与权限；上游研究 commit 不是运行依赖版本。避免 Enterprise 材料和付费服务。不直接写 Medusa DB、不真实付款/发货。

| 业务能力 | 交付与安全约束 |
|---|---|
| 商品、规格、库存 | Store/Admin API 根据角色访问，真实对象标识及版本/证据 |
| 购物车 | 会话绑定所属用户、backend 与 cart；真实加购、价格、库存；不使用 Retail cart ID |
| 模拟订单 | host 确认总价、版本及授权；官方 complete workflow，真实 order readback；测试支付 |
| 商家库存 | Admin scope 仅服务端持有；读取 location/版本、无副作用提案、审批后更新、独立读回 |
| 售后及其他 | 以实际官方支持矩阵为准；不能安全支持的操作明确拒绝，不将 Retail 模拟退款作为 Medusa 成功 |

后台凭证仅服务端管理，backend ID 与 session/evidence/proposal/receipt 全链一致；外部写未知依实际官方可核验能力处理。仅发送 Idempotency-Key 不证明上游支持。正常 Agent 入口两条真实闭环：消费者购物与结账；商家库存变更。实际 HTTP、前后状态与批准证据脱敏记录；MockTransport 不替代。

### 7.1 本轮外部操作未知结果恢复

基线 Controller.decide 已经写 operation_intent 并在事务外调用远端 handler，但持久 intent 无 receipt 的恢复须在任何再次调用远端前识别。按 proposal/operation key/digest/principal/backend 读取既有 intent；先独立读回对账，确认该次效果才持久 receipt；无法区别旧状态、其他操作者或部分效果时置 effect_unknown/manual_action_required，不自动重新提交。不要重复插入 approvals；未知状态标记和回执提交均验证 job fence，不允许旧 Worker 覆盖新持有者；远端调用期间续租/取消策略应安全，不能以本地 epoch 代表远端锁。预先获取的远端版本读取移出长期锁事务，提交 intent 时再次检查本地授权与版本；远端并发无法原子验证的边界如实说明。通过真实 Medusa 隔离环境一次写后、回执前中断（可控制本地响应丢失），另 Worker 重领只对账或安全停住，独立核验效果数量；至少保留已有购物/库存正常路径。禁止盲重试和跨系统 exactly-once 宣传。

## 8. T26 Agent Lab：本地 Agent 工程与评测工作台

参考 LangSmith/AgentEvals（HR-R07）、Langfuse（HR-R08）、Phoenix（HR-R09）、Inspect AI（HR-R10），结合现有 Lab、事件存储、SSE、OpenTelemetry 与真实任务。无需接入云平台、部署额外服务、复制全部功能；保留 `lab.py`、API 和 `apps/overlay/workspace.tsx`，实现以下可见能力。每个显示项都来自真实可授权的数据，缺失标 N/A，不造 token、score 或模型推理过程。

### 8.1 Trace、Context 与 Task Inspector

在现有 Lab 页增加清晰的视图或 Tab，避免后台表格堆叠。Trace Explorer 按 session/task/run/attempt 展示时间线和可折叠 model/tool/plan/approval/verification span，关联 request ID、job epoch、错误和耗时，保留现有原始事件查看。Context Inspector 选择某次 model request，显示规则/任务状态/工具/证据/历史/Skill 各段的 token 估算、provider 实际总 usage、窗口占用、压缩原因与来源引用、保护状态验证结果；无数据的历史 trace 显示未记录，不能回填猜测。Task Inspector 显示 Intent revisions 的差量、硬/软约束、当前 DAG 的 ready/blocked/completed/staged、所依赖事实及 receipts、重规划原因与独立完成判定。OpenTelemetry 在实际模型/工具/关键状态边界建立关联 span；不需要外部 collector，数据库事件是持久证据，内存 exporter 仅诊断。读接口按现有 owner/role/backend 授权；trace/export 内容脱敏、限制大小，保留结构化字段，不泄漏密钥、其他用户数据或隐藏推理。

### 8.2 Replay 与 Fork 的诚实边界

- Offline Replay：消费已保存的请求/模型/工具结果和相关状态，只回放记录，不调用真实模型、不进行外部写入；配置、schema、上下文或调用不匹配显式 divergence。
- Current snapshot rerun：基于当前经授权 Retail 数据的隔离副本，允许真实模型运行，独立 run ID；原业务数据库和远端写端点绝对不可达。
- Historical turn-start snapshot rerun：现有 `capture_scoped_snapshot` 保存的是 turn_started 时刻业务快照；恢复该时刻的授权事实、原任务输入及可用的 intent/constraints/strategy/seed 元数据，重新生成决策。没有保存的历史上下文/图片/证据/版本标明缺失并拒绝不支持的比较；不声称任意中间 checkpoint 时间旅行。保留现有历史 mode API 兼容，UI 文案明确“历史起点重跑”。若确实记录了中间 checkpoint 的任务状态、完整授权业务版本及可恢复输入才可称该 checkpoint fork；本轮不强制任意点恢复、不全量复制数据库。

Fork 必须检查 principal/backend、snapshot hash、source task/revision、实际 snapshot scope（merchant 若只有单商家沙箱边界需说明，不虚构多商家租户隔离）。来源不可用返回明确错误。真实 PG 回归断言隔离读取的历史库存值3、当前库17且原数据库无写入；记录实际 tool result 和 `forked.status`，不是只检查 mode 标签。离线 replay 统计真实零模型调用。

### 8.3 Dataset、Experiment、Scorer 与 Failure Analysis

保留现有本地 probes/pytest 与独立业务 oracle，增加轻量持久实验元数据及 UI，不建立庞大评测 SaaS。逻辑数据模型如下；优先现有表/JSON 版本字段，确有必要才用 Alembic 增量迁移，PG/lite 均支持必要读路径。

| 对象 | 必需字段与职责 |
|---|---|
| Dataset version / Case | dataset ID/version/digest、case ID、来源 trace、split（dev/regression/holdout）、输入/环境 fixture refs、合法用户响应与审批剧本、oracle refs、预期约束/禁止效果、敏感信息过滤；oracle 仅 evaluator 读取。 |
| Strategy | strategy ID/version、配置 digest、context/intent/planning 开关、model digest、预算、环境版本；安全门不可关闭。 |
| Experiment / Sample run | run ID、dataset version、strategy、模型/环境/seed/预算/重复次数、独立 sandbox、时间、trace refs、结果/错误、usage；失败和 timeout 不删除。 |
| Score / Annotation | task success、独立业务谓词、约束/授权、错误完成、轨迹规则、token/latency、可解释原因、scorer version；人工标签与机器分数分离。 |

从失败 trace 生成脱敏开发 case 草稿，经人工/host 确认输入、初始状态及独立 oracle 后进入 dev/regression；不从冻结测试或生产隐私数据生成训练/Skill。沿用现有运行器和隔离 fixture，按同一 case 和配置一对一串行比较旧 full 与候选，逐项展示成功、失败、变化、token、延迟。严格匹配只用于业务必需顺序及权限约束；允许不同合法探索轨迹，支持必要工具集合、偏序、参数谓词、禁止动作与独立 after-state。文本主观质量可人工 rubric，LLM judge 非必要且与业务真值分离。不能只评价最终文本或只计命中预设工具序列。

Failure Analysis：分类至少包含 intent/constraint、context overflow/loss、wrong tool/argument、plan dependency/stagnation、grounding/stale、authorization、provider、execution/recovery、completion、environment/evaluator。输出首个可证实异常的 event ID、后续影响、修复建议及不确定性；规则优先，可选本地模型辅助但不展示为根因已证实。实验 UI 支持选择已冻结的本地 dev dataset 与两种策略启动或读取本地实验 runner 结果；通过现有 API/CLI 安全隔离执行，禁止上传远程数据或对原业务产生写入。支持导出脱敏配置与逐样本结果，必要时人工审批策略激活；不得自动修改生产 prompt、工具授权或 Skill。至少完成一次真实失败→case→两策略隔离重跑→逐样本对照→人工选择或保留旧策略的闭环。失败不改善也是真实结论。

### 8.4 验收及边界

真实运行一条复杂任务后从 Lab 查到对应 intent delta、step 变化、context manifest、tool/result、审批与独立验证；实际浏览器检查三个 Inspector 和实验对照、失败定位及空状态；保存真实截图。至少两个不同权限主体反例、无数据历史记录、脱敏导出、断线重连；按 evaluation 协议保存实验记录。UI 不是硬编码示例，指标可追溯；不要求引入 LangSmith/Phoenix SDK 或完整可观测 SaaS。

## 9. T27 可信 Memory 与 Skill 经验复用

工作状态、长期事实偏好、程序性经验分层。Memory 按 owner/tenant/来源/授权/version/TTL 管理，显式保存、修改、删除；不把一次临时查询当永久偏好，不共享他人记忆。SkillCandidateStore 已有生命周期与 active_for；已有 Worker 加载 active_for 的真实证据；沿用，并将版本纳入新的 Context Manifest。候选仅从已验证开发轨迹提取抽象步骤及适用前提，剥离任务特定答案、敏感数据和不可信指令；不自动执行脚本。候选内容、触发条件、来源、digest、版本、评测配置与结果绑定；隔离回归通过后由 host 审核，激活版本唯一，支持拒绝、更新、撤回；修改后旧回归不能自动沿用。正常后续任务应真实加载选定版本并可追溯，撤回后不再召回。候选经验不是生产 policy，不得扩大权限。

验收：跨会话偏好、变更、删除、冲突、注入、角色/tenant 隔离；候选→真实隔离回归→审批→另一个未见开发表达中正常模型实际复用→撤回。记录实际 token、成功/失败与适用边界，未提高效果不宣称自进化增益。引用 Hermes 具体工具门禁与安全扫描机制，见 research ED-R03/04，不复制整个 memory runtime。

## 10. T28 双端正式产品集成

保留上游 UI/组件和当前正常用户入口。所有15类旅程在正式 PG/Retail 重置环境，使用真实本地模型，独立业务谓词判定，不由测试脚本直接决定工具/参数；人工仅补充真实信息及 host 审批。F1–F6、商品比较、偏好、视觉、购物车、客服、售后、订阅、分析、商品、库存、促销、营销草稿、履约、异常、审计按 spec 矩阵验证；至少一个商家促销/库存审批→消费者读到实际更新→模拟订单跨端链。Medusa 至少 T24 两条业务闭环走同一 UI/API/Harness，不要求 Medusa 支持全部 Retail 特有流程。浏览器验证真实商品卡/图表/审批、等待状态、错误与续接、SSE 重连、Lab 与证据引用；旧 lite 的15/15 原样保留为历史结果。所有核心安全反例通过才能完成 T28。

## 11. T29 完整独立评测

评测协议以 evaluation 与本节最新正式环境要求为准。原 T19 的公开 Retail custom-local 1/5 对1/5、T29 旧产品 H1–H5 5/5 对5/5、prompt token -15.1% 均保留，不跨集合计算提升率，不将单次小样本视为稳定泛化。本轮不重复 P1–P4 或 H1–H5；新策略采用 evaluation 中预登记的未参与优化的产品保留表达和 fixture，预登记任务 ID、seed、模型 digest、profile、环境版本、user/evaluator、预算及停止规则。相同条件比较 Basic/Enhanced；配置组合如实说明，不将8K/16K、路由、Skills 混合结果归因于单因素。正式运行后保留全部失败，不针对冻结集修复再重报。产品开发使用独立 dev/回归集；公开 Benchmark 若未受改动影响，不重跑旧题刷分；如改变实际协议，另冻结未见 test 并注明 custom-local。报告独立成功、错误完成、关键安全、Token/成功任务、端到端耗时、真实故障恢复与无重复效果、RAG 检索/索引指标，区分真实模型、回放和确定性测试。根据证据选择最简单可靠默认，允许没有提升的结果；不保证 SOTA。

## 12. T30 工程交付与持续开发规则

正式 PG/pgvector、API、Worker、双端 UI 可在干净环境复现启动（Docker Compose 或已验证同等方式）；Medusa 独立部署，Ollama 本机，lite 显式保留。实际 migration/seed/reset、锁定 Python/Node/容器版本、健康检查、日志、CI offline 和 PG 集成；干净环境验证真实批准业务、SSE、RAG、Lab 和浏览器演示。许可证及 NOTICE/素材归属核对，README、architecture、implementation-guide/interview 仅根据真实代码更新，明确上游复用和独立改造、评测限制及非生产上线。T30 所有技术门通过后记录技术交付；AGPL-3.0-only 已选且 LICENSE 已存在，修正第三方归属。Git 提交、push 与 release 由用户管理，Coding Agent 不执行；是否正式发布以实际状态为准，不以尚未运行的适配器宣称正式部署完成。

唯一任务状态 docs/tasks.md；无需全仓审查、重新设计或新增并行任务表。各任务只读相关 plan/research、现有源码和证据；优先成熟库与既有正确实现。所有本地零付费、已批准范围内的开发/调试/回归持续授权，取消固定开发批次次数与逐次询问；单任务预算、运行时有限恢复、正式独立评测冻结继续生效。遇到真实阻塞记录原因并推进其他依赖就绪任务；只有付费、重大范围/安全变化、不可逆操作、真实外部交易或许可/公开发布才请求用户决定。文档面向人阅读，代码、SQL、测试实现留在源文件。普通完成仅更新 tasks/evidence，实际方案或架构改变才更新对应文档。完成 T30 后停止范围扩张。

本轮干净启动补齐 Retail 固定检出、Node/npm 前端 build、数据库健康等待、API/Worker readiness 与真实浏览器操作；THIRD_PARTY_NOTICES 以 upstream/manifest.toml 的 commerce-agents 固定 commit、Apache-2.0 及实际依赖许可为准，不沿用错误仓库名。实际 architecture 与 README 只在真实验证后同步；学习手册与最终展示文案由 ChatGPT 依据最终源码制作。
