"""Affected-path live PG 17 + Qwen3.5:9b regression for T22 (plan transitions), T26 (historical fork vs live PG), SSE, and KB."""

import json
import os
from pathlib import Path
import subprocess
import sys
import time

import httpx

from cartremedy.adapters.commerce import Retail
from cartremedy.durable import redact_dsn
from cartremedy.storage.postgres import DEFAULT_PG_URL, PostgresStorage

API_PORT = 20842
API_URL = f"http://127.0.0.1:{API_PORT}"
MERCHANT_TOKEN = "t28-merchant-token-local"
SHOPPER_TOKEN = "t28-shopper-token-local"
RETAIL_PATH = Path(".cache/upstream/commerce")
OUT_PATH = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(".cache/cartremedy/evidence/T28/final-affected-regression.json")


def wait_health(url: str, timeout: float = 20.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            r = httpx.get(f"{url}/health", timeout=2.0)
            if r.status_code == 200:
                return r.json()
        except Exception:
            pass
        time.sleep(0.25)
    raise RuntimeError("API server did not become healthy")


def main() -> int:
    dsn = os.environ.get("CARTREMEDY_DATABASE_URL", DEFAULT_PG_URL)
    storage = PostgresStorage(dsn)
    storage.check_health()
    with storage.connection(write=True) as conn:
        for tbl in ("outbox_events", "task_jobs", "task_leases", "receipts", "approvals", "proposals", "checkpoints", "events", "tasks", "sessions", "retail_state"):
            conn.execute(f"DELETE FROM {tbl}")
        # Set State A for AR-1002 = 3
        Retail._write(conn, "inventory", "AR-1002", "acme-retail", {"stock": 3})

    env = {
        **os.environ,
        "CARTREMEDY_DATABASE_URL": dsn,
        "CARTREMEDY_SHOPPER_TOKEN": SHOPPER_TOKEN,
        "CARTREMEDY_MERCHANT_TOKEN": MERCHANT_TOKEN,
    }
    api_proc = subprocess.Popen(
        [sys.executable, "-m", "cartremedy", "serve", "--storage", "postgres", "--external-worker", "--port", str(API_PORT)],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    worker_proc = subprocess.Popen(
        [sys.executable, "-m", "cartremedy", "worker", "--worker-id", "reg-worker-1", "--lease-ttl", "30"],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    try:
        wait_health(API_URL)
        time.sleep(0.5)
        m_headers = {"Authorization": f"Bearer {MERCHANT_TOKEN}"}
        s_headers = {"Authorization": f"Bearer {SHOPPER_TOKEN}"}

        with httpx.Client(base_url=API_URL, timeout=180.0) as client:
            # 1. Merchant task at State A (AR-1002 stock = 3)
            msess = client.post("/sessions", headers=m_headers, json={"profile": "full"}).json()
            t1 = client.post(
                f"/sessions/{msess['id']}/turns",
                headers=m_headers,
                json={"text": "Query listings SQL to report the exact current stock of listing_id AR-1002."},
            )
            assert t1.status_code == 201, t1.text
            t1_body = t1.json()
            t1_id = t1_body["task"]["id"]
            assert "3" in t1_body["result"]["answer"], t1_body

            # 2. Mutate live PG to State B (AR-1002 stock = 17)
            with storage.connection(write=True) as conn:
                Retail._write(conn, "inventory", "AR-1002", "acme-retail", {"stock": 17})

            # 3. Historical Checkpoint Fork on PG -> must observe State A (stock=3), while live PG remains State B (17)
            fork_resp = client.post(
                f"/lab/traces/{t1_id}/fork",
                headers=m_headers,
                json={"profile": "full", "strategy_version": "hist-verify-v1", "mode": "historical_checkpoint"},
            )
            assert fork_resp.status_code == 200, fork_resp.text
            fork_body = fork_resp.json()
            assert fork_body["snapshot_mode"] == "historical_checkpoint_isolated"
            assert fork_body["isolated_sandbox"] is True
            assert fork_body["forked"]["status"] is not None
            fork_tools_json = json.dumps(fork_body.get("fork_tool_results", []), ensure_ascii=False)
            assert "3" in fork_tools_json or "3" in str(fork_body.get("answer", "")), fork_body
            with storage.connection() as conn:
                live_stock = json.loads(
                    conn.execute("SELECT body FROM retail_state WHERE kind='inventory' AND id='AR-1002'").fetchone()["body"]
                )["stock"]
            assert live_stock == 17

            # 4. Offline Replay (zero model calls)
            replay_resp = client.post(f"/lab/traces/{t1_id}/replay", headers=m_headers)
            assert replay_resp.status_code == 200, replay_resp.text

            # 5. SSE event stream readback for merchant session
            sse_resp = client.get(
                f"/sessions/{msess['id']}/events",
                headers={**m_headers, "Accept": "text/event-stream"},
            )
            assert sse_resp.status_code == 200 and "event: turn_started" in sse_resp.text and "event: turn_complete" in sse_resp.text

            # 6. Shopper KB query via pgvector + BM25 RRF
            kb_resp = client.post("/kb/query", headers=s_headers, json={"query": "warranty months", "limit": 3, "mode": "hybrid"})
            assert kb_resp.status_code == 200, kb_resp.text

            # 7. Shopping complex plan turn (compare fitness items <= $50 -> triggers plan_step_completed)
            ssess = client.post("/sessions", headers=s_headers, json={"profile": "full"}).json()
            t2 = client.post(
                f"/sessions/{ssess['id']}/turns",
                headers=s_headers,
                json={"text": "Compare in-stock fitness products under $50."},
            )
            assert t2.status_code == 201, t2.text
            t2_id = t2.json()["task"]["id"]
            t2_trace = client.get(f"/lab/traces/{t2_id}", headers=s_headers).json()
            plan_events = [e for e in t2_trace if e["type"] == "plan_step_completed"]
            assert len(plan_events) >= 1, [e["type"] for e in t2_trace]

        evidence = {
            "passed": True,
            "dsn_redacted": redact_dsn(dsn),
            "historical_fork": {
                "source_task_id": t1_id,
                "state_a_stock": 3,
                "state_b_live_pg_stock": live_stock,
                "snapshot_mode": fork_body["snapshot_mode"],
                "fork_status": fork_body["forked"]["status"],
                "fork_tool_results_count": len(fork_body.get("fork_tool_results", [])),
                "otel_spans_recorded": fork_body["otel_spans_recorded"],
            },
            "offline_replay_status": replay_resp.json()["status"],
            "sse_stream_verified": True,
            "kb_query_status": kb_resp.status_code,
            "t22_live_plan_transitions": [e["payload"] for e in plan_events],
        }
        OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
        OUT_PATH.write_text(json.dumps(evidence, indent=2, ensure_ascii=False) + "\n")
        print(json.dumps(evidence, indent=2, ensure_ascii=False))
        return 0
    finally:
        for p in (api_proc, worker_proc):
            if p.poll() is None:
                p.terminate()
                try:
                    p.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    p.kill()


if __name__ == "__main__":
    raise SystemExit(main())
