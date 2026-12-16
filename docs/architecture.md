# CartRemedy implementation

The API runs in one local FastAPI process. The storefront and merchant portal connect to the same API. Both web apps retain the upstream Retail design tokens and shared widgets, with CartRemedy pages, approval forms, and Lab wired through a tracked overlay. `apps/web.sh` applies the overlay to a reproducible copy. The pinned checkout stays unmodified.

| Component | Implementation |
|---|---|
| API and identity | `api.py` binds local bearer credentials to server-side principals. `business_api.py` serves cart, order, listings, preferences, notifications, proposals and fulfillment fixtures. Lab and SSE apply the same scope. |
| Agent Core | `runtime/loop.py` calls the native Ollama adapter, preserves tool-call pairing, applies round/tool/output/time limits, and records task events. The Full profile selects tools from role-filtered metadata and loads confirmed preferences and recent context. |
| Retail | `adapters/commerce.py` hydrates the pinned Retail backends from immutable fixtures and SQLite overlays. Both roles see the same catalog and inventory. Checkout, aftercare and notifications are local extensions. |
| Governance | `governance.py` validates tool schemas and role scope, binds confirmed writes to an operation digest and expected state versions, and persists receipts and audit events in the effect transaction. An identical approval retry returns the persisted receipt. |
| Storage | SQLite WAL holds actor-scoped sessions, task checkpoints, business overlays, carts, approvals, receipts, preferences, subscribed conditions and events. The fixtures can seed a fresh database by starting the app with a fresh path. |
| Retrieval and Lab | Versioned public policy text is retrieved by local embeddings and BM25 with reciprocal rank fusion. Lab reads owner-scoped traces and has deterministic replay for supported traces. The benchmark process loads a separate upstream dataset and evaluator. |

A structured checkout reads stock and price from the shared backend, stages an amount with a cart revision, waits for the corresponding host action, then verifies the resulting order from SQLite. A confirmed write and its receipt commit together. Recovery reads the existing receipt first. Unsupplied evidence or incomplete goals produce partial task status.

A benchmark run uses its own virtual environment, disables dotenv and telemetry, and restricts network access to numeric loopback on the Ollama port. Benchmark answers and raw result files stay under the benchmark checkout/cache. The CartRemedy service has no loader for those files.

See [task evidence](tasks.md) for acceptance gaps. The current recovery path returns interrupted model tasks as partial and preserves waiting approvals. An explicit continuation carries the earlier task's verified receipts. The host verifies structured catalog and inventory-total goals by independently reading current business data. It records pending goals as partial.

## Planned quality work (not implementation status)
The current implementation above remains the factual architecture. Quality tasks T16–T19 first audit the pinned benchmark protocol and the existing runtime. Proposed domain profiles, context compilation, tool discovery and goal-state enhancements are specified in `docs/plan.md`; they are not assumed to exist. Update this document only when code and verification establish an actual component or call-chain change. The product and benchmark adapters remain isolated; record the actual shared implementation rather than asserting full runtime sharing without evidence.

## Verified benchmark call chain

T16 Basic runs the upstream τ-bench half-duplex orchestrator, Retail policy and tools, local simulator and evaluator. The benchmark Agent shares CartRemedy's ModelRequest and OllamaProvider. Product sessions, SQLite, approvals, business tools and RunLoop stay in the product API process. Oracle diagnostics use a separate evaluator-side entrypoint. [T16 evidence](evidence/T16/README.md)

T18 复用购物车事务和审批执行器，为 Agent 增加版本绑定的购物车提案。商家调查工具复用事件 API 的只读查询和商家主体约束，消费者商品工具返回紧凑的变体信息。中文等无词法命中的请求回退至主体已有的完整工具集。Provider 边界将 Ollama 500 原生工具解析失败归类为 `tool_call_parse_error`，在零工具执行前提下允许最多 2 次有界重试（重试时启用原生 `think=True` 与受限采样，Replay 兼容，不解析纯文本伪工具调用）。产品 `full`（Enhanced）会话使用 16K 上下文窗口，`basic` 保持 8K；`_recent_conversation` 不将 `waiting_approval` 轮次作为无工具纯文本回放；`full` 档位仅在存在写意图且无只读校验器时允许至多 1 次通用提案自检（Replay 兼容）。只读结构化 Completion Gate 对可独立核验的商品目录（含中文美元预算解析）和按类目库存查询执行数据库+工具+回答三重验证，写意图或证据不足仍返回 `partial/unverified`。六旗舰 6/6 已通过，验证状态见 [T18 证据](evidence/T18/README.md)。

## Full Build verified components (T20–T30)

- **Knowledge Base & Agentic RAG (`src/cartremedy/knowledge.py`, migration #7)**: SQLite `kb_documents`/`kb_chunks` supporting Markdown, JSON, plain text, and `pypdf` PDF parsing (explicit `ocr_unavailable` degradation for empty/scanned pages), atomic version switch, immediate delete, role/owner/active-version dual filtering, digest deduplication, `no_evidence` threshold, `search_knowledge` tool, and `/kb/*` API.
- **Trusted Domain Skills & DAG Planner (`skills/domain/*.md`, `src/cartremedy/skills.py`, `src/cartremedy/planner.py`)**: Role-scoped allowlisted skills (at most one active skill per `full` turn), acyclic `PlanStep` DAG validation, and `local_replan` preserving completed steps and receipts.
- **Durable Leases & Recovery (`src/cartremedy/durable.py`, migration #8)**: `task_leases` with `LeaseManager` (`claim`/`heartbeat`/`verify_fence`/`release`, monotonic `fencing_epoch`), startup `reconcile_and_recover`, and S7 shopping alert tools (`subscribe_alert`, `list_notifications`, `cancel_subscription`).
- **Agent Lab Checkpoint Fork (`src/cartremedy/lab.py`)**: `fork_task` + `POST /lab/traces/{id}/fork` + `GET /lab/traces/{id}/summary` re-executing tasks on isolated SQLite copies without touching the original DB.
- **Verified Candidate Skills (`src/cartremedy/skill_candidates.py`, migration #9)**: `extract_from_verified_trace → run_regression → decide(approve/reject) → revoke` lifecycle strictly separated from factual `Memory`.
- **Optional External Adapters (`src/cartremedy/adapters/medusa.py`, `src/cartremedy/storage/postgres.py`)**: Isolated Medusa v2 Store/Admin REST adapter (`medusa` namespace, no Retail dual-write) and PostgreSQL DDL/`SELECT ... FOR UPDATE` lease repository implemented and contract-tested; live PG/Medusa daemon integration remains environment-blocked where local PostgreSQL/Docker is unavailable.
