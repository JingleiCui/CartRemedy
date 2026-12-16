## 完整建设技术方案（追加；现有实现优先，覆盖旧暂缓与批次限制）

### 1. 立即收口 T18：统一提案与续接，而非增加三个特例

现状以 architecture 和 T18 实测为准：Provider 已有 `tool_call_parse_error` 与有界恢复，full 16K/basic 8K，F1/F4 `succeeded`，F5 已通过；F2/F3/F6 尚未最终通过。不得重做已验证模块。检查真实 schema 与 handler，确认哪些工具仅 staging，哪些真正写入。采用 Anthropic Commerce 的 staging/grounding 与 Codex 的 turn/approval 边界，统一动作语义：

```text
user/event → resolve visible goals + constraints → gather required facts
  missing facts → waiting_user → resume same task revision
  sufficient facts + requested operation → model proposes via staging tool
  staged → waiting_approval (host action only; digest + versions + scope)
  approved → revalidate → execute with receipt → verify → succeeded/partial
  stale → invalidate proposal → resume with current evidence → new proposal
```

F2 用户明确购买/加购要求且 SKU/数量/预算已知，模型可以生成购物车 proposal；仅推荐不等于购买请求。F3 缺原状/订单信息时先问，缺货分支符合用户原条件才准备退款；金额及资格由程序计算。提案工具返回 `proposal_id`, `status`, `requires_approval`, `before/after`, `expected_versions`, `required_user_action`（候选字段，沿用现有契约）；不执行写入、不把自然语言同意当 host 批准。模型不应把 staging 错认为真实写入。测试 harness 支持真实澄清，不提示工具名/正确参数。F6 续接从当前 TaskState + 审批 + 事件 + 已验证 receipt 编译状态摘要；原始对话仅辅助，不凭文本推断已完成。真实事件 ID 与 scope/version 绑定，失效 proposal 不恢复执行；重新读取并由模型决定新操作。保留合法 tool-call/result 配对，禁止伪造历史消息。只有真实轨迹验证后才认定根因已解决。

### 2. 完整架构：能力复用，不按图新建微服务

Shopping/Merchant → FastAPI/Identity/SSE → Unified Loop + Domain Profile → Context Compiler / Evidence Router / Skill Registry / Task Controller → Governance → Commerce Adapter / Retrieval / SQL / MCP。SQLite 或 PostgreSQL repository、持久任务与调度、Lab 横切。Benchmark 仍为独立 upstream orchestrator 与环境，复用实际已共享的 provider/策略；不能宣称与产品完整共享 Loop，除非代码证据证明。保留已实现的 Anthropic Retail overlay。T20–T30 增量建设，T15 不作为本地后续工作阻塞条件。

### 3. T21 知识库与检索

借鉴 RAGFlow 文档解析/索引思路，成熟本地解析器 + 现有 embedding/BM25/RRF。Document(doc_id, scope, version, source, sha256, status)、Chunk(chunk_id, doc/version, text, metadata, vector_ref)；更新先构建新版本、验证后切换 active，删除同时移出可检索索引；检索前按身份与 active version 过滤，服务端再次核验。用稳定 chunk ID 引用来源和位置；重复证据按 digest 合并。查询分类：政策/商品说明用混合检索，SKU/库存/金额用结构化 API，分析用只读 SQL，偏好用 memory，流程用 trusted skills。topK/切分/重排以开发集选择，不默认每轮调用生成模型。无证据时明确询问/拒绝；文档不可信，不作为授权。

### 4. T22 复杂任务状态与技能

参考 Claude Skills/Just-in-time context、Pi tool hooks。现有 Goal/Constraint/PlanStep 增量补齐 source/revision/status/dependencies/condition；用户变化只覆盖相关字段，保留明确约束与已完成效果。Agent 决定需要的操作与计划；确定性程序处理资格、前置关系、金额、审批和事务。简单查找直接 Loop，中等加载一个 active skill，复杂才显式 DAG（无环，依赖满足才执行）。每轮上下文优先稳定 policy、保护目标、当前技能、必要证据、可用工具、近期历史；先确定性裁剪/offload，再按需摘要。工具描述包含适用/不适用、输入含义、结果/错误、staging 语义；禁止隐藏必要安全工具。候选不足扩范围但不扩权限。失败分类后进行有限恢复，预算耗尽诚实返回 partial。

