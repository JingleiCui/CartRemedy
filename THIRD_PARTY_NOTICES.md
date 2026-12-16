# Third-Party Notices & Attribution

CartRemedy's original, author-owned source code is licensed under the **GNU Affero General Public License v3.0 (`AGPL-3.0-only`)** (see [LICENSE](LICENSE)).

Third-party components, upstream repositories, runtime dependencies, and local models referenced or used alongside CartRemedy retain their own original licenses and copyrights and are **not** relicensed as CartRemedy AGPL-3.0 code.

## 1. Upstream Sandbox & Evaluation Repositories (Fetched Locally into `.cache/`, Not Vendored in Git)

- **Anthropic `agentic-commerce-skills` (Retail Sandbox & Reference UIs)**
  - Upstream: `anthropics/agentic-commerce-skills` (pinned commit recorded in `docs/evidence/T01/README.md`)
  - License: MIT License (original copyright and license notices retained in local checkout)
  - Boundary: CartRemedy reuses the pinned Retail catalog, storefront/merchant UI shells, and tests via adapters; CartRemedy does not redistribute upstream assets as original AGPL code.
- **Medusa v2 Community Starter (`@medusajs/medusa@2.18.0`)**
  - Upstream: `medusajs/medusa-starter-default` (pinned commit `9565d9d5487e470137c63824fe58c59a2098bde8`)
  - License: MIT License (Community Edition only; no Medusa Enterprise components are used or bundled)
  - Boundary: Runs as an external local service in `.cache/upstream/medusa-app` against an isolated PostgreSQL database (`cartremedy_medusa`).
- **`tau2-bench` (Public Retail Evaluation Harness)**
  - Upstream: `sierra-research/tau2-bench` (pinned commit recorded in `docs/evidence/T03/README.md`)
  - License: MIT License
  - Boundary: Used strictly in isolated benchmark evaluation probes (`probes/tau2_local.sh`); never imported into CartRemedy production runtime.

## 2. Infrastructure & Database Images (Not Vendored)

- **PostgreSQL 17** — PostgreSQL License (via official container image `pgvector/pgvector:pg17`)
- **pgvector 0.8.7** — PostgreSQL License

## 3. Core Python Runtime Dependencies (Installed via `uv.lock`)

| Package | License |
|---|---|
| `fastapi`, `starlette`, `pydantic`, `pydantic-settings`, `uvicorn`, `mcp`, `jsonschema`, `pyyaml`, `sqlglot`, `sqlalchemy`, `alembic`, `pytest` | MIT |
| `httpx`, `httpcore`, `pypdf`, `pgvector` | BSD-3-Clause / PostgreSQL |
| `rank-bm25`, `opentelemetry-api`, `opentelemetry-sdk` | Apache-2.0 (retain upstream Apache NOTICE where applicable) |
| `psycopg`, `psycopg-binary` | LGPL-3.0-or-later |
| `anthropic` | MIT |

## 4. Local AI Models (Not Bundled in Repository)

- **Ollama** (MIT) running local **Qwen3.5 9B** and **Qwen3-Embedding 0.6B** weights. Model weights are downloaded and managed locally by the user via Ollama and are never committed to or distributed by this repository.

## 5. Pending Legal / Ownership Notes

- Before public release, the repository owner should verify that no third-party product images or fixture data from `.cache/upstream/` are accidentally tracked in Git (`.cache/` is gitignored).
