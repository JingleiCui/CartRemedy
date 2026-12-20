#!/usr/bin/env bash
# Deterministic browser admission test. Leave jobs queued for cancellation.
set -euo pipefail
cd "$(dirname "$0")/.."
db="cr_questions_$(date +%s)_$$"
out=".cache/$db"
mkdir "$out"
echo "$out"
export CARTREMEDY_DATABASE_URL="postgresql+psycopg://cartremedy:cartremedy_dev_password@127.0.0.1:55432/$db"
export CARTREMEDY_SHOPPER_TOKEN=$(openssl rand -hex 24)
export CARTREMEDY_MERCHANT_TOKEN=$(openssl rand -hex 24)
export CARTREMEDY_PROBE_API=http://127.0.0.1:20830
.venv/bin/python - <<'PY'
import socket
for port in (20830, 20831, 20832):
    with socket.socket() as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", port))
PY
docker exec cartremedy-pg17 createdb -U cartremedy "$db"
.venv/bin/alembic upgrade head
export HISTORY_CASE=${1:-}
.venv/bin/python - <<'PY'
from uuid import uuid4
import os
from cartremedy.runtime.state import ClarificationQuestion, Principal
from cartremedy.storage.postgres import PostgresStorage
storage = PostgresStorage(os.environ["CARTREMEDY_DATABASE_URL"])
actor = Principal(actor_id="demo-user", role="shopping", tenant_id="acme-retail")
if os.environ["HISTORY_CASE"] == "--older":
    for _ in range(21):
        storage.create_session(actor, "full")
session = storage.create_session(actor, "full")
if os.environ["HISTORY_CASE"] == "--older":
    for index in range(32):
        old = storage.create_task(session.id, actor)
        storage.checkpoint(old.model_copy(update={"status": "cancelled"}), actor,
                           uuid4().hex, "turn_started", {"text": f"Earlier request {index}"})
for cap in (20, 40):
    question = ClarificationQuestion(id=uuid4().hex, intent_revision=1, missing_field="target_ref",
                                     options=["AR-1301", "AR-1302"], prompt=f"Which product under ${cap}?")
    task = storage.create_task(session.id, actor)
    storage.checkpoint(task.model_copy(update={
        "status": "waiting_user", "pending_questions": [question], "intent_revision": 1,
    }), actor, uuid4().hex, "turn_started", {"text": f"Find something under ${cap}"})
PY
.venv/bin/cartremedy serve --external-worker --port 20830 >"$out/api.log" 2>&1 &
api=$!
trap 'kill "$api" 2>/dev/null || true; wait "$api" 2>/dev/null || true' EXIT
uv run --offline --no-project --with playwright --with httpx python probes/t28_4_async_browser.py "$out" --questions "$@"
