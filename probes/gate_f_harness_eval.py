"""Historical Gate F smoke comparator and explicit strict inventory scoring entry point."""

import json
import os
from pathlib import Path
import subprocess
import sys
import time

import httpx

from cartremedy.durable import redact_dsn
from cartremedy.lab import LabExperimentStore, score_trajectory
from cartremedy.storage.postgres import DEFAULT_PG_URL, PostgresStorage

API_PORT = 20843
API_URL = f"http://127.0.0.1:{API_PORT}"
MERCHANT_TOKEN = "gatef-merchant-token-local"
SHOPPER_TOKEN = "gatef-shopper-token-local"
OUT_PATH = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(".cache/cartremedy/evidence/T29/harness-v2-comparison.json")

CASES = [
    {
        "case_id": "H-INT-1",
        "role": "merchant",
        "text": "Restock that item now",
        "expect_clarification": True,
        "required_tools": [],
    },
    {
        "case_id": "H-INT-2",
        "role": "shopping",
        "text": "Find in-stock kitchen items under $70 and list their SKU and price.",
        "expect_clarification": False,
        "required_tools": ["find_products"],
    },
    {
        "case_id": "H-CTX-1",
        "role": "merchant",
        "text": "Run a read-only SQL query on listings to count how many products are out of stock (stock = 0).",
        "expect_clarification": False,
        "required_tools": ["analyze_sales"],
    },
    {
        "case_id": "H-PLAN-1",
        "role": "merchant",
        "text": "Check the current stock of AR-1002 and AR-1003 and report both numbers.",
        "expect_clarification": False,
        "required_tools": ["analyze_sales"],
    },
]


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
        [sys.executable, "-m", "cartremedy", "worker", "--worker-id", "gatef-worker-1", "--lease-ttl", "30"],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )

    try:
        wait_health(API_URL)
        time.sleep(0.5)
        samples = []
        totals = {
            "legacy_full": {"passed": 0, "input_tokens": 0, "output_tokens": 0, "elapsed_ms": 0},
            "harness_v2": {"passed": 0, "input_tokens": 0, "output_tokens": 0, "elapsed_ms": 0},
        }

        with httpx.Client(base_url=API_URL, timeout=180.0) as client:
            for case in CASES:
                headers = {"Authorization": f"Bearer {MERCHANT_TOKEN if case['role'] == 'merchant' else SHOPPER_TOKEN}"}
                row = {"case_id": case["case_id"], "role": case["role"]}
                for strat in ("legacy_full", "harness_v2"):
                    sess = client.post("/sessions", headers=headers, json={"profile": "full"}).json()
                    t0 = time.monotonic()
                    resp = client.post(
                        f"/sessions/{sess['id']}/turns",
                        headers=headers,
                        json={"text": case["text"], "strategy_mode": strat},
                    )
                    elapsed_ms = round((time.monotonic() - t0) * 1000)
                    if resp.status_code != 201:
                        api_proc.terminate()
                        out, _ = api_proc.communicate(timeout=5)
                        raise RuntimeError(f"Case {case['case_id']} ({strat}) HTTP {resp.status_code}: {resp.text}\nAPI LOG:\n{out[-2000:]}")
                    body = resp.json()
                    tid = body["task"]["id"]
                    trace = client.get(f"/lab/traces/{tid}", headers=headers).json()
                    insp = client.get(f"/lab/traces/{tid}/inspect", headers=headers).json()
                    if case["expect_clarification"]:
                        passed = body["result"]["status"] == "waiting_user"
                    else:
                        passed = body["result"]["status"] in ("succeeded", "partial") and bool(body["result"]["answer"].strip())
                    scored = score_trajectory(trace, required_tools=case["required_tools"], independent_passed=passed)
                    row[strat] = {
                        "task_id": tid,
                        "status": body["result"]["status"],
                        "passed": passed,
                        "input_tokens": scored["input_tokens"],
                        "output_tokens": scored["output_tokens"],
                        "elapsed_ms": elapsed_ms,
                        "context_manifest_recorded": insp["context_inspector"]["recorded"],
                        "failure_category": scored["failure_category"],
                    }
                    totals[strat]["passed"] += int(passed)
                    totals[strat]["input_tokens"] += scored["input_tokens"]
                    totals[strat]["output_tokens"] += scored["output_tokens"]
                    totals[strat]["elapsed_ms"] += elapsed_ms
                samples.append(row)

        decision = (
            "adopt_harness_v2"
            if totals["harness_v2"]["passed"] >= totals["legacy_full"]["passed"]
            else "keep_legacy_full_default"
        )
        store = LabExperimentStore()
        store.record_experiment(
            experiment_id="gate-f-harness-v2-vs-legacy-16k",
            dataset_id="harness-frozen-v1",
            strategy_a="legacy_full",
            strategy_b="harness_v2",
            samples=samples,
            decision=decision,
        )

        report = {
            "passed": True,
            "model": "qwen3.5:9b",
            "context_window": 16384,
            "api_cost_yuan": 0,
            "dsn_redacted": redact_dsn(dsn),
            "totals": totals,
            "decision": decision,
            "samples": samples,
        }
        OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
        OUT_PATH.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n")
        print(json.dumps(report, indent=2, ensure_ascii=False))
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
    if len(sys.argv) == 3 and sys.argv[1] == "--score-observation":
        from cartremedy.strict_scoring import InventoryObservation, InventoryOracle, score_inventory_case

        document = json.loads(Path(sys.argv[2]).read_text())
        result = score_inventory_case(InventoryOracle.model_validate(document["frozen_oracle"]),
                                      InventoryObservation.model_validate(document["independent_observation"]),
                                      document["trace"])
        print(json.dumps(result, ensure_ascii=False, indent=2))
    elif sys.argv[1:] == ["--legacy-smoke"]:
        raise SystemExit(main())
    else:
        raise SystemExit("Use --score-observation PATH for strict inventory scoring or --legacy-smoke for the historical comparator.")
