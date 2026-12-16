# CartRemedy 技术实施计划

状态：M0 已实测，实施进度见 tasks。FR/NFR 见 spec；每个就绪任务按 tasks 执行。优先最小兼容性实验，再按垂直切片交付。

## 1. 架构与复用

```mermaid
flowchart TD
  S[Shopping UI] --> G[FastAPI / Identity / SSE]
  M[Merchant UI] --> G
  G --> R[Independent Runtime]
  R --> C[Intent / Context / Evidence / Memory]
  R --> T[Tool Registry / Skills / Policy / Verification]
  T --> A[Commerce Adapter]
  T --> B[Tau Benchmark Adapter]
  A --> U[Anthropic Retail shared sandbox]
  B --> E[Official task environment]
  R --> P[SQLite durable state and events]
  R --> O[Ollama localhost]
  P --> L[Lab / Replay / Evaluation]
```

不 Fork 十二个 Agent 工程。Anthropic Retail 以固定 revision 引入（优先依赖/子模块或有清晰来源的 vendored subset；若需改动上游 UI 用可追踪 patch）。先定位 `examples/retail/api/mock_retail.py`、`mock_merchant.py`、`agent_config.py`、`main.py`、双端 web 与 core contracts。复用 catalog、UI、业务 reads、staging/门禁与素材，替换 Claude-only turn loop；保留上游安全校验作为纵深防御。禁止复制完整业务库后同时维护两个权威数据源。Retail mock 为可执行沙箱，不等同 Medusa；Medusa P1 只通过第二 Adapter 接入，若 M0 发现沙箱无法满足售后状态或一致性，提交证据与替代决策，不无界重造商城。

### 初始选型
Python 3.12（兼容性探针若要求其他 minor 则同步记录）、uv、FastAPI、Pydantic、httpx、pytest、SQLite（WAL + transaction；本地单进程单写 worker）、上游 React/Node 锁定依赖、Ollama；MCP Python SDK；本地 sentence-transformers 模型与 BM25（优先轻量 `rank-bm25`/现成库）、RRF 自研；可选本地 cross-encoder；事件 JSONL/SQLite + OTel 轻量 span 导出；无需 Redis、Celery、ES、K8s、外部观测平台。Postgres/多 Worker 是 P1，仅实际需要时迁移。Docker Compose 可封装 app/UI，Ollama 优先 host 原生利用 Apple Silicon；容器访问 host 需明确网络配置，默认无公开监听。

### 目录（目标结构，不是现状）
```
src/cartremedy/
  api/          # sessions, chat, events, approvals, lab
  runtime/      # loop, state, provider, budgets, checkpoint
  context/      # intent, assembler, evidence, memory, retrieval
  tools/        # registry, routing, execution, mcp, skills
  governance/   # policy, approval, receipts, verifier
  adapters/     # commerce, tau, ollama
  storage/      # sqlite migrations and repositories
  lab/          # trace, replay, runner
apps/           # reuse/pin shopping and merchant UI
skills/         # trusted local domain skill files
evals/          # manifests, fixtures, evaluator entrypoints
upstream/       # pinned upstream or reproducible checkout manifest (not both)
tests/          # unit, integration, e2e, model; marker separation
```

