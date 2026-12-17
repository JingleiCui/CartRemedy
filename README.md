# CartRemedy

CartRemedy is a local-first, governed dual-end commerce agent system (**Shopping** + **Merchant** + **Agent Lab**). It combines a framework-agnostic Agent Runtime, evidence-aware context compilation, transactional approval governance, hybrid RAG, a **PostgreSQL 17 + pgvector** durable job queue with multi-worker fencing, and an optional independent **Medusa v2** commerce backend.

The project focuses on how an agent turns natural-language intent into verifiable business outcomes: the model proposes actions, the host controls authorization and execution, and independent evidence determines whether the task actually succeeded. All commerce operations use local sandbox data; there are no real payments, shipments, or campaigns.

- **License**: Original CartRemedy code is licensed under **GNU AGPL v3.0 (`AGPL-3.0-only`)** — see [LICENSE](LICENSE) and [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
- **Source**: <https://github.com/JingleiCui/CartRemedy>
- **Authoritative Docs**: [Architecture](docs/architecture.md) · [Product specification](docs/spec.md) · [Technical design](docs/plan.md) · [Tasks & evidence](docs/tasks.md) · [Evaluation](docs/evaluation.md)

## What makes CartRemedy different

| Mechanism | Implemented capabilities and evidence |
|---|---|
| Governed agent decisions | Native model tool calls, typed task state, role-scoped tools, goal contracts and inventory-specific model-generated plans, host approvals and independent verification. The four-domain registry exists; full native decision and verification integration across checkout, aftercare and analytics is under acceptance. |
| Durable execution | PostgreSQL job queue, independent workers, DB-clock leases and fencing, short local effect transactions, idempotent receipts and recovery. Real worker interruption and Medusa reconciliation evidence is preserved. An unknown remote effect stops for manual review rather than being blindly retried. |
| Context engineering | Per-request context projection, protected constraints, archived evidence lookup, usage records and deterministic offline replay. A recorded long-catalog development task completed in four rounds using 8,668 input tokens and three C2 compactions. |
| Retrieval and skills | Versioned, scoped knowledge retrieval using lexical and embedding retrieval with RRF, explicit preferences, and reviewed skill candidates. Live business data remains authoritative. |
| Agent Lab | Real traces, context inspection, task inspection, PostgreSQL-managed datasets and experiments, isolated Retail SQLite samples, review and replay. Typed oracles exist for four domains; end-to-end independent observations for all domains and complete per-case comparison are current acceptance work. |

See [current acceptance and historical evidence](docs/tasks.md) for verified coverage and remaining integration work. A component being registered is not the same as end-to-end coverage.

## Architecture & Component Boundaries

- `docker-compose.yml` provides the **PostgreSQL 17 + pgvector** database service only (it does not containerize Ollama, API, Worker, or Next.js UIs).
- **Formal default mode (`--storage postgres`)**: FastAPI host (`cartremedy serve --external-worker`) enqueues turns and approved write jobs into PostgreSQL `task_jobs`; one or more standalone `cartremedy worker` OS processes claim jobs with `FOR UPDATE SKIP LOCKED`, maintain DB-clock lease heartbeats, and execute local writes inside a single short fenced transaction.
- **Explicit lightweight mode (`--storage lite`)**: Single-process SQLite mode retained for offline CI and quick local checks. Agent Lab additionally uses isolated Retail SQLite sample databases; these are not a substitute for PostgreSQL multi-process reliability tests.
- **Commerce backends**: Default `--backend retail` (pinned local Retail sandbox) or `--backend medusa` (isolated local Medusa v2.18.0 community starter). Backend-specific unsupported operations must be rejected rather than silently executed on another backend.
- **Local models**: Ollama (`qwen3.5:9b` + `qwen3-embedding:0.6b`), 0 paid API cost, no remote model fallback.

## Quick Start (Formal PostgreSQL 17 + Independent Worker)

### 1. Prerequisites
- Python 3.12 + `uv`
- Docker Desktop (for `pgvector/pgvector:pg17`)
- Local [Ollama](https://ollama.com/) with `qwen3.5:9b` and `qwen3-embedding:0.6b` pulled

### 2. Install & Migrate
```bash
uv sync --locked --python 3.12
docker compose up -d
uv run --locked alembic upgrade head
```

### 3. Start API + Independent Worker (or use `scripts/run-local.sh`)
```bash
export CARTREMEDY_DATABASE_URL="postgresql+psycopg://cartremedy:cartremedy_dev_password@127.0.0.1:55432/cartremedy"
export CARTREMEDY_SHOPPER_TOKEN="local-shopper-token"
export CARTREMEDY_MERCHANT_TOKEN="local-merchant-token"

# Terminal 1: API host (enqueues durable jobs to PG)
uv run --locked cartremedy serve --storage postgres --external-worker --port 20830

# Terminal 2: Standalone durable worker (claims jobs with SKIP LOCKED + fencing)
uv run --locked cartremedy worker --worker-id worker-1 --lease-ttl 30
```

Health check:
```bash
curl -fsS http://127.0.0.1:20830/health
```

### 4. Dual-End UI (Shopping :20831, Merchant & Lab :20832)
```bash
bash scripts/run-local.sh start-ui
# Stop all local processes:
bash scripts/run-local.sh stop
```

### 5. Lightweight SQLite Mode & Offline Tests
```bash
uv run --locked pytest -q
uv run --locked cartremedy serve --storage lite --database .cache/cartremedy/state.db --port 20830
```

## Verification & Evidence

The following are historical results recorded under their respective configurations, not a claim of universal current performance.

| Recorded verification | Result / scope |
|---|---|
| [X2 long catalog development case](docs/evidence/T22/x2-long-name.json) | Strict score passed; 4 rounds, 3 tool calls, 8,668 input tokens, 3 C2 compactions, offline replay HTTP 200, no inventory writes. |
| [R5 strict compiler comparison](docs/evidence/T29/r5-strict-compiler-eval.json) | Both strategies passed 2/2 inventory read cases at the same 16K window; legacy 10,912 vs harness 11,980 input tokens. This comparison does not establish a universal efficiency improvement. |
| [R1 Medusa interruption](docs/evidence/T24/r1-medusa-crash.json) | A remote inventory effect was observed before process interruption; recovery issued no second write and reported unknown attribution/manual review. This is a safety result, not a guarantee of distributed exactly-once completion. |
| [Historical task evidence](docs/tasks.md) | Earlier six-flagship and 15-scenario development results, frozen benchmark and product evaluations, PostgreSQL worker fault checks, knowledge and skills tests, and browser evidence remain available. |

- All task statuses and acceptance evidence are indexed in [docs/tasks.md](docs/tasks.md) and stored under `docs/evidence/`.
- Historical benchmark results (`tau2-bench` T19) and product held-out evaluations (T29) are reported separately under their frozen configurations without cross-set claims.
- Read the [evaluation protocol](docs/evaluation.md) for business success, interaction, safety, trajectory, unscored cases, and paired comparison. A successful experiment job or a passed unit test does not alone establish business success.

## Development

Use [AGENTS.md](AGENTS.md) and the current task cards in [docs/tasks.md](docs/tasks.md) to continue from the first ready acceptance condition. Prior tasks and validated results are retained in the current documents; actual changes and evidence are recorded without inventing new completion claims. See [technical implementation guide](docs/implementation-guide.md) for the conceptual walkthrough, and [architecture](docs/architecture.md) for the current code boundaries.
