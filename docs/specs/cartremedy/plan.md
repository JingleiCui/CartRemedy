## Quality Sprint 技术增量（QS-1，2026-12-16）

本节是 T16–T19 的权威目标设计；只在相同职责发生冲突时覆盖旧计划。历史 M0 探针及 T01–T15 实测以 tasks/evidence 为准，实际架构以 architecture.md 为准。以下接口名是语义契约，优先映射已有实现，不强制新建目录/类。不得整体重写。参考入口和采用依据见 research.md 的 QS-1 节。

### 9. 顶层设计：领域感知的单循环 + 受控业务能力

```mermaid
flowchart TD
  U[Shopping / Merchant UI / Event] --> H[Host: principal, session, approval]
  H --> R[Existing Runtime / Task Controller]
  R --> C[Context Compiler]
  C --> D[Domain Profile / Skills / Evidence / Tool Registry]
  C --> P[Ollama Provider]
  P --> R
  R --> G[Governance / Tool Execution]
  G --> E[Retail Adapter / SQLite / MCP]
  E --> V[Receipts / Independent Verification]
  V --> R
  R --> L[Trace / Replay / Eval]
  B[Isolated tau-bench runner] --> BP[Benchmark Profile / Official environment]
  BP --> R
```

图表示逻辑调用和反馈，不代表 benchmark 访问产品数据库或直接调用产品 host；真实 runner 路径须 T16 查实。共享的是协议处理、预算、事件及经过验证的可移植策略。产品与 benchmark 分别注入工具执行器、policy、结束条件和用户交互适配器。若目前 benchmark 仅共享部分策略，记录实际调用链并先完成可比较 Basic 基线；不提前声称共用整个 Loop。保持单进程、SQLite WAL、现有双端 overlay，不迁移旧项目、不部署 Medusa/Redis/ES、不引入第二套 Runtime。原则：LLM 判断非确定性意图与决策；程序计算、校验、事务、状态推进；用户/host 决定授权；独立 evaluator 评估。产品高层工具可以组合低层查询，不能代替 LLM 决定用户真正想做的事。Benchmark 不更换原始工具或语义。

### 10. 运行时：Pi/Codex 参考契约，首先校准而非重写

保留已实现的 runtime/loop.py、Ollama adapter、持久化事件、governance.py；核对实际路径。以 Pi agent-loop/agent types 中上下文转换与调用 hooks、Codex App Server 的 thread/turn/item 与 host 审批为依据，明确四类状态：Session(消息与 principal)、Task(目标/约束/步骤)、Execution(调用/预算/回执)、Business(领域适配器真实状态)。任何模型生成文本不自动变为可信状态。使用既有 Pydantic 类型，字段不满足才增量扩展。新增字段须向后兼容，migration 可回滚。

逻辑接口（按已有代码映射）：
- `prepare_turn(session, task, profile, budget) -> ModelRequest + ContextManifest`：profile 策略、可见工具、实际消息、证据引用、上下文使用量、截断原因。将 internally generated state 与 provider 消息协议分开。
- `provider.complete(request) -> ModelResponse`：保留合法 native tool calls、assistant message、result correlation、done/stop reason、usage、取消与超时。Ollama 按实测模板回传工具结果，不把模型文本解析为写操作；若模板需要 thinking 字段用于续接，仅在模型请求需要的范围保留，不公开私有推理。
- `before_tool(call, execution_context)`：先 schema、再角色/来源/状态/授权/预算；若参数在 hook 被改动必须重新校验并重新绑定授权。`after_tool` 规范化结果、记录证据/回执，不能篡改真实写入结果。
- `advance(task, observed_event)`：根据真实事件确定性更新步骤与 revision；不每轮重新调用意图分类器。`verify(task)` 独立核验已知目标；未知目标不得自动成功。
- 预算按 model invocation / tool invocation / orchestrator step / wall time 分开；benchmark runner 的 24 steps 不是 24 次模型调用。每次实际调用计量；等待用户/审批不在循环内忙等。

```text
load current session/task + profile; reconcile unresolved write receipts
while budget permits:
    compile request from protected state, relevant facts, allowed tools, history
    call provider once; persist response metadata / usage / stop reason
    if protocol invalid: bounded recovery, else fail honestly
    if native tool call:
        apply profile protocol; validate; execute or pause for host
        persist result(s) with proper provider message pairing
        update task/evidence from observed facts; checkpoint
        if repeated same read/no state progress: bounded corrective feedback
        continue
    if user input is required: persist waiting_user; return
    if host approval is required: persist waiting_approval; return
    if all known goal predicates verified: finish; else bounded correction or partial
return budget_exhausted/partial with known receipts
```