## 2. M0 必做探针与版本锁
- 检出 Anthropic repo；保存 commit SHA、license/NOTICE、UI assets attribution；读取 core/retail README、pyproject、package locks，运行不需要 Claude 的业务读取和 staging 测试，验证共享状态和所需 UI event schema；若 Claude 是强耦合则用 Python Adapter 调其 backend 而不运行 paid loop。写明缺失能力及增量扩展边界。
- Ollama `ollama --version`, `ollama list`, `ollama show qwen3.5:9b`，记录 digest/量化。通过 `POST /api/chat`（tools、messages、options num_ctx、think）探针：单工具、返回工具结果后第二次请求、多工具、未知工具、空结果、图片、取消、统计；不要求模型输出私有推理。验证 native tool_calls 结构与 model template；不从普通文本中正则解析并执行。记录 thinking on/off、内存、实际吞吐。若不可用阻塞模型依赖任务，不自动切付费。
- τ-bench 选择固定公开 revision，读取 `examples/agents/README.md`、runner docs、license，验证 custom agent 和本地 user simulator / judge 能否离线接入，读取实际 task split；官方 released protocol 不替换而声称标准成绩。先跑一个非测试集任务；将预期状态仅暴露给 evaluator。依赖冲突时独立 uv env/process，不为适配改动官方任务语义。
- 产出 `upstream/manifest`（路径/commit/许可证/用途/改动）、锁文件、doctor 输出与探针证据；tasks T01/T02/T03 记录真实结果。无凭空 SHA、API、性能数据。

## 3. 运行时契约
以下是本项目的内部接口提案，不冒充上游方法名。

| 类型 | 最小字段/职责 |
|---|---|
| Principal | actor_id, role, tenant_id（服务端生成） |
| Session | id, principal, profile, state_version, created_at |
| TaskState | id, session_id, revision, status, goals, constraints, plan, completed_steps, pending_approval, budget |
| Goal/Constraint | id, source_message_id, text, typed predicate/condition, status, revision；明确/推断分开 |
| PlanStep | id, goal_ids, dependency_ids, action_type, condition, status, receipt_id |
| Message | role, content blocks, tool_calls, correlation id；不保留隐藏推理作为事实 |
| ModelRequest | model, messages, tools, options, max_output, request_id |
| ModelResponse | content, tool_calls, stop_reason, usage, provider_status |
| ToolDef | name, JSON schema, roles, read/write, side_effect, handler, timeout, tags |
| ToolCall | call_id, name, arguments, task_id, revision |
| ToolResult | call_id, status, data/ref, error_code, retryable, provenance, receipt_id |
| Evidence | id, source_type, ref, actor scope, observed_at, object_version, ttl, digest |
| MemoryRecord | id, owner, kind, value, source, verified, expires_at, revision |
| Approval | id, principal, task_id, proposal_digest, expected_versions, expires_at, status |
| Receipt | operation_id, idempotency_key, args_digest, status, backend_ref, observed_version |
| Event | id, session/task/turn, monotonic seq, type, timestamp, payload_ref, trace_id |
| VerificationResult | goal_id, predicate, evidence_refs, status, reason |

模型 Provider：`async complete(request) -> ModelResponse`（可选流式 delta 后聚合），Tool handler：`async invoke(call, execution_context) -> ToolResult`，Repository：事务内 append event / compare-and-set task revision，Commerce Adapter 提供业务用例方法（不是任意 SQL）。Benchmark Adapter 使用官方 environment 接口，其 tool schema、policy、identity workflow 保持协议一致。

### Loop 伪代码
```
while budget.allows_next_call():
    checkpoint_and_load_current_state()
    bundle = assemble_context(state, permitted_evidence, selected_tools)
    response = provider.complete(bundle)
    record_usage_and_event(response)
    if invalid_or_empty(response): bounded_recover_or_fail(); continue
    if response.tool_calls:
        for call in validated_dependency_order(response.tool_calls):
            if approval_required(call): persist_and_pause(); return
            result = tool_controller.invoke(call, principal, state_revision)
            append_tool_result(result)
            reconcile_and_checkpoint()
        detect_stagnation_or_replan(); continue
    verdict = verify_visible_goals(state)
    if verdict.terminal: return honest_status(verdict)
    if waiting_for_user: persist_and_pause(); return
    append_missing_evidence_feedback(verdict)
return budget_exhausted_with_partial_state()
```

