# CartRemedy

CartRemedy is a local-first, governed dual-end commerce agent system (**Shopping** + **Merchant** + **Agent Lab**) built on a framework-agnostic runtime, **PostgreSQL 17 + pgvector** durable job queue and multi-worker fencing, hybrid RAG, transactional approval governance, and optional **Medusa v2** independent commerce backend.

- **License**: Original CartRemedy code is licensed under **GNU AGPL v3.0 (`AGPL-3.0-only`)** — see [LICENSE](LICENSE) and [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
- **Source**: <https://github.com/JingleiCui/CartRemedy>
- **Authoritative Docs**: [docs/tasks.md](docs/tasks.md) · [docs/architecture.md](docs/architecture.md) · [docs/evaluation.md](docs/evaluation.md)

## Architecture & Component Boundaries

- `docker-compose.yml` provides the **PostgreSQL 17 + pgvector** database service only (it does not containerize Ollama, API, Worker, or Next.js UIs).
- **Formal default mode (`--storage postgres`)**: FastAPI host (`cartremedy serve --external-worker`) enqueues turns and approved write jobs into PostgreSQL `task_jobs`; one or more standalone `cartremedy worker` OS processes claim jobs with `FOR UPDATE SKIP LOCKED`, maintain DB-clock lease heartbeats, and execute local writes inside a single short fenced transaction.
- **Explicit lightweight mode (`--storage lite`)**: Single-process SQLite mode retained for offline CI and quick local checks.
- **Commerce backends**: Default `--backend retail` (pinned local Retail sandbox) or `--backend medusa` (isolated local Medusa v2.18.0 community starter).
- **Local models**: Ollama (`qwen3.5:9b` + `qwen3-embedding:0.6b`), 0 API cost, no remote model fallback.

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
- All task statuses and acceptance evidence are indexed in [docs/tasks.md](docs/tasks.md) and stored under `docs/evidence/`.
- Historical benchmark results (`tau2-bench` T19) and product held-out evaluations (T29) are reported separately under their frozen configurations without cross-set claims.
