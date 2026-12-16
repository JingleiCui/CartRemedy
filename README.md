# CartRemedy

CartRemedy is a local commerce agent sandbox with a consumer storefront, a merchant portal, a shared Agent Core, and an Agent Lab. It reuses the Anthropic Retail fixtures, business backends, views and components. CartRemedy adds a local Ollama loop, scoped identities, durable business state, explicit approvals, and replay.

**Status.** The four surfaces run on macOS. The project has passed the recorded end-to-end demonstrations. Open-source release is pending the project licence decision. The local evaluation records also describe the limits of the agent on frozen public tasks. See the [authoritative task and evidence log](docs/tasks.md).

## Run locally

Install Python 3.12, uv, Node.js 24, npm and Ollama. The local model service listens on port 11434. Pull the generation and embedding weights if needed.

```bash
ollama pull qwen3.5:9b
ollama pull qwen3-embedding:0.6b
uv sync --locked --python 3.12
bash probes/retail.sh
uv run --locked cartremedy doctor
bash apps/web.sh build
```

Start the API in one terminal with distinct local tokens. Save the printed values for the browser sign-in fields.

```bash
export CARTREMEDY_SHOPPER_TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe())')"
export CARTREMEDY_MERCHANT_TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe())')"
printf 'Shopping token  %s\nMerchant token  %s\n' "$CARTREMEDY_SHOPPER_TOKEN" "$CARTREMEDY_MERCHANT_TOKEN"
uv run --locked cartremedy serve
```

Start each web app in its own terminal.

```bash
bash apps/web.sh start-storefront   # 127.0.0.1:20831
bash apps/web.sh start-merchant     # 127.0.0.1:20832
```

Open [Shopping](http://127.0.0.1:20831) and [Merchant](http://127.0.0.1:20832) with their respective tokens. Open **Agent Lab** from either navigation bar. The [API reference](http://127.0.0.1:20830/docs) lists the local endpoints. For a fresh sandbox, start the API with `--database .cache/cartremedy/fresh.db`. The default SQLite file is `.cache/cartremedy/state.db`.

## Verify

```bash
uv run --locked pytest -q
uv run --locked pytest -q -m local_model -s
uv run --locked cartremedy eval run --profile smoke --provider ollama
uv run --locked cartremedy eval run --profile public-dev --provider ollama --task-id 0 --strategy candidate
uv run --locked cartremedy eval run --profile public-held-out --provider ollama --strategy full
uv run --locked cartremedy replay <trace-id>
```

The smoke profile starts a temporary API, verifies durable checkout, after-sales and recovery, runs policy retrieval, then exercises real local vision and SQL tool calls. The public profiles install the pinned benchmark dependencies and run development or frozen test tasks in an isolated process. It requires public dependency access on first setup. Model requests use loopback and the extra API budget is zero.

For browser acceptance, build both apps first. Install the browser once with `uv run --with 'playwright==1.60.0' playwright install chromium` or set `CARTREMEDY_CHROMIUM` to a compatible installed executable. Then run `uv run --with 'playwright==1.60.0' --locked python probes/browser.py` with ports 20830–20832 free. [Browser evidence](docs/evidence/T12/README.md) · [Local evaluation evidence](docs/evidence/T14/)

## Project references

- [AGENTS.md](AGENTS.md) and [tasks](docs/tasks.md)
- [Product](docs/product.md), [constitution](docs/constitution.md), [specification](docs/specs/cartremedy/spec.md), [decisions](docs/specs/cartremedy/clarify.md), and [plan](docs/specs/cartremedy/plan.md)
- [Implementation architecture](docs/architecture.md) and [evaluation protocol](docs/evaluation.md)
- [Research](docs/research.md), [implementation guide](docs/implementation-guide.md), and [interview guide](docs/interview.md)
- [Upstream versions, licences and asset provenance](upstream/manifest.toml)

The ACME Retail data are fictional. The prototype records simulated payments and drafts locally. Upstream source rights and image credits are documented in the upstream manifest. CartRemedy's own release licence is pending.

## 当前研发阶段

按权威任务表执行 T16 → T17 → T18 → T19 → T15。质量阶段使用本地模型、开发集诊断和独立评测。详见 [任务表](docs/tasks.md) 与 [评测协议](docs/evaluation.md)。
