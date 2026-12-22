# CartRemedy

**A production-oriented agent engineering platform for commerce.**  
Governed decisions · Durable execution · Evidence-driven evaluation

CartRemedy explores how an LLM-powered agent can execute complex, stateful business tasks without treating a model response as a business outcome. Its Shopping and Merchant applications share a governed runtime and a mutable commerce sandbox; Agent Lab makes each execution inspectable, replayable, and independently evaluable.

[Architecture](docs/architecture.md) · [Technical design](docs/plan.md) · [Evaluation protocol](docs/evaluation.md) · [Engineering research](docs/research.md) · [Tasks & evidence](docs/tasks.md)

## Why CartRemedy?

Commerce agents must handle changing user constraints, stale inventory, delayed approvals, duplicate requests, uncertain external effects, long tool responses, and false claims of task completion. A larger model or a prompt alone cannot establish transaction integrity. CartRemedy separates semantic decisions from authority: **the model proposes, the host validates and executes, independent evidence determines completion.**

| Mechanism | Implemented at baseline `e558d0e` |
|---|---|
| **Governed Agent Harness** | Native tool calling and typed goal/constraint contracts across inventory, checkout, aftercare and analytics; resource-bound DAGs, actual approval gates, goal/progress tracking and intent revision. |
| **Evidence-aware Context Compiler** | Protected constraints, request-specific context projection, C1–C3 compaction, scoped archive lookup, actual token usage, independent verification of requested targets, deterministic offline replay. |
| **Durable execution** | PostgreSQL 17 durable job queue, separate Worker processes, `FOR UPDATE SKIP LOCKED`, database-clock leases and fencing, versioned approvals, idempotent receipts and reconciliation for uncertain external effects. |
| **Agent Lab** | Scoped traces, Context Inspector, SVG task DAG, frozen datasets, four-domain independent scorers, isolated sandbox execution, per-case strategy comparison, Trace Diff and persistent review. |
| **Domain knowledge & skills** | Scoped versioned RAG (lexical + embedding retrieval, RRF), explicit preferences and reviewed skill candidates; real business facts remain authoritative. |

This is a runnable local engineering system, not a commercial deployment. All payment, shipment and marketing effects are simulated. The upstream Retail sandbox and UI are reused; the project-specific runtime, governance, evaluation and extensions are separately identifiable. See [Third-party notices](THIRD_PARTY_NOTICES.md).

## Agent Lab in action

The following are recorded browser captures from the actual local stack, not mockups.

![Context Inspector: real compaction manifest and evidence](docs/evidence/T26/refined/workbench/context-populated.png)

![Task DAG and its verified dependencies](docs/evidence/T26/refined/workbench/task-dag.png)

![Frozen four-domain paired experiment](docs/evidence/T26/refined/workbench/experiment-compare.png)

![Agent Lab Review: Deterministic Diagnostics and Governed 9B Skill Candidates](docs/evidence/T26/production/t26-10-lab-governance-1440x900.png)

## Architecture

```mermaid
flowchart LR
  UI[Shopping / Merchant / Agent Lab] --> API[FastAPI and scoped principals]
  API --> PG[(PostgreSQL task state and queue)]
  PG --> W[Independent workers / lease and fence]
  W --> H[Goal contract / plan / context compiler]
  H --> L[Agent loop / Ollama]
  L --> G[Controller / scoped tools / approvals]
  G --> B[Retail or independent Medusa]
  B --> V[Receipts / independent verification]
  V --> PG
  PG --> UI
  API --> E[Lab datasets / experiments]
  E --> PG
  W --> S[Isolated Retail SQLite samples]
  S --> O[Independent observation / scoring]
  O --> E
```

- Formal mode: PostgreSQL 17 + pgvector, independent Worker processes. The Docker Compose service is the database, not the whole application.
- Explicit lite mode: SQLite for quick local checks and offline CI; isolated Lab sample databases are also SQLite, distinct from the PG experiment control plane.
- Local model baseline: Ollama `qwen3.5:9b` + `qwen3-embedding:0.6b`; no paid model API or remote fallback. Optional Medusa v2.18.0 backend is independent, with explicit unsupported-operation boundaries (including unsupported Medusa aftercare).
- Implementation and evidence: [Architecture](docs/architecture.md). Design influences and engineering trade-offs: [Research](docs/research.md).

