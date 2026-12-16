#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PID_DIR="$ROOT/.cache/run-local"
mkdir -p "$PID_DIR"

export CARTREMEDY_DATABASE_URL="${CARTREMEDY_DATABASE_URL:-postgresql+psycopg://cartremedy:cartremedy_dev_password@127.0.0.1:55432/cartremedy}"
export CARTREMEDY_SHOPPER_TOKEN="${CARTREMEDY_SHOPPER_TOKEN:-local-shopper-token}"
export CARTREMEDY_MERCHANT_TOKEN="${CARTREMEDY_MERCHANT_TOKEN:-local-merchant-token}"
API_PORT="${CARTREMEDY_API_PORT:-20830}"

cmd="${1:-help}"

case "$cmd" in
  start)
    docker compose -f "$ROOT/docker-compose.yml" up -d
    (cd "$ROOT" && uv run --locked alembic upgrade head)
    nohup uv run --locked --project "$ROOT" cartremedy serve --storage postgres --external-worker --port "$API_PORT" > "$PID_DIR/api.log" 2>&1 &
    echo $! > "$PID_DIR/api.pid"
    nohup uv run --locked --project "$ROOT" cartremedy worker --worker-id local-worker-1 --lease-ttl 30 > "$PID_DIR/worker.log" 2>&1 &
    echo $! > "$PID_DIR/worker.pid"
    echo "Started API (pid $(cat "$PID_DIR/api.pid")) and Worker (pid $(cat "$PID_DIR/worker.pid"))."
    ;;
  health)
    curl -fsS "http://127.0.0.1:${API_PORT}/health"
    echo
    ;;
  start-ui)
    nohup bash "$ROOT/apps/web.sh" start-storefront > "$PID_DIR/storefront.log" 2>&1 &
    echo $! > "$PID_DIR/storefront.pid"
    nohup bash "$ROOT/apps/web.sh" start-merchant > "$PID_DIR/merchant.log" 2>&1 &
    echo $! > "$PID_DIR/merchant.pid"
    echo "Started Storefront (:20831) and Merchant/Lab (:20832)."
    ;;
  stop)
    for f in "$PID_DIR"/*.pid; do
      [ -f "$f" ] || continue
      pid="$(cat "$f")"
      kill "$pid" 2>/dev/null || true
      rm -f "$f"
    done
    echo "Stopped local CartRemedy processes."
    ;;
  *)
    echo "Usage: bash scripts/run-local.sh {start|health|start-ui|stop}"
    ;;
esac