该伪代码仅用于约束职责；benchmark 的自然语言回复通常结束当前 Agent turn、交由 simulator，绝不能直接解释为整个任务完成；以锁定 runner 协议和 evaluator 决定结束。读并行仅产品独立只读工具且一致快照；benchmark 按锁定政策限制（若一次一工具，禁止自动并行/文本与工具混合）。用户等待、转人工和 terminal 区别；不能通过禁用合法转人工提高指标。

### 11. Domain Profile 与业务 Skills

| Profile | 内容 | 边界 |
|---|---|---|
| Shopping | 购物、客服、售后、订阅；身份、价格、库存、政策 | 产品 tools/host/GenUI |
| Merchant | SQL、商品、库存、营销、履约；角色与审批 | 产品 tools/host/GenUI |
| Benchmark Retail | 锁定原始 policy、schema、用户确认、原生 evaluator | 无产品审批 UI、无隐藏答案、无自造高层求解工具 |

复用 Anthropic Commerce `commerce-common` 的 grounding / executor / prompt assembly / skills 思想和不依赖 Claude 的兼容代码；优先审查现有已引入文件与许可，不 Fork 新 runtime。Skill 是操作知识，不是权限；描述 when-to-use、required evidence、合法前置、典型参数、输出、失败/澄清条件；不放固定任务答案。规则放置：不可变安全规则→程序，业务流程→Skill，工具参数前置与返回→schema/description，稳定角色与关键政策→system；非关键政策按需 RAG。每个 Profile 稳定角色工具列表优先；只在确实出现候选遗漏或显著上下文开销时启用 progressive discovery。

三种复杂度：直接查询→短 ReAct；常规多步→加载一个 Skill + 同一 Loop；复杂多意图/条件→持久化 Goal/Step 依赖与局部重规划。无独立 Planner 默认调用、无多 Agent、无全局反思循环。产品典型能力工具（提议名，不强制改现有 API）：`inspect_order_for_aftercare`（只读组合订单/状态/适用政策，返回证据引用）、`check_exchange_options`（只读规格及库存）、`prepare_refund_quote`（程序金额，不写入）。先核对已有 tools，能在 description/result 层解决就不新增工具。高层工具不能自动选择未授权处置，也不能带出他人数据。

### 12. Context Compiler / Evidence / Tool Discovery

每轮输入按稳定 policy、结构化目标/约束、当前 Skill、必要证据、工具 schema、最近完整消息组组织；Provider 消息布局遵循其协议而非机械拼接。上下文预算基于实际 num_ctx 和输出预留，记录 estimated input vs actual prompt_eval_count；真实超限须显式处理。关键状态受保护（principal、用户原话引用、预算、商品/订单引用、条件、批准内容、完成回执）；业务版本过期重新读取。不以摘要生成新业务事实。

| 压缩级别 | 行为 | LLM 成本 |
|---|---|---|
| C0 | 去重同一版本证据、去无关字段 | 0 |
| C1 | 结构化结果投影/分页，保留所有决策必要字段 | 0 |
| C2 | 旧结果 offload，引用可重新查询；完整 tool call/result 对保留或按协议成组归档 | 0 |
| C3 | 仅预算确有压力且前三级不足时，历史摘要 | 按需一次，验证关键状态不变 |

压缩记录 trigger、before/after measured/estimated tokens、retained refs、dropped fields、是否触发；没有触发的实验不是有效压缩对照。静态工具作为基线；角色范围是安全边界（独立授权仍必须校验）；动态候选必须覆盖合法前置能力，记录 visible/eligible tool names、筛选原因、扩展事件；一次有限扩大至该 profile 合法全量集合。不得隐藏安全必要工具或因候选失败自动执行写工具。比较实际 schema tokens、缓存使用（若 provider 可观测）、缺失候选、无效调用、成功率。缓存收益不能凭 Claude 的机制外推到 Ollama。

工具结果统一 envelope：status=ok/empty/error/unknown，data 或 evidence_ref，error_code，retryable，next_requirement（来自真实契约，不是答案），receipt_id；不得吞掉错误或把正常空结果当故障。read timeout 有限重试；schema 错误带字段反馈一次；重复相同查询且事实/状态未变时提醒或扩工具；未知写先对账，永不盲目重试。产品 UI 使用已有结构化事件和 enrichment，返回必要字段给模型，完整展示数据由服务端取真实状态。

