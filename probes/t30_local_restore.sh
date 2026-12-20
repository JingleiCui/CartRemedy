#!/usr/bin/env bash
# Prerequisites: local PG17 image, migrated dependencies, both production UI builds.
set -euo pipefail
umask 077
cd "$(dirname "$0")/.."
out=$(mktemp -d "$PWD/.cache/local-restore.XXXXXXXX")
echo "$out"
export CARTREMEDY_RUN_STATE_DIR="$out/run" CARTREMEDY_SKIP_COMPOSE=1 CARTREMEDY_API_PORT=20830
export CARTREMEDY_MODEL_PROFILE=qwen3.5-9b-16k
export CARTREMEDY_SHOPPER_TOKEN=$(openssl rand -hex 16)
export CARTREMEDY_MERCHANT_TOKEN=$(openssl rand -hex 16)
export CARTREMEDY_OPERATOR_TOKEN=$(openssl rand -hex 16)
unset CARTREMEDY_DEMO_MODE CARTREMEDY_SANDBOX_FIXTURES CARTREMEDY_LOCAL_DEBUG
run_local() { bash scripts/run-local.sh "$@"; }
pg=$(docker run --pull=never -d --rm -e POSTGRES_PASSWORD=isolated_local -p 127.0.0.1::5432 pgvector/pgvector:pg17)
cleanup() {
  run_local stop || true
  docker stop "$pg" >/dev/null
}
trap cleanup EXIT
for i in {1..45}; do
  if docker exec "$pg" pg_isready -h 127.0.0.1 -U postgres >/dev/null; then break; fi
  sleep 1
done
port=$(docker port "$pg" 5432/tcp | cut -d: -f2)
base="postgresql+psycopg://postgres:isolated_local@127.0.0.1:$port"
docker exec "$pg" createdb -U postgres original
docker exec "$pg" createdb -U postgres restored
export CARTREMEDY_DATABASE_URL="$base/original"
# The occupied port belongs to this test; even the failing start must leave it intact.
.venv/bin/python - <<'PY'
import socket, subprocess
with socket.socket() as guard:
    guard.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    guard.bind(("127.0.0.1",20830))
    guard.listen()
    assert subprocess.run(["bash","scripts/run-local.sh","start"], stderr=subprocess.PIPE).returncode != 0
    assert guard.getsockname()[1] == 20830
print("port conflict rejected")
PY
if CARTREMEDY_MODEL_PROFILE=invalid-local-preflight run_local start; then exit 1; fi
echo "invalid profile refused"
browser_check() {
  PYTHONPATH=probes uv run --no-project --offline --with playwright --with httpx python - "$1" <<'PY'
import sys, os
from browser import sign_in, checkout
from playwright.sync_api import sync_playwright, expect
with sync_playwright() as pw:
    chrome = pw.chromium.launch(channel="chrome",headless=True)
    shop = chrome.new_page()
    ops = chrome.new_page()
    sign_in(shop,"http://127.0.0.1:20831",os.environ["CARTREMEDY_SHOPPER_TOKEN"])
    sign_in(ops,"http://127.0.0.1:20832",os.environ["CARTREMEDY_MERCHANT_TOKEN"])
    ops.get_by_role("button",name="Agent Lab").click()
    expect(ops.get_by_role("complementary",name="Agent Lab Navigation")).to_be_visible()
    if sys.argv[1] == "restored":
        shop.get_by_role("button",name="Review history",exact=True).click()
        expect(shop.get_by_label("Approval card",exact=True)).to_contain_text("applied")
        shop.get_by_role("button",name="Awaiting review",exact=True).click()
    checkout(shop)
    chrome.close()
PY
}
readback() {
  docker exec "$pg" psql -X -v ON_ERROR_STOP=1 -U postgres -d "$1" -Atc "SELECT r.id,r.result::jsonb->'data'->>'order_id',t.status,o.body::jsonb->>'total',md5(o.body),md5(r.result) FROM receipts r JOIN proposals p ON p.id=r.proposal_id JOIN tasks t ON t.id=p.task_id JOIN retail_state o ON o.id=r.result::jsonb->'data'->>'order_id' AND o.kind='order' WHERE t.status='succeeded' AND o.body::jsonb->>'status'='processing' ORDER BY r.id;"
}
run_local start
run_local health
run_local start-ui
if run_local start; then exit 1; fi
browser_check original
run_local stop
readback original >"$out/before.txt"
test "$(wc -l <"$out/before.txt")" -eq 1
docker exec "$pg" pg_dump -U postgres -Fc original >"$out/backup.dump"
docker exec -i "$pg" pg_restore --exit-on-error -U postgres -d restored <"$out/backup.dump"
readback restored >"$out/after.txt"
cmp "$out/before.txt" "$out/after.txt"
echo "order and receipt identical after restore"
export CARTREMEDY_DATABASE_URL="$base/restored"
run_local start
run_local health
run_local start-ui
browser_check restored
run_local stop
readback restored >"$out/final.txt"
test "$(wc -l <"$out/final.txt")" -eq 2
grep -Fxf "$out/before.txt" "$out/final.txt" >/dev/null
.venv/bin/python - <<'PY'
from pathlib import Path
import os
for path in Path(os.environ["CARTREMEDY_RUN_STATE_DIR"]).glob("*.log"):
    for role in ("SHOPPER","MERCHANT","OPERATOR"):
        assert os.environ[f"CARTREMEDY_{role}_TOKEN"] not in path.read_text()
PY
echo "new checkout verified; no role tokens in logs"
