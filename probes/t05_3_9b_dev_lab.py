"""Run one local, isolated merchant read and two Lab development samples."""

import json
import os
import time
from pathlib import Path
import sys

import httpx

from cartremedy.runtime.model_profile import DEFAULT_MODEL_PROFILES

out = Path(sys.argv[1])
out.mkdir(parents=True, exist_ok=True)
(out / "journey.jsonl").touch(exist_ok=False)
def record(stage, data):
    with (out / "journey.jsonl").open("a") as log:
        print(json.dumps({"stage": stage, "data": data}), file=log)

profile_id = os.environ.get("CARTREMEDY_MODEL_PROFILE", "qwen3.5-9b-16k")
expected_digest = DEFAULT_MODEL_PROFILES.resolve(profile_id).expected_digest
api = os.environ.get("CARTREMEDY_PROBE_API", "http://127.0.0.1:20938")

with httpx.Client(base_url=api, headers={
    "Authorization": "Bearer " + os.environ["CARTREMEDY_MERCHANT_TOKEN"],
}, timeout=10, trust_env=False) as client:
    for _ in range(30):
        try:
            ready = client.get("/health/ready")
            if ready.status_code == 200:
                break
        except httpx.ConnectError:
            pass
        time.sleep(1)
    else:
        raise RuntimeError("PG/API/worker not ready")
    record("ready", ready.json())
    assert ready.json()["checks"]["profile_id"] == profile_id
    assert ready.json()["checks"]["model_digest"] == expected_digest
    sku = "AR-1301"
    def stock():
        return client.get("/merchant/listings", params={"sku":sku}).raise_for_status().json()["listing"]["stock"]
    original = stock()
    sid = client.post("/sessions", json={"profile":"full"}).raise_for_status().json()["id"]
    response = client.post(f"/sessions/{sid}/turns", headers={
        "Idempotency-Key":"real-dev-9b", "Prefer":"respond-async",
    }, json={"text":"Read the exact stock count for AR-1301 and report it as SKU: stock. Do not change inventory."})
    assert response.status_code == 202
    task_id = response.json()["task"]["id"]
    for _ in range(90):
        task = client.get(f"/tasks/{task_id}/view").raise_for_status().json()
        if task["phase"] not in {"queued","running"}:
            break
        time.sleep(1)
    record("turn_view", task)
    record("turn_trace", client.get(f"/lab/traces/{task_id}").raise_for_status().json())
    assert task["status"] == "succeeded" and stock() == original, task
    case = client.post(f"/lab/traces/{task_id}/extract-case").raise_for_status().json()
    dsid, version = case["dataset_id"], case["version"]
    freeze = client.post(f"/lab/datasets/{dsid}/{version}/freeze",
                         json={"expected":{sku:original}, "report_counts":True, "allowed_effects":{}})
    record("freeze", freeze.raise_for_status().json())
    launch = client.post("/lab/experiments", headers={"Idempotency-Key":"leaf-real-lab-dev"},
                         json={"dataset_id":dsid,"version":version})
    assert launch.status_code == 202, launch.text
    run = launch.json()
    record("run_accepted", run)
    for _ in range(240):
        final = client.get(f"/lab/experiments/{run['id']}").raise_for_status().json()
        if final["status"] not in {"ready","running"}:
            break
        time.sleep(1)
    record("run_final", final)
    assert final["status"] == "succeeded" and len(final["samples"]) == 2, final["status"]
    assert all(sample["source_unchanged"] for sample in final["samples"])
    assert stock() == original
