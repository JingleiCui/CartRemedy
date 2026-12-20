#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")/.."
mode="${1:---last-unit}"
case "$mode" in --last-unit|--text-boundary|--turn-capacity|--task-offline|--running-offline|--aftercare-expired|--aftercare-cancel|--analysis-drilldown) ;; *) exit 2 ;; esac
export CARTREMEDY_BROWSER_PROBE="$mode"
db="cr_last_unit_$(date +%s)_$$"
out=".cache/$db"
mkdir "$out"
echo "$out"
export CARTREMEDY_DATABASE_URL="postgresql+psycopg://cartremedy:cartremedy_dev_password@127.0.0.1:55432/$db"
export CARTREMEDY_SHOPPER_TOKEN=$(openssl rand -hex 24)
export CARTREMEDY_SECOND_SHOPPER_TOKEN=$(openssl rand -hex 24)
export CARTREMEDY_MERCHANT_TOKEN=$(openssl rand -hex 24)
export CARTREMEDY_OPERATOR_TOKEN=$(openssl rand -hex 24)
export CARTREMEDY_PROBE_API=http://127.0.0.1:20830
export CARTREMEDY_SANDBOX_FIXTURES=1 CARTREMEDY_DEMO_MODE=1
.venv/bin/python - <<'PYTHON'
import socket
for port in (20830, 20831, 20832):
    with socket.socket() as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", port))
PYTHON
docker exec cartremedy-pg17 createdb -U cartremedy "$db"
.venv/bin/alembic upgrade head
worker=""
if [ "$mode" = --last-unit ] || [ "$mode" = --aftercare-expired ] || [ "$mode" = --aftercare-cancel ]; then
    .venv/bin/cartremedy worker --worker-id closure-browser-worker >"$out/worker.log" 2>&1 &
    worker=$!
elif [ "$mode" = --running-offline ] || [ "$mode" = --analysis-drilldown ]; then
    .venv/bin/python - >"$out/worker.log" 2>&1 <<'PYTHON' &
import asyncio
import os
from pathlib import Path
from cartremedy.adapters.commerce import Retail
from cartremedy.storage.postgres import PostgresStorage
from cartremedy.worker import AgentWorker

class DelayedProvider:
    async def complete(self, request):
        print("provider wait active", flush=True)
        try:
            await asyncio.sleep(180)
        except asyncio.CancelledError:
            print("provider wait cancelled", flush=True)
            raise
        raise AssertionError("Probe must cancel before the provider responds")

class AnalysisToolSequence:
    def __init__(self):
        self.called = False

    async def complete(self, request):
        from cartremedy.ollama import ProviderError
        from cartremedy.runtime.provider import ModelResponse, ProposedCall

        if self.called:
            raise ProviderError("analysis_probe_no_model_answer")
        self.called = True
        return ModelResponse(calls=[
            ProposedCall(name="analyze_sales", arguments={"sql": "SELECT listing_id, stock FROM listings WHERE listing_id = 'AR-1301'"}),
            ProposedCall(name="analyze_sales", arguments={"sql": "SELECT category, SUM(stock) AS stock FROM listings GROUP BY category"}),
        ])

storage = PostgresStorage(os.environ["CARTREMEDY_DATABASE_URL"])
retail = Retail(Path(".cache/upstream/commerce"))
provider = AnalysisToolSequence() if os.environ["CARTREMEDY_BROWSER_PROBE"] == "--analysis-drilldown" else DelayedProvider()
asyncio.run(AgentWorker(storage, provider, retail.registry(storage), retail,
                        worker_id="running-offline-probe").run_forever())
PYTHON
    worker=$!
fi
.venv/bin/python - >"$out/api.log" 2>&1 <<'PYTHON' &
import os
import uvicorn
from cartremedy.adapters.commerce import Retail
from cartremedy.api import create_app
from cartremedy.runtime.state import Principal
from cartremedy.storage.postgres import PostgresStorage
from pathlib import Path
storage = PostgresStorage(os.environ["CARTREMEDY_DATABASE_URL"])
tokens = {}
for name, actor, role in [
    ("SHOPPER", "last-unit-a", "shopping"),
    ("SECOND_SHOPPER", "last-unit-b", "shopping"),
    ("MERCHANT", "last-unit-merchant", "merchant"),
]:
    tokens[os.environ[f"CARTREMEDY_{name}_TOKEN"]] = Principal(actor_id=actor, role=role, tenant_id="acme-retail")
provider = None
if os.environ["CARTREMEDY_BROWSER_PROBE"] not in {"--last-unit", "--aftercare-expired", "--aftercare-cancel"}:
    from cartremedy.runtime.model_profile import DEFAULT_MODEL_PROFILES
    from cartremedy.runtime.provider import build_provider
    profile = DEFAULT_MODEL_PROFILES.resolve("qwen3.8-27b-mlx-16k")
    provider = build_provider(profile, storage=storage)
uvicorn.run(create_app(storage, tokens, provider=provider, retail=Retail(Path(".cache/upstream/commerce")), embedded_worker=False),
            host="127.0.0.1", port=20830)
PYTHON
api=$!
cleanup() {
    kill "$api" 2>/dev/null || true
    if [ -n "$worker" ]; then kill "$worker" 2>/dev/null || true; fi
    wait 2>/dev/null || true
}
trap cleanup EXIT
uv run --offline --no-project --with playwright --with httpx python probes/t28_4_async_browser.py "$out" "$mode"