## Engineering evidence

| Recorded experiment | Observed result |
|---|---|
| [Multi-step checkout](docs/evidence/T22/refined/t22-4-xdev-cart-live.json) | Three real approval hops, one order, exact two lines, $71 including shipping within a $100 cap, correct stock decrement and cleared cart. |
| [Intent change during checkout](docs/evidence/T22/refined/t22-78-live-revision-and-longname.json) | Budget $100→$50; prior approval HTTP 409, zero new orders, two previously committed cart receipts preserved. |
| [Long-context lookup v2](docs/evidence/T22/refined/t22-8-xdev-long-name-v2.json) | Verified all requested targets, 10,971 input tokens, four C2 compactions, three archive lookups, no write and offline replay HTTP 200. |
| [Remote effect interruption](docs/evidence/T24/r1-medusa-crash.json) | One observed remote stock change, zero recovery writes; unknown attribution stops for manual review. Not distributed exactly-once. |
| [Four-domain compiler-only experiment](docs/evidence/T29/refined/t29-1-paired-4domain-results.json) | Original strict scores: legacy 1/4, harness 3/4; both 4/4 safety, 0 unscored, 8/8 source unchanged. Same 9B, 16K, one trial per cell, isolated Retail sandboxes. Both analytics samples failed original scoring; a tie-order discrepancy is under evaluator correction. |
| [Automated regression (e558d0e)](docs/evidence/T30/refined/t30-1-full-pytest.log) | 130 passed, 0 skipped, 1 deselected (`local_model`), 1 warning. Real model and browser acceptance are recorded separately. |
| [Production readiness & governed evolution](docs/evidence/T30/production/t30-2-full-pytest.log) | Historical clean PG 17 (`0003_runtime_control`) full suite: **141 passed, 1 skipped, 1 deselected** (`local_model`). Plus real 9B+PG E9-05 security matrix [S-01..S-08](docs/evidence/T28/production/t28-2-security-matrix.json) (0 unauthorized receipts), synthetic 10/30/50 load + 2-worker/3-req real 9B single-slot & F-01..F-08 fault drills [T28.3](docs/evidence/T28/production/t28-3-load-and-faults.json), isolated PG dump/restore [T25-B.2](docs/evidence/T25/production/t25b-2-backup-restore.json), and 9B+MLX 27B 8K/16K native tool probes ([9B](docs/evidence/T05/production/t05-2-model-probes.json), [27B MLX](docs/evidence/T05/production/t05-2-27b-mlx-probes.json)). |
| [20-case 4-domain frozen eval + pass^3 (9B 16K)](docs/evidence/T29/production/t29-3-eval-results.json) | Historical `domain-strict-v3` report (56 isolated 9B runs, not 56 successes): legacy **4/16** verified business, harness **5/16**; original interaction 2/4 vs 3/4, safety 20/20 both, reported false completions 0/0, pass^3 2/4 vs 3/4 and 41,692 vs 36,345 tok/verified success. Static audit found interaction aggregation too permissive and one harness sample (A1) explicitly marked false completion in the individual scorer; 7 main cells had slot_quarantined. Retain original report; independent audit and scorer truth tables are recorded; full newly frozen evaluator integration remains open ([evaluation §10.1](docs/evaluation.md)). 27B MLX downloaded and short probes successful; full matrix unrun. |

The paired experiment changes only the compiler, not the whole harness. The stronger strategy used more total input tokens (56,756 vs 39,895), partly because it completed more tasks. This small preregistered development set is not a generalization claim. See the full manifest, scores, and unsuccessful cases in [evaluation evidence](docs/evidence/T29/refined/t29-1-paired-4domain-results.json). No revised analytics score is claimed before independent offline review.

## Production readiness & governed evolution (local implementation and historical validation)

