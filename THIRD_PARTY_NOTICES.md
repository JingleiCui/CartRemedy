# Third-Party Notices & Attribution

CartRemedy's original, author-owned source code is licensed under the **GNU Affero General Public License v3.0 (`AGPL-3.0-only`)** (see [LICENSE](LICENSE)).

Third-party components, upstream repositories, runtime dependencies, and local models referenced or used alongside CartRemedy retain their own original licenses and copyrights and are **not** relicensed as CartRemedy AGPL-3.0 code.

## 1. Upstream Sandbox & Evaluation Repositories (Fetched Locally into `.cache/`, Not Vendored in Git)

- **Anthropic `commerce-agents` (Retail Sandbox & Reference UIs)**
  - Repository: `https://github.com/anthropics/commerce-agents.git`
  - Pinned Commit: `fdb88e34c4e414671fc87a5df2018ebe3bf1e81d` (recorded in `upstream/manifest.toml`)
  - License: **Apache-2.0** (`LICENSE` SHA-256 `cfc7749b96f63bd31c3c42b5c471bf756814053e847c10f3eb003417bc523d30`; no `NOTICE` file tracked at this revision)
  - Product Image Assets: `examples/retail/storefront-web/public/products/IMAGE-CREDITS.md` (CC0 1.0 or public domain per upstream credits; not committed to this repository)
  - Boundary: CartRemedy adapts the pinned Retail catalog, storefront/merchant UI shells, and tests via adapters and `apps/overlay/`; upstream files remain in gitignored `.cache/upstream/commerce`.
- **Medusa v2 Community Starter (`@medusajs/medusa@2.18.0`)**
  - Repository: `https://github.com/medusajs/medusa-starter-default.git`
  - Pinned Commit: `9565d9d5487e470137c63824fe58c59a2098bde8`
  - License: **MIT License** (Community Edition only; no Medusa Enterprise components are used or bundled)
  - Boundary: Runs as an external local service in gitignored `.cache/upstream/medusa-app` against an isolated PostgreSQL database (`cartremedy_medusa`).
- **`tau2-bench` (Public Retail Evaluation Harness)**
  - Repository: `https://github.com/sierra-research/tau2-bench.git`
  - Pinned Commit: `d92229001ad574251e4696545abcae1e74c3edaf` (recorded in `upstream/manifest.toml`)
  - License: **MIT License** (`LICENSE` SHA-256 `e67c5aa0074dfcaefd3c3a1aedb94cb539234aecd15d5a972574e3200e6252fe`)
  - Boundary: Used strictly in isolated benchmark evaluation probes (`probes/tau2_local.sh`); never imported into CartRemedy production runtime.

## 2. Infrastructure & Database Images (Not Vendored)

- **PostgreSQL 17** — PostgreSQL License (via official container image `pgvector/pgvector:pg17`)
- **pgvector 0.8.7** — PostgreSQL License

## 3. Core Python Runtime Dependencies (Pinned in `uv.lock`)

| Package | License |
|---|---|
| `fastapi`, `starlette`, `pydantic`, `pydantic-settings`, `uvicorn`, `mcp`, `jsonschema`, `pyyaml`, `sqlglot`, `sqlalchemy`, `alembic`, `pytest`, `anthropic` | MIT |
| `httpx`, `httpcore`, `pypdf`, `pgvector` | BSD-3-Clause / PostgreSQL |
| `rank-bm25`, `opentelemetry-api`, `opentelemetry-sdk` | Apache-2.0 (retain upstream Apache NOTICE where applicable) |
| `psycopg`, `psycopg-binary` | LGPL-3.0-or-later |

## 4. Local AI Models (Not Bundled in Repository)

- **Ollama** (MIT) running local **Qwen3.5 9B** and **Qwen3-Embedding 0.6B** weights. Model weights are downloaded and managed locally by the user via Ollama and are never committed to or distributed by this repository.
