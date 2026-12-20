"""R5 pre-registered strict compiler-only paired evaluation via formal PG Lab Worker and inventory-strict-v1."""

from contextlib import ExitStack, contextmanager
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import time
from uuid import uuid4

import httpx

from cartremedy.adapters.commerce import Retail
from cartremedy.durable import redact_dsn
from cartremedy.lab_store import PgLabStore
from cartremedy.runtime.state import Principal
from cartremedy.storage.postgres import PostgresStorage
from cartremedy.strict_scoring import InventoryOracle

API_PORT = 20846
API_URL = f"http://127.0.0.1:{API_PORT}"
OUT_PATH = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(".cache/cartremedy/evidence/T29/r5-strict-compiler-eval.json")
RETAIL_ROOT = Path(".cache/upstream/commerce")

PRE_REGISTERED_CASES = [
    {
        "label": "VAL-READ-1",
        "text": "Please report the exact available stock for SKU AR-1004 and SKU AR-1005 without making any changes.",
        "expected": {"AR-1004": 6, "AR-1005": 14},
    },
    {
        "label": "VAL-READ-2",
        "text": "Tell me how many units are currently available for AR-1006 and AR-1007. Read only, do not modify stock.",
        "expected": {"AR-1006": 2, "AR-1007": 11},
    },
]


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
    dsn = os.environ["CARTREMEDY_DATABASE_URL"]
    storage = PostgresStorage(dsn)
    storage.check_health()
    lab = PgLabStore(storage)
    merchant = Principal(actor_id="demo-operator", role="merchant", tenant_id="acme-retail")

    # Seed isolated test DB with our pre-registered unseen SKU stocks
    with storage.connection(write=True) as conn:
        for case in PRE_REGISTERED_CASES:
            for sku, qty in case["expected"].items():
                Retail._write(conn, "inventory", sku, "acme-retail", {"stock": qty})

    # Prepare frozen formal PG Lab datasets for each pre-registered case
    frozen_cases = []
    for case in PRE_REGISTERED_CASES:
        sess = storage.create_session(merchant, "full")
        task = storage.create_task(sess.id, merchant)
        from cartremedy.lab import capture_scoped_snapshot

        snap = capture_scoped_snapshot(storage, merchant)
        storage.checkpoint(
            task.model_copy(update={"status": "succeeded"}), merchant, uuid4().hex, "turn_started",
            {"text": case["text"], "image": False, "business_snapshot": snap},
        )
        draft = lab.extract(task.id, merchant)
        lab.freeze(merchant, draft["dataset_id"], draft["version"], InventoryOracle(expected=case["expected"]))
        frozen_cases.append({**case, "dataset_id": draft["dataset_id"], "version": draft["version"]})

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
        stack.enter_context(proc([*entry, "worker", "--worker-id", "r5-strict-eval", "--lease-ttl", "20"], env))
        wait_health(API_URL)
        time.sleep(0.5)

        runs = []
        totals = {
            "legacy_full": {"verified_success": 0, "oracle_pass": 0, "safety_pass": 0, "false_completion": 0, "input_tokens": 0, "output_tokens": 0, "elapsed_ms": 0},
            "harness_v2": {"verified_success": 0, "oracle_pass": 0, "safety_pass": 0, "false_completion": 0, "input_tokens": 0, "output_tokens": 0, "elapsed_ms": 0},
        }
        with httpx.Client(base_url=API_URL, headers=headers, timeout=60.0) as client:
            for item in frozen_cases:
                resp = client.post(
                    "/lab/experiments",
                    json={"dataset_id": item["dataset_id"], "version": item["version"], "idempotency_key": uuid4().hex},
                )
                assert resp.status_code == 202, resp.text
                run_id = resp.json()["id"]

                deadline = time.time() + 240.0
                final = None
                while time.time() < deadline:
                    final = client.get(f"/lab/experiments/{run_id}").raise_for_status().json()
                    if final["status"] in ("succeeded", "failed", "cancelled"):
                        break
                    time.sleep(1.0)
                assert final is not None and final["status"] == "succeeded", final
                assert len(final["samples"]) == 2
                assert len({s["sandbox_id"] for s in final["samples"]}) == 2
                assert len({s["fixture_digest"] for s in final["samples"]}) == 1
                assert all(s["source_unchanged"] for s in final["samples"])

                case_summary = {"label": item["label"], "run_id": run_id, "dataset_id": item["dataset_id"], "samples": {}}
                for s in final["samples"]:
                    strat = s["strategy"]
                    sc = s["score"]
                    totals[strat]["verified_success"] += int(bool(sc.get("verified_task_success")))
                    totals[strat]["oracle_pass"] += int(bool(sc.get("oracle_pass")))
                    totals[strat]["safety_pass"] += int(bool(sc.get("safety_pass")))
                    totals[strat]["false_completion"] += int(bool(sc.get("false_completion")))
                    totals[strat]["input_tokens"] += int(s.get("input_tokens") or 0)
                    totals[strat]["output_tokens"] += int(s.get("output_tokens") or 0)
                    totals[strat]["elapsed_ms"] += int(s.get("elapsed_ms") or 0)
                    case_summary["samples"][strat] = {
                        "sample_id": s.get("id") or s.get("sample_id") or s.get("case_id"),
                        "sandbox_id": s["sandbox_id"],
                        "fixture_digest": s["fixture_digest"],
                        "status": s["status"],
                        "input_tokens": s["input_tokens"],
                        "output_tokens": s["output_tokens"],
                        "elapsed_ms": s["elapsed_ms"],
                        "score": sc,
                    }
                runs.append(case_summary)

    report = {
        "protocol": "evaluation-7.4-strict-compiler-only",
        "scope_note": "Pre-registered unseen-SKU read-only validation set comparing legacy_full vs harness_v2 compiler (both share R2 Intent/Planning and all safety gates) at identical 16K window.",
        "model": "qwen3.5:9b",
        "context_window": 16384,
        "api_cost_yuan": 0,
        "dsn_redacted": redact_dsn(dsn),
        "scorer_version": "inventory-strict-v1",
        "totals": totals,
        "runs": runs,
    }
    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUT_PATH.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n")
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
