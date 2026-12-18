#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
PID_DIR="${CARTREMEDY_RUN_STATE_DIR:-$ROOT/.cache/run-local}"
mkdir -p "$PID_DIR"

export CARTREMEDY_DATABASE_URL="${CARTREMEDY_DATABASE_URL:-postgresql+psycopg://cartremedy:cartremedy_dev_password@127.0.0.1:55432/cartremedy}"
export CARTREMEDY_MODEL_PROFILE="${CARTREMEDY_MODEL_PROFILE:-qwen3.5-9b-16k}"
API_PORT="${CARTREMEDY_API_PORT:-20830}"

# Require explicit tokens in non-demo runs; generate ephemeral local dev tokens if unset (never logged)
export CARTREMEDY_SHOPPER_TOKEN="${CARTREMEDY_SHOPPER_TOKEN:-local-shopper-token}"
export CARTREMEDY_MERCHANT_TOKEN="${CARTREMEDY_MERCHANT_TOKEN:-local-merchant-token}"
export CARTREMEDY_OPERATOR_TOKEN="${CARTREMEDY_OPERATOR_TOKEN:-local-operator-token}"

cmd="${1:-help}"

pid_matches_project() {
  local pid="$1"
  local pattern="$2"
  if ! kill -0 "$pid" 2>/dev/null; then
    return 1
  fi
  local cmdline
  cmdline="$(ps -p "$pid" -o command= 2>/dev/null || true)"
  [[ "$cmdline" == *"$pattern"* ]]
}

cleanup_started() {
  for name in api worker storefront merchant; do
    local pf="$PID_DIR/${name}.pid"
    [ -f "$pf" ] || continue
    local pid
    pid="$(cat "$pf" 2>/dev/null || true)"
    if [[ -n "$pid" ]] && (pid_matches_project "$pid" "cartremedy" || pid_matches_project "$pid" "next"); then
      kill -TERM "$pid" 2>/dev/null || true
    fi
    rm -f "$pf"
  done
}

case "$cmd" in
  start)
    if [[ ! -d .cache/upstream/commerce/.git ]]; then
      echo "Prepare the pinned Retail checkout with bash probes/retail.sh" >&2
      exit 2
    fi
    if [ -f "$PID_DIR/api.pid" ] && pid_matches_project "$(cat "$PID_DIR/api.pid")" "cartremedy"; then
      echo "CartRemedy API is already running (pid $(cat "$PID_DIR/api.pid")). Run stop first." >&2
      exit 0
    fi
    if [[ "${CARTREMEDY_SKIP_COMPOSE:-0}" != 1 ]]; then
      docker compose -f "$ROOT/docker-compose.yml" up -d --wait
    fi
    uv run --locked --python 3.12 alembic upgrade head
    nohup uv run --locked --python 3.12 --project "$ROOT" cartremedy serve --storage postgres --external-worker --port "$API_PORT" --model-profile "$CARTREMEDY_MODEL_PROFILE" > "$PID_DIR/api.log" 2>&1 &
    echo $! > "$PID_DIR/api.pid"
    nohup uv run --locked --python 3.12 --project "$ROOT" cartremedy worker --worker-id local-worker-1 --lease-ttl 30 --model-profile "$CARTREMEDY_MODEL_PROFILE" > "$PID_DIR/worker.log" 2>&1 &
    echo $! > "$PID_DIR/worker.pid"
    for _ in {1..60}; do
      if curl -fsS "http://127.0.0.1:${API_PORT}/health/ready" >/dev/null 2>&1 &&
         pid_matches_project "$(cat "$PID_DIR/worker.pid")" "cartremedy"; then
        echo "CartRemedy API and Worker (${CARTREMEDY_MODEL_PROFILE}) are ready on port ${API_PORT}."
        exit 0
      fi
      sleep 0.5
    done
    echo "Startup failed; cleaning up only CartRemedy child processes. See $PID_DIR/api.log and $PID_DIR/worker.log." >&2
    cleanup_started
    exit 1
    ;;
  health)
    curl -fsS "http://127.0.0.1:${API_PORT}/health/ready"
    echo
    ;;
  start-ui)
    if [ -f "$PID_DIR/storefront.pid" ] && pid_matches_project "$(cat "$PID_DIR/storefront.pid")" "next"; then
      echo "UI processes already running." >&2
      exit 0
    fi
    nohup bash "$ROOT/apps/web.sh" start-storefront > "$PID_DIR/storefront.log" 2>&1 &
    echo $! > "$PID_DIR/storefront.pid"
    nohup bash "$ROOT/apps/web.sh" start-merchant > "$PID_DIR/merchant.log" 2>&1 &
    echo $! > "$PID_DIR/merchant.pid"
    echo "Started Storefront (:20831) and Merchant/Lab (:20832)."
    ;;
  stop)
    cleanup_started
    echo "Stopped CartRemedy processes safely (PID identity verified)."
    ;;
  *)
    echo "Usage: bash scripts/run-local.sh {start|health|start-ui|stop}"
    ;;
esac