Task 状态：created/running/waiting_user/waiting_approval/verifying/succeeded/partial/failed/cancelled/budget_exhausted。终止状态须与真实结果匹配；用户追加指令产生 revision，取消不撤销已完成业务操作；等待审批的 worker 释放占用。多工具调用结果必须匹配原始 call ID/顺序，Ollama 若协议无 ID 则内部生成稳定 correlation 并按 provider 格式回传；不丢 assistant tool_calls。只读查询在无依赖且快照一致时并行；写默认串行且逐项重新校验。错误码区分 invalid_schema、unknown_tool、denied、stale_state、not_found、empty_ok、timeout_read、write_unknown、provider_empty、budget_exhausted。参数纠错最多一次，读超时最多一次，写未知不自动重放，停滞连续两次同指纹且无状态进展触发扩候选/澄清，最终停止。

## 4. Intent / Context / Retrieval / Memory
- Intent：在需要时由模型提取 typed goal/constraint，schema 校验；服务端保留原话和来源，确定性合并版本，只覆盖用户明确变更字段，冲突追问；不把每条聊天都额外调用模型。条件分支以查询事实判定，不能靠 LLM 猜库存。计划允许简单 ReAct，复杂多目标才存 DAG（检测环、依赖未满足不执行）。
- Context：固定系统规则、role、已验证任务状态/约束（受保护）、可见工具 schema、必要证据、最近对话与压缩摘要。初始 num_ctx=8192；预留 1024 输出与协议余量，以实际 tokenizer 或保守估算（记录估算方法）控制输入；超出先裁冗余证据/历史，不裁强制规则/完整工具调用配对。工具大结果 offload 引用、支持分页；摘要只压缩可丢弃历史，不重写约束。无法容纳时询问/停止。静态 vs 动态 tools 可切换，工具候选先角色过滤→规则/tag 匹配→少量相似搜索→不足时扩候选；必需安全工具不可隐藏，候选不是权限系统。
- Evidence router：政策/文档→混合 RAG；商品条件→结构化 catalog filter + 本地语义检索；实时库存/金额→ API；经营分析→只读 SQL；显式偏好→Memory；操作指南→Skills。文本以 stable chunk_id、doc_id、version、source URI、权限标记索引；段落切分初始 400–600 tokens，重叠约 60–80，实测后调。BM25/dense top20，RRF `score=sum(1/(60+rank))`，过滤后 top5；可选 cross-encoder 重排 top10，不强制额外模型。金额用整数分/Decimal；最终事实从业务 API enrichment。图像通过本地模型提取属性，不把模型猜测当作真实商品属性；图文检索不是同一能力。
- Memory：working/task state 独立持久化；长期偏好由用户显式保存，按 owner/key/version 更新，冲突确认、TTL/删除、召回过滤；经验只存成功后已验证的简短过程与适用条件，MVP 手动审核，不自动改生产 prompt。Skills 为可信本地版本化文档与工具元数据，按需加载；MCP SDK 先本地只读示例，远端连接及高风险 MCP P1。
- Prompt injection：RAG/工具输出作为不可信数据块，限制 tool args、身份与权限在代码检查；隔离标记不是安全边界。不要将网页/文档中的指令视为用户授权。