### 5. T23/T25 持久运行与并发

参考成熟任务状态机/事务与租约机制，先复用 SQLite 的 checkpoint/receipt/event。候选 step 状态：ready, running, waiting_user, waiting_approval, effect_unknown, verifying, succeeded, failed, cancelled；恢复扫描非终态：确认回执→独立读回→重新调度尚未提交的步骤；已完成不重放。事件订阅用 durable cursor/dedup key，审批等待释放 worker。PG 模式使用 repository 契约，迁移可重复；claim 在事务中锁定/比较版本，记录 lease_owner/lease_until/fencing_epoch，heartbeat 与提交检查 epoch，unique idempotency_key/receipt，事务内 outbox/event 与本地业务写入。若远端写在不同事务域，先持久化 intent/operation id，结果未知进入 reconcile，只有可证明安全时重试。Redis/Celery 等不预设必需；实际负载证明需求才引入。SQLite/PG 的业务状态归属需明确，不能跨库假定事务原子性。

### 6. T24 Medusa 适配

官方入口 https://github.com/medusajs/medusa 与 https://docs.medusajs.com/ 。先锁定实际 revision、starter、API、许可证、seed、测试支付方式；使用官方服务/API 而非直改其数据库。核对现有 commerce.py 内部业务能力，定义最小读写契约（catalog/search, variant/inventory, cart, checkout/order, supported aftercare, merchant changes），用同一服务端 ToolDef/Governance 调不同 Adapter。各 backend 有自己的 namespace/credential/版本能力，绑定 session、evidence、proposal；只读与写入权限一致，真实远端返回结构化 receipt。禁止用 Retail 数据伪装 Medusa，禁止将两个库双写成权威状态。若某 API 无可靠版本/幂等条件，使用官方 workflow 的可验证能力或安全拒绝；不声称远端 exactly-once。运行本地沙箱测试，默认轻量启动不强制 Medusa。

### 7. T26/T27 Lab、记忆与技能

参考 Langfuse trace/score、OpenAI improvement loop 与 Hermes memory/skills。事件记录关联 request/trace/task/step/attempt、策略版本、模型 digest、context/tool fingerprint、usage、状态/回执；Replay 只消费记录，不写真实状态。Checkpoint fork 用隔离 seed/snapshot 和新 run ID，不向原环境写；重新调用模型检验策略差异，不能用旧响应证明新 Prompt。候选经验仅来自已验证开发轨迹：提取通用步骤与适用前提→审核→隔离回归→版本化激活或拒绝→撤回；不自动以一次成功修改生产规则。偏好与任务状态、技能知识分别存储，owner/source/version/TTL/删除；隐私/权限测试。

### 8. T28–T30 集成与交付

沿用双端上游 UI/Generative UI/审批和 Lab；模型只选择组件/合法 ID，服务端 enrichment。补齐全部15类正常用户旅程及跨端共享状态，不按场景复制 Core。实际浏览器与本地模型验证；预登记 T29 独立评测，冻结后不能调题。README 以可复现启动、真实结果、设计取舍、许可证与上游贡献为核心；implementation-guide/interview 对照真实源码、失败与实测更新，不写成未实现能力。保留原 MVP 路线与证据，完整阶段结束后停止范围扩张。

### 9. 开发执行规则

新任务按 tasks 依赖持续推进；普通本地开发试验不限固定次数，仍需有新诊断价值。产品 runtime 的单任务时长、round/tool/token 与重试限制不变，正式实验预算固定。复用已有证据，只重测受到改动影响的路径。每个任务优先验证成熟上游接口/许可、最小契约、离线回归、真实集成/模型验收。所有计划接口均为候选内部契约，不冒充上游实际方法。具体上游版本/真实支持能力通过探针锁定，不反复凭空选型。