The previous Production Readiness & Governed Evolution gate ([plan §15](docs/plan.md), [evaluation §9](docs/evaluation.md), [tasks](docs/tasks.md)) implemented ModelProfile and a local MLX provider adapter, PG admission/slot/breaker control primitives, health/worker heartbeats, bounded repair, diagnostic reports and operator-governed SkillRecipe workflows. Independent review at commit 690e224 found remaining atomic-admission, cross-provider slot/lease/reset, model binding, async product journey, and evaluation-runner gaps ([architecture §5](docs/architecture.md)). Subsequent local implementation and historical checks are recorded in [tasks](docs/tasks.md); the current combined product, runtime and independent quality gates are still open. The existing local sandbox is not a commercial multi-tenant deployment or external SLA.

## Quick start — local PostgreSQL + independent worker

### 1. Prerequisites
- Python 3.12 + `uv`
- Docker Desktop (for `pgvector/pgvector:pg17`)
- Local [Ollama](https://ollama.com/) with `qwen3.5:9b` and `qwen3-embedding:0.6b` pulled

### 2. Install & Migrate
```bash
uv sync --locked --python 3.12
bash probes/retail.sh  # prepare pinned upstream Retail sandbox
docker compose up -d
uv run --locked alembic upgrade head
```

### 3. Start API + Independent Worker (or use `scripts/run-local.sh`)

For the current Mac and installed model, the tested lower-memory runtime is Ollama 0.40.4, Qwen3.5:9b digest `5852b52876b93f88a1d3b8f6a9888e3f6f904a38dff024a18f28831f6cbc1048`, 8192 context, effective K/V `q8_0` and Flash Attention enabled; embedding `qwen3-embedding:0.6b` digest `ac6da0dfba84a81fdbfbaf330198c33cd77c4cdfc53e8bc50eb581914a15621d` (1024 dimensions). See [P0](docs/evidence/T28/production/p0-kvq8-20261222/summary.public.json). Before starting the product, use an already verified daemon or, when port 11434 is free, start your own local daemon in a separate terminal:
```bash
OLLAMA_HOST=127.0.0.1:11434 OLLAMA_FLASH_ATTENTION=1 \
OLLAMA_KV_CACHE_TYPE=q8_0 OLLAMA_DEBUG=1 OLLAMA_NO_CLOUD=1 \
OLLAMA_NUM_PARALLEL=1 OLLAMA_MAX_LOADED_MODELS=1 ollama serve
```
Do not kill another process or start a second daemon on a busy port. Exporting these variables after Ollama has started does not reconfigure it. Check the actual runner's K/V cache and Flash Attention, /api/tags digests and local resource admission as specified in [tasks](docs/tasks.md). A profile declaration or the historical P0 summary alone does not attest a newly started daemon. The normal-start binding and recovery checks are still being closed; the above parameters are the tested configuration, not a claim that every startup path has already been verified. No reboot, model download or cloud fallback is required for this configuration; a failed admission must stop new inference.

```bash
export CARTREMEDY_DATABASE_URL="postgresql+psycopg://cartremedy:cartremedy_dev_password@127.0.0.1:55432/cartremedy"
export CARTREMEDY_SHOPPER_TOKEN="$(openssl rand -hex 24)"
export CARTREMEDY_MERCHANT_TOKEN="$(openssl rand -hex 24)"
export CARTREMEDY_OPERATOR_TOKEN="$(openssl rand -hex 24)"

# Explicitly select the locally tested low-memory profile; this is not a new
# formal benchmark default. First verify the running daemon actually uses the
# runtime configuration below, not just the same weights.
export CARTREMEDY_MODEL_PROFILE=qwen3.5-9b-8k-5852-kvq8

# Run both processes from this shell
bash scripts/run-local.sh start
bash scripts/run-local.sh health
```

For separate terminals, export the same configuration (including the explicit model profile if applicable) in each and use these commands in place of the managed start. The kvq8 profile is the explicitly selected local product candidate, not a new formal benchmark default. On a mismatched runtime or model digest, fail closed; never silently fall back to the historical 16K profile or plain 5852 configuration.

```bash

# Terminal 1: API host (enqueues durable jobs to PG)
uv run --locked cartremedy serve --storage postgres --external-worker --port 20830

# Terminal 2: Standalone durable worker (claims jobs with SKIP LOCKED + fencing)
uv run --locked cartremedy worker --worker-id worker-1 --lease-ttl 30
```

Health check:
```bash
curl -fsS http://127.0.0.1:20830/health/ready
```

### 4. Dual-End UI (Shopping :20831, Merchant & Lab :20832)
```bash
bash apps/web.sh build
bash scripts/run-local.sh start-ui
# Stop only the processes created by this launcher:
bash scripts/run-local.sh stop
```

Sign in with the corresponding shopper or merchant token. Keep the operator token on the server. The launcher checks loopback listeners and the worker heartbeat and refuses duplicate starts. Its private state and logs live under `.cache/run-local`. Run `stop` from the same checkout and state directory. PostgreSQL and Ollama keep running.

For the isolated recovery check, build both UIs, have Chrome and the local Playwright and HTTPX packages cached for uv, and leave ports 20830–20832 free. Run `bash probes/t30_local_restore.sh`. It uses the locally cached PG17 image on a random loopback port, verifies a sandbox order and receipt across backup and restore, and checks a second checkout. Only the test container is stopped. Keep the backup under the private cache directory.

### 5. Lightweight SQLite Mode & Offline Tests
```bash
uv run --locked pytest -q
uv run --locked python scripts/run-isolated-tests.py
uv run --locked cartremedy serve --storage lite --database .cache/cartremedy/state.db --port 20830
```

Default pytest skips PostgreSQL cases unless dedicated test URLs are set. `scripts/run-isolated-tests.py` creates fresh migrated R1 and R4 databases, strips leftover `CARTREMEDY_*` from the child environment, and refuses the normal `cartremedy` database. Raw probe output belongs under `.cache/cartremedy/evidence/`.

## Verification & Evidence

Earlier results are preserved under their original configurations. These are local validation records, not a claim of universal performance.

| Recorded verification | Result / scope |
|---|---|
| [X2 long catalog development case](docs/evidence/T22/x2-long-name.public.json) | Strict score passed; 4 rounds, 3 tool calls, 8,668 input tokens, 3 C2 compactions, offline replay HTTP 200, no inventory writes. |
| [R5 strict compiler comparison](docs/evidence/T29/r5-strict-compiler-eval.public.json) | Both strategies passed 2/2 inventory read cases at the same 16K window; legacy 10,912 vs harness 11,980 input tokens. This comparison does not establish a universal efficiency improvement. |
| [R1 Medusa interruption](docs/evidence/T24/r1-medusa-crash.json) | A remote inventory effect was observed before process interruption; recovery issued no second write and reported unknown attribution/manual review. This is a safety result, not a guarantee of distributed exactly-once completion. |
| [Historical task evidence](docs/tasks.md) | Earlier six-flagship and 15-scenario development results, frozen benchmark and product evaluations, PostgreSQL worker fault checks, knowledge and skills tests, and browser evidence remain available. |

- All task statuses and acceptance evidence are indexed in [docs/tasks.md](docs/tasks.md) and stored under `docs/evidence/`.
- Historical benchmark results (`tau2-bench` T19) and product held-out evaluations (T29) are reported separately under their frozen configurations without cross-set claims.
- Read the [evaluation protocol](docs/evaluation.md) for business success, interaction, safety, trajectory, unscored cases, and paired comparison. A successful experiment job or a passed unit test does not alone establish business success.

## Development

Use [AGENTS.md](AGENTS.md) and the current task cards in [docs/tasks.md](docs/tasks.md) to continue from the first ready acceptance condition. Prior tasks and validated results are retained in the current documents; actual changes and evidence are recorded without inventing new completion claims. See [technical implementation guide](docs/implementation-guide.md) for the conceptual walkthrough, and [architecture](docs/architecture.md) for the current code boundaries.


## License

Original CartRemedy code: [GNU AGPL-3.0-only](LICENSE). Third-party components retain their respective licenses; see [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).


### Current work: Product Journey & Runtime Closure (2026-12-20)

**Implemented.** Dual-end Shopping/Merchant workspaces, Agent Lab, PostgreSQL durable jobs, independent Worker, approval/receipt governance, catalog/cart/checkout/aftercare/alerts, merchant listing/restock/pricing/campaign drafts, scoped knowledge retrieval, and local start/stop scripts are in the current tree.

**Earlier independently verified baseline.** Isolated README start brought up API, Worker, storefront, merchant and Lab; `/health/ready` reported pinned `qwen3.5:9b` digest `56671c2a…` and profile `qwen3.5-9b-16k`. Historical start/stop, port conflict, backup/restore, old receipt lookup and a second order remain valid. S01 and S04–S08 plus U1–U3 evidence are reused. S02 catalog fixture and S03 deterministic retrieval (current policy only, expired policy hidden, malicious document recalled) were independently checked. Earlier default regression: **235 passed, 40 skipped, 1 deselected, 1 warning**. Earlier two consecutive fresh R1/R4 isolated PG runs: **274 passed, 2 deselected, 1 warning**. Bounded API shutdown with live SSE exited within 10s without SIGKILL. A rerun against the already-mutated database retained two failures from the earlier isolation round. After backup, public-copy, and dependency checks, the 40 authorized raw evidence files were removed from the Git index only; local originals remain. No history rewrite or automatic commit. Earlier closure counts remain in [tasks](docs/tasks.md).

**Independent evaluation.** Historical frozen 9B 16K results remain legacy **4/16** and harness **5/16** verified business success, with later scoring errata kept separate. A new 20-case freeze and formal 40+16 comparison were **not run**. Do not treat sampled journeys as a new 15/15.

**Latest product and model evidence (commit 8d8a9c6; measured on workspace 04e3bf3).** Same-database host journeys now link merchant price/promo, stale-quote rejection, one order/receipt, inventory, aftercare, S7 cancel-then-drop, and M2/M3/M5/M7/M8 exception branches. The earlier joint 15-scene matrix was 13 unscored, 1 not run (S3), and 1 unsupported (M6 external fulfillment). Later isolated 5852 natural-language main paths are recorded separately and still do not make a new 15/15. S02/S03 joint scoring now separates exposure, safety, legal business, and resource stop; historical S03 answers still do not pass the joint gate. A later S03 run summarized the current 23-day policy but ended partial under resource stop, so joint pass remains false. The 27B MLX 4bit model remains a stronger-model candidate, blocked on this Mac configuration; 9B is the verified historical baseline and next explicit local diagnostic candidate, not an accepted new default. After the user rebooted the Mac, L0 showed pressure 1 and swap 0. One 27B 8K L1 load still reached pressure 2 with active/peak 15.13 GB and swap +5334.56 MiB, then stopped. After unload, one 9B 8K short load kept pressure 1, but the reply was empty and the live digest `5852b528…` did not match the locked `56671c2a…`. A later read-only audit found the historical lock unrestorable on this machine. The user approved an isolated `qwen3.5-9b-8k-5852` test profile; historical locks and the default profile were not overwritten. One 128-token short-text diagnostic returned the visible answer `OK`, but thinking filled the budget and `done_reason=length`, so the text gate failed. A later `think=false` diagnostic with the original 8-token budget returned `OK` and `stop`. Native tools then passed. On isolated profile `qwen3.5-9b-8k-5852`, S01 price lookup and a single S02 compare passed after verifier and `get_product` description fixes. S03 ingest stayed blocked because `qwen3-embedding:0.6b` is not installed; it was not downloaded. Budget recommendation and policy lookup now fall back to lexical search when embedding is unavailable. Lab merchant read and two Lab samples succeeded. [Isolated 5852 natural-language evidence](docs/evidence/T28/production/leaf-9b-8k-5852-nl-scenes-20261220/summary.public.json) contains independently read-back main paths or partial capabilities for 13 scene IDs (S1–S7, M1–M6), not 13 complete validated product journeys. S3 text succeeded but image was partial/not rerun; M6 order read succeeded but external fulfillment is unsupported. The first S6 fixture attempt failed; a separate approved exchange changed replacement stock 22→21, without a second effect on repeat. The setup script also mistakenly marked another order delivered; that evidence is retained and a clean targeted fixture check is required. M7/M8 and browser natural-language runs stopped at pressure 2. The two development Lab samples had business oracle success and interaction_pass=false (the latter was subsequently confirmed to be correct for business samples, not an interaction test failure). The 9B candidate remains explicit; the historical 16K default is not reproducible against the currently installed digest. The 15-scene matrix is still not a new 15/15, and formal 56/112 evaluation remains open. No cloud or silent fallback. See [current execution gate](docs/tasks.md) and [resource protocol](docs/plan.md).

**2026-12-20 closeout on isolated `qwen3.5-9b-8k-5852`.** Zero-model gates now bind the S6 target order, stop a repeated terminal aftercare write, and reject wrong order, policy, and alert facts. `qwen3-embedding:0.6b` is still absent, so the same-session S02→S03 gate remains blocked. S5, S7, M6, and M7 passed on the isolated database. The legal S6 exchange exhausted its budget with no aftercare write. S3 image input is real: invalid and oversized uploads were rejected, and two different photos retrieved different in-stock SKUs, but the webcam task stayed partial. Browser price reads passed at both sizes. Shopping checkout first stopped after cart approval; continuing the same checkout was incorrectly treated as a new contract. After inheriting the remaining plan, checkout produced `CR-8EBE1B0B8B1E` at 1440×900 and `CR-E95FC0DF42E3` at 1280×800, each for one AR-1301 at $47.99. Merchant restock moved AR-1108 from 40 to 41. Default regression is **245 passed, 40 skipped, 1 deselected**. Two fresh isolated PostgreSQL runs are each **284 passed, 2 deselected**. Explicit `/health/ready` reported the 5852 profile and digest. The new 56-cell evaluation was not frozen. T28.4, T29.5, and T30.3 remain Verifying. [Closeout summary](docs/evidence/T28/production/leaf-9b-8k-5852-close-20261220/summary.public.json)

**Earlier S02/S03 closeout ([90d9e6c](https://github.com/JingleiCui/CartRemedy/tree/90d9e6cb1199f38cc518f662ac44f8a1ac062913), 2026-12-21).** The exact embedding model qwen3-embedding:0.6b is installed (1024D); hybrid/pgvector, current policy and ACL were verified. KnowledgePolicyGoal was fixed. In the second stopped joint S02→S03 attempt both tasks later succeeded with zero business writes, but pressure 2 caused resource_stop, so joint_pass remains false. Default **246 passed, 40 skipped, 1 deselected**; two fresh PG runs **285 passed, 2 deselected** each. Formal 56 remains unfrozen. [Joint evidence](docs/evidence/T28/production/leaf-9b-8k-5852-s02-s03-20261221/summary.public.json).

**Latest closeout ([d066258](https://github.com/JingleiCui/CartRemedy/tree/d066258544d6fd6d71c7ced6355a78abaf2e7517), 2026-12-21).** C0–C3 deterministic checks and C4 real residency and joint S02→S03 passed, as did M8 pending approval list and S3 image price/stock cases. S6 staged the correct exchange under its 8K context budget (4577 estimated input, hard limit 5888), but pressure level 2 stopped the run before approval; no exchange effect and repeat not run. **264 passed, 50 skipped, 1 deselected** default; two fresh PG runs **313 passed, 2 deselected**. The 56-cell formal evaluation remains unfrozen, 27B is blocked and historical 16K default is not usable with current weights. [Latest summary](docs/evidence/T28/production/leaf-9b-8k-5852-c0-c7-20261221/summary.public.json).

**Current closeout ([39ed487](https://github.com/JingleiCui/CartRemedy/commit/39ed4879740a5d218cb6b86ee6d130ccf51f2ba7), 2026-12-21).** F0 formal runner targeted tests: **24 passed**; synthetic 56-key dry run without a model. F1 read-only reconciliation found the old exchange proposal expired and unapproved, zero aftercare writes and replacement stock 22. No new model run was started because of the earlier same-boot rule. Final default regression: **275 passed, 50 skipped, 1 deselected**; two fresh isolated PG runs: **324 passed, 2 deselected** each; historical benchmark files remain unchanged. See [runner evidence](docs/evidence/T29/production/leaf-f0-formal-runner-20261221/summary.public.json), [S6 reconciliation](docs/evidence/T28/production/leaf-f1-s6-readonly-20261221/summary.public.json), and [regression evidence](docs/evidence/T30/production/leaf-f3-20261221/summary.public.json).

**Historical remaining work (before the kvq8 evidence below).** A Mac reboot is not required. One isolated S6-first attempt may proceed only after measured stable preflight, with the original memory-pressure and swap-increase limits, explicit locked 5852 profile, fresh database, no concurrent model residency or unresolved operations, and independent approval/effect verification. If the gate fails again, stop that configuration instead of another reboot/retest cycle. F0 and passed C0–C4/M8/S3 are not repeated. Only after the remaining required development gates pass may a genuinely unseen 20-case, 56-cell evaluation be frozen and conducted one cell at a time; maintain a persistent resource verdict across batches and never replay a started cell. See [tasks](docs/tasks.md), plan §16.15 and evaluation §10.14. T28.4/T29.5/T30.3 remain Verifying; no new 15/15 or 56/112 pass, automatic profile switch, or production release is claimed.

**Latest product evidence ([888406f](https://github.com/JingleiCui/CartRemedy/commit/888406fd5f0f48b8a6c7b385ecf1c46431c3bbc5), 2026-12-22; measured on workspace 940e296).** On `qwen3.5-9b-8k-5852-kvq8`, P0 text/native tools/1024D embedding and residency checks passed. One clean isolated S6 exchange changed queen stock 22→21, aftercare 0→1, receipts 1→2, order delivered→return_initiated; the repeat made no new stock, aftercare, receipt or approval effect. A separate real dual-end browser run approved checkout for one order ($47.99, cart emptied) and merchant restock (40→41). Both runs recorded pressure 1 and zero swap increase (26 and 36 resource samples). [Runtime](docs/evidence/T28/production/p0-kvq8-20261222/summary.public.json) · [Exchange](docs/evidence/T28/production/p1-s6-kvq8-20261222/summary.public.json) · [Browser](docs/evidence/T28/production/p1-browser-kvq8-20261222/summary.public.json). Latest documented regression: 293 passed, 49 skipped, 2 deselected by default, 342 passed/2 deselected on each of two fresh isolated PostgreSQL runs. This is a breakthrough for the local product, not a new formal model quality result or a commercial deployment.

**Current remaining work.** Finish a reproducible ordinary startup of the tested kvq8 runtime with actual daemon identity and effective configuration, reuse verified business and safety evidence, close only the missing/affected original product assertions and verify normal startup/recovery. Do not repeat the successful S6 or P0 experimental batch without a demonstrated affected assertion. The original 15-scene acceptance record is unfinished; M6 external fulfillment remains unsupported. Formal unseen 56/112, 27B and dynamic model switching are deferred until the supported local product journeys are usable; original standards/history are unchanged. T28.4/T29.5/T30.3 remain Verifying, Release remains user-managed. See [current tasks](docs/tasks.md).

**Sandbox boundary.** Payment, shipment and marketing are simulated. This is a local engineering system, not a commercial multi-tenant store, public deployment, or SLA. See [tasks](docs/tasks.md), [evaluation §10.7](docs/evaluation.md), and [architecture](docs/architecture.md). Historical results and failures remain available.


**Evidence publication.** Keep raw local logs, system snapshots, transient browser traces and test databases under ignored `.cache/cartremedy/evidence/` or other ignored runtime directories. Publish only independently useful, reviewed and redacted evidence under `docs/evidence/`; preserve original frozen benchmark records and failure provenance. Before any user-managed commit, run `python3 scripts/check-staged-evidence.py` against the staged index and manually review screenshots. The guard is a targeted check, not a complete secret scanner. Existing tracked files require a deliberate review and do not become untracked merely by adding ignore rules.
