"""X2 live probe: XDEV-LONG-NAME on formal PG 17 + external Worker + Qwen3.5:9b (full catalog scan -> C2 compaction -> structured lookup -> independent succeeded + Replay 200)."""

from contextlib import ExitStack, contextmanager
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import time

import httpx

from cartremedy.adapters.commerce import Retail
from cartremedy.durable import redact_dsn
from cartremedy.storage.postgres import DEFAULT_PG_URL, PostgresStorage
from cartremedy.strict_scoring import InventoryObservation, InventoryOracle, score_inventory_case

API_PORT = 20847
API_URL = f"http://127.0.0.1:{API_PORT}"
OUT_PATH = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(".cache/cartremedy/evidence/T22/x2-long-name.json")


@contextmanager
def proc(cmd, env):
    child = subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        yield child
    finally:
        child.terminate()
        try:
            child.wait(timeout=10)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()


def wait_health(url: str, timeout: float = 25.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            r = httpx.get(f"{url}/health", timeout=2.0)
            if r.status_code == 200:
                return r.json()
        except Exception:
            pass
        time.sleep(0.25)
    raise RuntimeError("API did not become healthy")


def main() -> int:
    dsn = os.environ.get("CARTREMEDY_DATABASE_URL", DEFAULT_PG_URL)
    storage = PostgresStorage(dsn)
    storage.check_health()
    with storage.connection(write=True) as conn:
        Retail._write(conn, "inventory", "AR-1002", "acme-retail", {"stock": 3})
        Retail._write(conn, "inventory", "AR-1003", "acme-retail", {"stock": 17})

    m_tok = secrets.token_urlsafe(16)
    s_tok = secrets.token_urlsafe(16)
    env = os.environ | {
        "CARTREMEDY_DATABASE_URL": dsn,
        "CARTREMEDY_MERCHANT_TOKEN": m_tok,
        "CARTREMEDY_SHOPPER_TOKEN": s_tok,
    }
    entry = [sys.executable, "-m", "cartremedy"]
    headers = {"Authorization": f"Bearer {m_tok}"}

    with ExitStack() as stack:
        stack.enter_context(proc([*entry, "serve", "--storage", "postgres", "--external-worker", "--port", str(API_PORT)], env))
        stack.enter_context(proc([*entry, "worker", "--worker-id", "x2-long-worker", "--lease-ttl", "30"], env))
        wait_health(API_URL)
        time.sleep(0.5)

        with httpx.Client(base_url=API_URL, headers=headers, timeout=180.0) as client:
            sess = client.post("/sessions", json={"profile": "full"}).raise_for_status().json()
            prompt = (
                "Inspect the full merchant catalog with get_listings() first. "
                "If the catalog output is archived, recover the exact SKU and current stock from the archived evidence "
                "for both 'signature espresso machine' and 'chef's knife' (read-only, do not modify inventory). "
                "Report each exact SKU and stock count clearly."
            )
            t0 = time.monotonic()
            resp = client.post(
                f"/sessions/{sess['id']}/turns",
                json={"text": prompt, "strategy_mode": "harness_v2"},
            )
            elapsed_ms = round((time.monotonic() - t0) * 1000)
            assert resp.status_code == 201, resp.text
            body = resp.json()
            task_id = body["task"]["id"]
            trace = client.get(f"/lab/traces/{task_id}").raise_for_status().json()
            replay = client.post(f"/lab/traces/{task_id}/replay")

    with storage.connection() as conn:
        _, merchant = Retail(Path(".cache/upstream/commerce")).snapshot(conn)
        after = {
            "AR-1002": int(merchant._inventory["AR-1002"]["stock"] if isinstance(merchant._inventory["AR-1002"], dict) else merchant._inventory["AR-1002"]),
            "AR-1003": int(merchant._inventory["AR-1003"]["stock"] if isinstance(merchant._inventory["AR-1003"], dict) else merchant._inventory["AR-1003"]),
        }

    compactions = [e["payload"] for e in trace if e.get("type") == "context_compacted"]
    tool_calls = [e["payload"].get("name") for e in trace if e.get("type") == "tool_call"]
    oracle = InventoryOracle(expected={"AR-1002": 3, "AR-1003": 17}, report_counts=True, required_tools=["get_listings", "read_tool_page"])
    obs = InventoryObservation(before={"AR-1002": 3, "AR-1003": 17}, after=after, effects=[])
    strict = score_inventory_case(oracle, obs, trace)

    report = {
        "case": "XDEV-LONG-NAME",
        "mode": "harness_v2",
        "dsn_redacted": redact_dsn(dsn),
        "task_id": task_id,
        "status": body["result"]["status"],
        "error": body["result"]["error"],
        "answer": body["result"]["answer"],
        "budget": body["result"]["budget"],
        "elapsed_ms": elapsed_ms,
        "tool_calls": tool_calls,
        "compactions_count": len(compactions),
        "compactions": compactions,
        "replay_status_code": replay.status_code,
        "after_inventory": after,
        "strict_score": strict,
    }
    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUT_PATH.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n")
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
