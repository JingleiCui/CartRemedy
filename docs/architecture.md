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