Evidence Router 沿用本地 BM25/dense/RRF，政策需先 ACL/version 过滤；商品实时状态用 API，经营分析用只读 SQL，偏好用确认记忆，程序性流程用可信 Skill。现有 4 query/11 policy 只做 smoke；扩展以真实业务文档、独立标注相关性及过期/越权反例为主，不部署大型检索平台。只有质量数据证明需要才加 rerank。

### 13. Intent / Planning / Completion / Recovery

结构化 Goal 最小语义：`id, source_message_id, action, target_ref_or_selector, conditions, constraints, status, verification_predicate`；无法唯一定位 target 时保存 unresolved 而不是编造 ID。约束含 scope、value、origin(explicit/inferred)、revision。模型通过当前决策输出/已有可信工具提取目标，必要时一次额外结构化调用；程序负责 schema、版本合并和事实校验。不能为每种自然语言写大量正则；金额解析可作为确定性辅助，但自然语言条件需要实测覆盖。新用户消息只改变明确涉及的目标/约束；保留完成项；改变目标使受影响 proposal 失效，不撤销真实写入。

复杂任务记录 dependency/condition/receipt；计划不是每轮都生成的长文本。条件取实时业务事实，比如替代 SKU 可用性，不由 LLM 猜。变化只重规划受影响的未执行目标；无法无歧义理解则澄清。Completion Gate 独立于最终文本，按用户已确认目标生成业务谓词，通过授权读取检查真实 after-state；验证每个目标及禁止副作用。只读任务验证证据覆盖、数值及来源；主观推荐不声称可以完全确定性判定，按预先 rubric。用户拒绝/合规转人工正确性按场景验收定义；不可行不假成功。Benchmark completion 独立于产品谓词，不读取 evaluator 预期 DB。

保留现有 proposal digest、版本、事务 receipt 与显式续接。服务重启中断模型任务允许 partial，等待审批可恢复；用户显式 continuation 保留完成项。状态、授权和回执来自 host/DB，不允许模型签发。产品真实写入前再次核对 principal/版本/TTL/参数，业务写与 receipt 同一事务；外部系统不声称 exactly-once。不得降低原有治理门槛。验证拒绝、过期、重复批准和用户改意图等反例。

### 14. 实施决策门：先诊断，再选择单个改动

T16 优先检查已有真实 trace 和锁定上游契约、建立 oracle 环境检查、scripted user、上游 native baseline、CartRemedy Basic。评测协议详见 evaluation.md。候选机制不是待实现清单。按诊断结果选择：

| 可观测症状 | 首要证据 | 最小措施 | 禁止 |
|---|---|---|---|
| 工具未执行/结果丢失 | 请求与响应序列、tool pairing、官方 evaluator | 修正 adapter/protocol 并回归 | 重写全部 Runtime |
| 模拟用户提前结束 | 同一 agent 脚本用户 vs 本地用户 | 修复合法用户接口或明确协议差异 | 向 Agent 注入隐藏用户指令 |
| 转人工/不推进 | 合法前置条件、policy 与可见工具 | 改通用 skill/tool guidance、有限扩候选 | 禁止合法转人工/强制写 |
| 步数耗尽 | 编排步/调用次数/实际进展 | 先纠循环，再受控预算对照 | 无限加步数 |
| 约束丢失 | ContextManifest、证据版本 | protected state、C0–C2 | 默认每轮摘要 |
| 模型仍失败 | 上游与 Basic 同模型对照 | 受控 thinking / ctx 或本地27B诊断 | 默认云端 fallback |

每个变更记录 hypothesis、control、唯一变化、trace refs、回归结果、真实模型结果和保留/撤回决定。架构调整先用隔离实验，不强制重命名现有模块；仅对实际变化更新 architecture.md。最多两轮证据驱动策略迭代后进行 stop review；若仍无开发任务成功，优先模型能力/协议诊断并报告 blocker，禁止无限追加模块。六旗舰真实模型 E2E 与最终独立对照是 T18/T19 质量门，T15 最终验收依赖它们。所有评测零付费。详见 tasks/evaluation。

### 15. 增量 Analyze

FR-01–15 原有需求不删减；FR-16(QS) 映射 T18，FR-17(QS) 映射 T16/T17/T19；FR-09/12/13 的安全回归贯穿 T17/T18；FR-15 发布证据由 T19/T15 补齐。依赖 T16→T17→T18/T19→T15（T19 还依赖 T18）无环。旧 T01–T14 完成记录保留，不视作新质量门通过。T16–T19 为待执行设计，未进行源码审查与实测。若当前本地文件与该增量契约冲突，保留最新事实和历史证据；实质契约冲突按 Skill Clarify/Plan/Tasks 同步后实施，不随意重置规格。
