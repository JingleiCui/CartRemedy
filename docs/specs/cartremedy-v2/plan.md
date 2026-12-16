# CartRemedy v2.0 技术实施计划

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
