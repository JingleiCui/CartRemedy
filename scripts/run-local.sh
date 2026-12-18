#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
PID_DIR="${CARTREMEDY_RUN_STATE_DIR:-$ROOT/.cache/run-local}"
mkdir -p "$PID_DIR"

export CARTREMEDY_DATABASE_URL="${CARTREMEDY_DATABASE_URL:-postgresql+psycopg://cartremedy:cartremedy_dev_password@127.0.0.1:55432/cartremedy}"
export CARTREMEDY_SHOPPER_TOKEN="${CARTREMEDY_SHOPPER_TOKEN:-local-shopper-token}"
export CARTREMEDY_MERCHANT_TOKEN="${CARTREMEDY_MERCHANT_TOKEN:-local-merchant-token}"
export CARTREMEDY_OPERATOR_TOKEN="${CARTREMEDY_OPERATOR_TOKEN:-local-operator-token}"
API_PORT="${CARTREMEDY_API_PORT:-20830}"

cmd="${1:-help}"

case "$cmd" in
  start)
    if [[ ! -d .cache/upstream/commerce/.git ]]; then
      echo "Prepare the pinned Retail checkout with bash probes/retail.sh" >&2
      exit 2
    fi
    if [[ "${CARTREMEDY_SKIP_COMPOSE:-0}" != 1 ]]; then
      docker compose -f "$ROOT/docker-compose.yml" up -d --wait
    fi
    uv run --locked --python 3.12 alembic upgrade head
    nohup uv run --locked --python 3.12 --project "$ROOT" cartremedy serve --storage postgres --external-worker --port "$API_PORT" > "$PID_DIR/api.log" 2>&1 &
    echo $! > "$PID_DIR/api.pid"
    nohup uv run --locked --python 3.12 --project "$ROOT" cartremedy worker --worker-id local-worker-1 --lease-ttl 30 > "$PID_DIR/worker.log" 2>&1 &
    echo $! > "$PID_DIR/worker.pid"
    for _ in {1..60}; do
      if curl -fsS "http://127.0.0.1:${API_PORT}/health/ready" >/dev/null 2>&1 &&
         kill -0 "$(cat "$PID_DIR/worker.pid")" 2>/dev/null; then
        echo "CartRemedy API and Worker are ready on port ${API_PORT}."
        exit 0
      fi
      sleep 0.5
    done
    echo "Startup failed. See $PID_DIR/api.log and $PID_DIR/worker.log." >&2
    exit 1
    ;;
  health)
    curl -fsS "http://127.0.0.1:${API_PORT}/health/ready"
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
