# CartRemedy 技术实施计划

## 1. 产品目标、现状与实施顺序

CartRemedy 是唯一的全场景电商智能体平台，包括 Shopping、Merchant、Core 和 Lab，覆盖 S1–S7、M1–M8 共15类业务和6个旗舰任务。目标是以真实电商业务证明领域感知 Agent Harness、多源证据、可靠执行、可观测评测及可信经验的工程能力，不重造商城，不迁移旧 RAG/旅行 Demo，不强制多 Agent、微服务或分布式中间件。

本方案基于 2026-12-16 的 GitHub 提交 [328f4e2](https://github.com/JingleiCui/CartRemedy/commit/328f4e293c9854bf08985be42fbaedd00d39d02b) 及已上传的实际任务表（Git blob 一致）。T18 六旗舰6/6、T19 本地独立公开题1/5对1/5、T28 Retail 15/15、T29 产品保留集5/5对5/5及73项离线回归属于历史真实结果。它们不证明 PG、Medusa、多 Worker 或任意未见请求已经通过。当前实现事实和测试记录见 architecture、tasks、evidence；以下为最终目标与实施契约，不把计划写成现状。

| 阶段 | 优先工作 | 通过门 |
|---|---|---|
| 已完成 | T01–T14、T16–T20 | 不重复既有 MVP、六旗舰和能力盘点 |
| 正式存储 | T25-A | 真实 PostgreSQL 进入全部正常业务链路 |
| 核心深化 | T21、T22、T23 | PG 知识库、真实计划驱动、自动恢复 |
| 真实业务与并发 | T24、T25-B | Medusa 真实接口、两个独立 Worker 与效果事务 |
| 可观测优化 | T26、T27 | 历史 Fork、实际 OTel、候选 Skill 真实复用 |
| 完整交付 | T28、T29、T30 | 正式 PG 双端业务、独立评测、可复现交付 |

T24 在 T25-A 后可与其他依赖就绪任务顺序推进；精确依赖见 tasks。T15 是已通过技术门的 MVP 历史发布里程碑，只剩许可证与实际发布授权，不阻塞研发。保持任务编号，T25-A/B 是 T25 子任务。不新增范围，不再进行全仓技术审计。

## 2. 架构与不变量

| 层 | 组件与数据流 |
|---|---|
| 应用 | 上游 Retail Next.js 双端 UI 与自有 overlay、Generative UI、SSE、审批卡、Lab；不重写完整商城 |
| 接入 | FastAPI 负责身份、session、事件、任务提交、取消、host 审批；统一 API 和服务端主体，不由模型决定身份 |
| Harness | 现有 Python RunLoop、Ollama Provider、Domain Profile、Intent/Goal、Context Compiler、Skills、Tool Registry、Evidence Router、Completion Gate |
| 执行 | 持久 job/step、Worker、lease/heartbeat/fencing、事务、outbox、proposal/approval/receipt、独立验证 |
| 数据 | 正式 PostgreSQL + pgvector；SQLite 显式 lite；Retail 本地业务与控制面共享同一事务域；Medusa 独立业务 DB/API |
| 横切 | OpenTelemetry、Trace/Replay/Fork、策略版本、回归与评测；τ-bench 进程及业务数据独立，只复用实际已验证的 Provider/协议 |

Python 3.12、uv、FastAPI、asyncio、Pydantic、httpx、SQLAlchemy 2 async、psycopg 3、Alembic、pgvector、pypdf、已有 BM25、Ollama、本地 MCP SDK、pytest、Playwright、Docker Compose。PG 17 为首选目标，实际可用兼容版本与镜像 digest 在探针锁定，不猜测版本；Medusa 使用稳定社区版与官方 starter。Ollama 原生 host 运行以利用 Apple Silicon，默认无远程付费模型。Redis/Celery/ES、独立 OCR、cross-encoder、ANN、多 Agent 等仅有实际价值才采用；不因技术栈数量重构。所有已锁定上游依赖不擅自升级。

**不变量：** 服务端角色与 owner/tenant/backend scope；所有业务事实有来源、对象版本、有效期；程序确定性检查金额、库存、资格；敏感变更必须先 staging 再 host 批准，审批绑定操作摘要与业务版本；写入、回执、事件与真实目标验证分离；等待审批和用户澄清不自动执行；模型输出不是授权；RAG、工具结果、Skills 不能扩大权限。已验证的 F2/F3/F6 提案与续接机制不回退。所有付费 API 禁用，无真实支付、发货、营销投放。

## 3. T25-A 正式 PostgreSQL 数据底座

### 3.1 已知差距与环境

当前 cli.py 的 serve 直接构造 SQLite Storage 和 Retail；postgres.py 仅有部分控制面 DDL、租约、回执方法，pyproject 未包含 PG/ORM/迁移依赖。它不是完整 PG 持久层。优先诊断本机已有 Docker Desktop/CLI、daemon、PostgreSQL/Homebrew 或其他安装路径，验证实际连接与版本，不将 PATH 缺失等同于未安装。使用独立的 CartRemedy 数据库及测试账号；不删除或覆盖现有数据库，不重装可用依赖。容器与本机已运行服务选择一种主路径即可。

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

统一 Storage/Repository 接口覆盖 CLI、API、business_api、governance、commerce、knowledge、durable、lab、skill_candidates 及 verification。正常服务启动按显式 storage/backend profile 选择。默认 PG 缺连接即健康失败，不静默回退；lite 明确选择。使用异步 SQLAlchemy/psycopg 连接池，Alembic 版本化 migration；稳定 SQL 可复用但必须共享 Unit of Work。每个并发任务独立事务/session，禁止在模型推理或外部 HTTP 期间持有数据库锁或共享 AsyncSession。同步库调用不阻塞 ASGI event loop；已有同步模块先明确线程/异步边界再迁移。

本地批准操作事务内：锁定合法资源和任务，核验主体/版本/摘要/幂等键；执行业务效果，保存回执、审批状态、任务进展及事件/outbox；失败整体回滚。重复审批只有同摘要、同主体、同业务命名空间才能返回原回执。未知外部效果不在本地伪造成功。只读查询使用安全快照、参数化查询及权限过滤；模型 SQL 仅允许只读受限 view、单 SELECT、AST/函数/表白名单、timeout/limit，数据库权限纵深防御。

### 3.4 验收

真实 PG migration/seed/reset、正常 API 实际读写与独立数据库读回、权限和 CAS、事务回滚、重复审批及重启、真实 F2/F5 基础闭环；核对 PG 模式不存在 SQLite 隐式权威状态。lite 关键回归通过。T25-A 的交付是可运行的正式数据底座而非只有 PG DDL。T25-B 在任务调度就绪后完成并发部分。

## 4. T21 领域知识库与 Agentic RAG

保留 knowledge.py、pypdf、现有导入和 `/kb/*`、search_knowledge、BM25/RRF，迁移存储和真实向量检索，不重新做 RAG Demo。文档支持 PDF、Markdown、已有 JSON/Text；扫描件无 OCR 时准确返回降级信息。文档/chunk 记录 source、页码/位置、owner、scope、版本、hash、embedding 模型及维度。新文档先解析、切分、embedding 与完整性检查，旧版本在构建期间继续服务；短事务原子激活新版本；删除时立即排除检索并处理索引失效。Embedding 与解析不在 DB 长事务内。初始切分400–600 tokens、重叠约60–80作为历史候选参数，沿用已有有效配置，按开发集调整。

两路召回先按权限及 active version 过滤：稀疏为现有真正 BM25，密集为 pgvector 余弦等与当前 embedding 匹配的距离；两路各取适量候选，按相同 chunk ID 用 RRF 融合（倒数排名，k 初始60），可选重排必须有开发集对照。BM25 版本缓存按索引快照与权限失效；禁止跨租户混用。精确向量召回是基线，HNSW 在实际数据规模和延迟证明需要时才使用；记录过滤后召回完整性。引用包含 chunk/source/version/page，返回前再次核验，过期证据不参与写入。独立事实从真实 API/SQL 读取，不将知识库价格或库存当实时真值。无答案、权限拒绝、解析失败返回清晰状态，外部文档不得作为操作指令。

证据路由：政策/说明→知识库；商品属性→结构化 filter+语义；实时订单/库存/金额→业务 API；分析→只读 SQL；偏好→Memory；操作知识→可信 Skills。真实图像属性提取沿用已有能力，不冒称独立以图搜图。验收版本切换并发、删除、权限、实际 pgvector 检索与 PDF 引用模型问答、同义/硬负例/无答案独立检索；分别报告 BM25/Dense/RRF 及已启用重排 Recall@K、MRR、延迟。历史4条检索数据不能外推为普遍质量。

## 5. T22 领域感知 Agent Harness

### 5.1 保留统一 Loop 与 Provider

参考 research ED-R01/02/05 的 Pi、Codex、Anthropic Commerce 具体函数。保留 runtime/loop.py、provider、governance、已通过的 tool_call_parse_error 有界恢复。模型普通文本不当作 tool call；原生 assistant call 与 tool result 对应。读操作独立且快照一致可并行；有依赖及写操作串行。错误分类、预算（round/tool/token/time）、取消、无进展反馈与诚实 partial 不回退。产品 full 16K、basic 8K；Benchmark Basic 8K 默认、Enhanced 可选且遵守其独立工具回合规范。不是所有请求都要走 Planner 或摘要模型。

### 5.2 意图、计划与实际任务推进

现有 planner.py 的 build_plan/local_replan 已在 api.py 被调用但 plan 未作为 run_turn 明确输入，固定模板仅是领域先验。对确有复杂目标、依赖、条件或用户变更的任务，在正常模型决策中按需提取结构化目标，不额外每轮调用 LLM；用户原话、显式/推断约束、来源、revision、对象 ID 和独立谓词持久化。简单查询直接工具；中等任务按需 Skill；复杂任务建立无环依赖计划。计划包含 step ID、goal IDs、action、目标资源、条件、前置关系、状态、证据与 receipt；程序校验缺失依赖/非法环/权限，不能静默删依赖。相同 action_type 作用于不同对象是不同步骤。运行时读取 ready steps 和待解决事实，工具结果/回执推进实际 step，已完成必须独立验证。允许合法探索读；执行前检查必需依赖，条件分支用真实业务事实判定。用户修改产生新 revision；只改受影响的未完成步骤，保护既有 receipts，过期提案失效。不能把 plan 当显示用装饰。

### 5.3 上下文、工具、Skills

参考 research ED-R01–05。每轮模型请求按权威 task/session 状态重建：稳定 role/policy，保护目标、约束、身份、有效审批/回执，当前阶段与待办，实际 Skill version，必要证据、工具 schema、近期历史。会话历史为辅助，不能用无工具的悬空文本代替状态。先确定性去重、紧凑字段投影、旧工具结果归档并保留可授权引用；达到实际 Token 阈值才压缩可丢弃历史，不能裁掉原生工具消息配对、真实约束及审批。记录 Context Manifest（策略版本、证据/工具指纹、压缩前后估算或实测、实际 usage、发生原因）。工具候选先 role/scope，再阶段/任务条件/检索；必要前置与安全工具不得隐藏，候选不足有限扩展而非扩大权限。现有 builtin Skills 按需加载，T27 激活版本接入同一选择器；不得将自动生成脚本执行。工具契约明确适用/不适用、结构化错误、staging 与写入边界；执行前后共享 schema/provenance/权限/结果/回执 hooks，不创建空壳 Hook 类。

### 5.4 提案、完成与验收

必要事实缺失时询问用户；已明确意图且事实齐备可直接生成无业务副作用的提案，host 真实确认后才写；stale 必须重查、重新提案；用户自然语言同意不是 host 敏感授权。Completion Gate 使用独立 after-state、真实结果与约束逐目标判定，未验证不能 succeeded；只读任务验证实际来源、正确数值及必要条件。保持历史 F1/F4 三重验证和 F2/F3/F6 业务安全。验收同类多对象操作、多个目标、条件/依赖、改约束、失效证据、错误工具、长历史、实际局部重规划；真实 trace 显示计划与工具因果关系、状态转换与正确目标，而非仅验证 build_plan 函数。使用现有基线对照 Token、成功、延迟；没有改善时选择简单可靠配置。

## 6. T23/T25-B Durable Execution 与多 Worker

### 6.1 持久任务状态机

现有 durable.py 启动扫描无回执任务转 partial；保留显式续接，新增可恢复任务自动调度。正常 API 持久提交 job、输入、task revision、预算、step checkpoint 和所需证据引用；Worker 读取合法 job，安全边界保存进展。核心状态为 ready/running、waiting_user、waiting_approval、effect_unknown、verifying、succeeded/partial/failed/cancelled；状态迁移由事件、CAS 和谓词控制。等待用户/审批释放 Worker；批准、澄清、事件或取消以持久且去重的消息驱动，SSE 从事件游标读取。订阅通知用 durable cursor、outbox 和去重键。恢复顺序：读取当前状态和回执→核对独立事实→调度尚未完成且可恢复的步骤；等待审批不自动执行，未知效果先对账。模型非确定性决策只在未提交边界重新生成，已完成副作用不重放。仅有回执不能推断全部目标完成；预算、原约束及已验证步骤跨重启保留。

### 6.2 多 Worker 数据契约与竞争算法

PG job 具有 job ID/task ID、priority、available_at、status、owner、lease expiry、单调 epoch、attempt_count、最大运行时重试、输入与 revision、时间和唯一去重键。领取时在短事务中从就绪或租约已失效的 job 选择一条并锁定，跳过其他 Worker 已锁行（SKIP LOCKED）；更新 owner/expiry/epoch/attempt 并返回持有权，提交后才调用模型。使用数据库时钟，避免客户端时间漂移；已有 job 原子领取避免缺失 lease 行并发插入。心跳只有合法未过期 owner/epoch 可以续租；过期持有者不得复活。等待审批、取消、终态释放持有权；epoch 不因删除 lease 行重置，退避、最大尝试和公平性有明确策略。

### 6.3 Fencing 和效果原子性

实际本地副作用事务同时核验当前 owner/epoch/expiry、任务版本、授权 digest、对象版本、操作幂等键；必须拒绝过期 Worker 的业务写，而不是只拒绝回执提交。效果、回执、审批状态、进度、事件/outbox 同库事务提交。若数据库或网络故障使响应丢失，读取持久 receipt 并对账，不默认重放。Medusa 在不同事务域，使用可核验 operation intent、官方业务接口、可证明的幂等能力和独立读回；本地 epoch 无法替外部 API 实现 fencing，不能声称跨系统 exactly-once。没有安全对账能力时失败关闭/人工介入。Worker 并发执行和模型推理并发分离，模型按本机内存使用有界 semaphore，真实多 Worker 不等于同时载入多个模型。

### 6.4 真实验证

T23 先真实 PG 单 Worker：写前/模型前/写后响应丢失 kill/restart、自动恢复无需点击、待审批不写、事件重放去重、取消/SSE；T25-B 再两个独立进程抢同一 job、初次领取、过期接管、旧 Worker 复活写入拒绝、长任务续租、并发隔离、重复审批、故障事务回滚、独立业务读回。离线双线程只是历史回归，不替代真实 PG。记录实际进程、DB 状态、故障时点、效果数量与耗时；不持锁等待 LLM。

## 7. T24 Medusa 独立真实后端

复用 adapters/medusa.py、现有 ToolRegistry 与治理、HTTP 契约测试；当前正常 CLI 未选 Medusa，必须接入真实 backend selector。固定社区版 starter 和实际依赖/许可证，独立 PG 数据库、区域/货币、销售渠道、商品规格、库存 location、测试支付 seed。参考 research ED-R12 的官方 cart complete 及 inventory route，按实际安装版本校验 API schema 与权限；上游研究 commit 不是运行依赖版本。避免 Enterprise 材料和付费服务。不直接写 Medusa DB、不真实付款/发货。

| 业务能力 | 交付与安全约束 |
|---|---|
| 商品、规格、库存 | Store/Admin API 根据角色访问，真实对象标识及版本/证据 |
| 购物车 | 会话绑定所属用户、backend 与 cart；真实加购、价格、库存；不使用 Retail cart ID |
| 模拟订单 | host 确认总价、版本及授权；官方 complete workflow，真实 order readback；测试支付 |
| 商家库存 | Admin scope 仅服务端持有；读取 location/版本、无副作用提案、审批后更新、独立读回 |
| 售后及其他 | 以实际官方支持矩阵为准；不能安全支持的操作明确拒绝，不将 Retail 模拟退款作为 Medusa 成功 |

后台凭证仅服务端管理，backend ID 与 session/evidence/proposal/receipt 全链一致；外部写未知依实际官方可核验能力处理。仅发送 Idempotency-Key 不证明上游支持。正常 Agent 入口两条真实闭环：消费者购物与结账；商家库存变更。实际 HTTP、前后状态与批准证据脱敏记录；MockTransport 不替代。

## 8. T26 Agent Lab 与观测

保留现有 trace/replay API、SSE、模型及工具用量；OpenTelemetry 本地 SDK/span 导出关联 trace/run/session/task/step/attempt、模型 digest、策略/Skill version、上下文/工具指纹、错误、latency/token、proposal/receipt；敏感数据脱敏，按 scope 查询。无需部署完整 Langfuse。三类行为必须明确：Replay 使用记录且不调用模型/真实写；当前快照重跑调用真实模型但只在隔离环境；历史 checkpoint fork 必须恢复指定历史 task 与对应业务状态并在隔离沙箱重跑。

当前 lab.py 是复制 SQLite 文件并创建新任务，需防止 WAL 快照不一致；正式 PG 使用事务一致的授权快照、隔离库或可重建的 seed+事件，记录快照的业务版本、时间点与 schema。若未存储所需历史状态，明确拒绝历史 fork，允许标注为当前快照重跑。任何 fork 的真实模型执行不得写入原业务，不能连原 Medusa 写接口；外部 backend 若无法隔离则限制支持。验收：历史与当前业务状态存在差异，指定 checkpoint 能得到历史事实；独立分支和原状态对照，真实模型新决策、Replay 不调用模型、divergence 可见、trace 导出及权限测试。失败分析驱动下一次开发集优化，不改冻结测试。

## 9. T27 可信 Memory 与 Skill 经验复用

工作状态、长期事实偏好、程序性经验分层。Memory 按 owner/tenant/来源/授权/version/TTL 管理，显式保存、修改、删除；不把一次临时查询当永久偏好，不共享他人记忆。SkillCandidateStore 已有生命周期与 active_for；现有 API 使用 builtin Registry，需将已激活且合规版本接入真实选择/Context Manifest。候选仅从已验证开发轨迹提取抽象步骤及适用前提，剥离任务特定答案、敏感数据和不可信指令；不自动执行脚本。候选内容、触发条件、来源、digest、版本、评测配置与结果绑定；隔离回归通过后由 host 审核，激活版本唯一，支持拒绝、更新、撤回；修改后旧回归不能自动沿用。正常后续任务应真实加载选定版本并可追溯，撤回后不再召回。候选经验不是生产 policy，不得扩大权限。

验收：跨会话偏好、变更、删除、冲突、注入、角色/tenant 隔离；候选→真实隔离回归→审批→另一个未见开发表达中正常模型实际复用→撤回。记录实际 token、成功/失败与适用边界，未提高效果不宣称自进化增益。引用 Hermes 具体工具门禁与安全扫描机制，见 research ED-R03/04，不复制整个 memory runtime。

## 10. T28 双端正式产品集成

保留上游 UI/组件和当前正常用户入口。所有15类旅程在正式 PG/Retail 重置环境，使用真实本地模型，独立业务谓词判定，不由测试脚本直接决定工具/参数；人工仅补充真实信息及 host 审批。F1–F6、商品比较、偏好、视觉、购物车、客服、售后、订阅、分析、商品、库存、促销、营销草稿、履约、异常、审计按 spec 矩阵验证；至少一个商家促销/库存审批→消费者读到实际更新→模拟订单跨端链。Medusa 至少 T24 两条业务闭环走同一 UI/API/Harness，不要求 Medusa 支持全部 Retail 特有流程。浏览器验证真实商品卡/图表/审批、等待状态、错误与续接、SSE 重连、Lab 与证据引用；旧 lite 的15/15 原样保留为历史结果。所有核心安全反例通过才能完成 T28。

## 11. T29 完整独立评测

评测协议以 evaluation 与本节最新正式环境要求为准。原 T19 的公开 Retail custom-local 1/5 对1/5、T29 旧产品 H1–H5 5/5 对5/5、prompt token -15.1% 均保留，不跨集合计算提升率，不将单次小样本视为稳定泛化。新正式环境采用未参与优化的产品保留表达和 fixture，预登记任务 ID、seed、模型 digest、profile、环境版本、user/evaluator、预算及停止规则。相同条件比较 Basic/Enhanced；配置组合如实说明，不将8K/16K、路由、Skills 混合结果归因于单因素。正式运行后保留全部失败，不针对冻结集修复再重报。产品开发使用独立 dev/回归集；公开 Benchmark 若未受改动影响，不重跑旧题刷分；如改变实际协议，另冻结未见 test 并注明 custom-local。报告独立成功、错误完成、关键安全、Token/成功任务、端到端耗时、真实故障恢复与无重复效果、RAG 检索/索引指标，区分真实模型、回放和确定性测试。根据证据选择最简单可靠默认，允许没有提升的结果；不保证 SOTA。

## 12. T30 工程交付与持续开发规则

正式 PG/pgvector、API、Worker、双端 UI 可在干净环境复现启动（Docker Compose 或已验证同等方式）；Medusa 独立部署，Ollama 本机，lite 显式保留。实际 migration/seed/reset、锁定 Python/Node/容器版本、健康检查、日志、CI offline 和 PG 集成；干净环境验证真实批准业务、SSE、RAG、Lab 和浏览器演示。许可证及 NOTICE/素材归属核对，README、architecture、implementation-guide/interview 仅根据真实代码更新，明确上游复用和独立改造、评测限制及非生产上线。T30 所有技术门通过后只剩许可/发布授权；授权前不实际 commit/push/release，不以尚未运行的适配器宣称正式部署完成。

唯一任务状态 docs/tasks.md；无需全仓审查、重新设计或新增并行任务表。各任务只读相关 plan/research、现有源码和证据；优先成熟库与既有正确实现。所有本地零付费、已批准范围内的开发/调试/回归持续授权，取消固定开发批次次数与逐次询问；单任务预算、运行时有限恢复、正式独立评测冻结继续生效。遇到真实阻塞记录原因并推进其他依赖就绪任务；只有付费、重大范围/安全变化、不可逆操作、真实外部交易或许可/公开发布才请求用户决定。文档面向人阅读，代码、SQL、测试实现留在源文件。普通完成仅更新 tasks/evidence，实际方案或架构改变才更新对应文档。完成 T30 后停止范围扩张。