## 5. 执行治理与存储
- SQLite tables：sessions, tasks(revision/status), events(unique session_id,seq), checkpoints, proposals, approvals, receipts(unique idempotency_key), memories(owner+key), subscriptions, notifications(unique subscription_id,event_id), evidence_refs。业务实体在 Retail Adapter 权威状态，若上游内存对象需持久化，新增最小事务型 store 或上游支持的持久化机制；不维持第二套可写镜像。SQL analytics 使用只读 snapshot/view，记录 snapshot_version。
- Proposal 规范化 JSON canonical serialization + hash；身份、资源归属、证据 ref、业务版本、金额、TTL、授权范围纳入。Approval 只由 host endpoint 产生。执行时事务内检查版本/状态/批准摘要，写 receipt；并发用 SQLite 事务/CAS 防止重复应用。外部 API 与本地 DB 不同事务域时 pending→unknown→reconcile→applied/failed；无可靠幂等键或查询能力时转人工，不假定 exactly-once。
- 幂等键 `task_id:step_id:operation_revision`，参数变化须新 proposal，不复用相同 key 做新操作。若变更产生多个写项，逐项记录，不假定整批原子；可逆补偿仅使用真实支持的业务 API 且需适当审批。服务重启先扫描非终态、核对 receipts，再恢复下一步；不自动执行等待用户审批的任务。
- Completion Gate：基于结构化 goal 从业务 API 读取 after-state，与目标谓词及约束/回执比对；不能访问官方答案、完整 benchmark DB 隐藏字段。只读任务验证证据来源和必要信息是否覆盖，无法自动判定自然语言正确性时标记人工/评测检查。
- SQL：只读连接 + 白名单 view、AST 解析（如 sqlglot）、单 SELECT、列/函数/范围限制、LIMIT、超时；防止写入、ATTACH、PRAGMA、子查询访问未授权表和高成本查询。数据库权限比字符串检查更重要。

## 6. Web / API / SSE / Generative UI
候选 REST：`POST /sessions`、`POST /sessions/{id}/turns`、`GET /sessions/{id}/events?after=`、`POST /proposals/{id}/approve|reject`（实际两个路由）、`GET /tasks/{id}`、`POST /tasks/{id}/cancel`、`GET /lab/traces/{id}`。主体由 host 绑定；审批 UI 发送 proposal id/digest，服务端重新核实；不能让模型调用 approve endpoint。沿用上游 UI 组件协议，Adapter 将内部事件映射为组件消息（实际 schema 在 T01 锁定）。事件单调 seq，SSE id + after 重连补发，客户端按 seq 去重；持久化后发送，状态以 API 为准；取消与刷新不重复执行。
Generative UI：模型选已获证据的商品 ID、字段、卡片类型→服务端校验与 enrichment→结构化 event→前端 allowlisted renderer，非执行模型 HTML/JS。图表取 SQL 结果；审批卡用服务端提案对象。缺失 ID、错误 schema 返回结构化错误，不让模型编造价格。

## 7. Lab / Evals / 交付
Trace 捕获 model request/response（脱敏）、tool calls、error type、usage、版本和状态引用；默认本地，敏感数据不提交。Replay provider 和 tool 双替换、匹配 call sequence + schema digest，不写真实沙箱；差异标记，不声称优化后的模型决策被证明。Full rerun 重置 fixture；P1 checkpoint fork 重新调用模型。Evaluation 见 docs/evaluation.md；所有基线使用同一 provider、数据、预算、裁判，报告失败/波动。README 明确本地沙箱和未实测平台，真实运行截图才发布。

## 8. Analyze（设计级核对）
- FR-01/09 对应身份/审批与 T01,T06,T09,T11；FR-02/03/04/05→T07,T08,T10；FR-06/07/08→T09,T10,T11；FR-10/11/12/13/14/15→T04–T06,T11–T15。tasks 进一步细化。15 场景均映射 FR 和验收，P1 不替换 P0。
- constitution 零费用、无生产写入、来源披露与 spec/evaluation/tasks 一致；τ-bench 隔离；未声明已经完成。D03 的 Retail sandbox 与完整电商系统差异已显式说明；SQLite 是可逆设计选择，非分布式生产声明。
- M0 实测：固定上游见 [manifest](../../../upstream/manifest.toml)。Retail 业务层与原 UI 组件契约可复用，Messages API 包是 import 依赖，CartRemedy 仅启动本地 host。共享 SQLite 需持久化上游可变状态，订单提交与售后处理为计划内增量。Qwen3.5 9B 原生工具和视觉已实测。τ-bench 使用独立 custom-local，开发样例达到步数上限，裁判配置接线经合成测试，未产生官方成绩。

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
