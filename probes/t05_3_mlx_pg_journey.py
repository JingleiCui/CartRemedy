"""Verify one approved 27B restock through an isolated formal stack on macOS."""

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

import httpx

out = Path(sys.argv[1]) / "journey.jsonl"
out.parent.mkdir(parents=True, exist_ok=True)
out.touch(exist_ok=False)
api_url = os.environ.get("CARTREMEDY_PROBE_API", "http://127.0.0.1:20937")
token = os.environ["CARTREMEDY_MERCHANT_TOKEN"]
profile = os.environ.get("CARTREMEDY_MODEL_PROFILE", "qwen3.8-27b-mlx-8k")

def record(stage, data):
    with out.open("a") as f:
        f.write(json.dumps({"stage": stage, "data": data}) + "\n")
    print(stage, flush=True)

def swap_used():
    raw = subprocess.check_output(["sysctl", "-n", "vm.swapusage"], text=True)
    return float(re.search(r"used = ([\d.]+)M", raw)[1])

with httpx.Client(base_url=api_url, headers={"Authorization": f"Bearer {token}"}, timeout=5) as c:
    for _ in range(30):
        try:
            ready = c.get("/health/ready")
            if ready.is_success:
                break
        except httpx.ConnectError:
            pass
        time.sleep(1)
    else:
        raise RuntimeError("Formal API did not become ready")
    record("ready", ready.json())
    assert ready.json()["checks"]["profile_id"] == profile
    def stock():
        r = c.get("/merchant/listings?sku=AR-1301")
        r.raise_for_status()
        return r.json()["listing"]["stock"]
    before = stock()
    record("stock_before", before)
    swap = swap_used()
    pressure_key = "kern.memorystatus_vm_pressure_level"
    if int(subprocess.check_output(["sysctl", "-n", pressure_key], text=True)) != 1:
        raise RuntimeError("resource gate active before submitting model turn")
    sid = c.post("/sessions", json={"profile":"full"}).json()["id"]
    prompt = "Restock SKU AR-1301 by exactly 1 unit. Show me the change for approval before applying it."
    long_window = os.environ.get("CARTREMEDY_PROBE_LONG_WINDOW") == "1"
    if long_window:
        prompt += "\nThe following synthetic reference block carries no additional requests or facts. Ignore it.\n" + "🧩" * 1550
    response = c.post(
        f"/sessions/{sid}/turns",
        headers={"Prefer": "respond-async", "Idempotency-Key": "closure-mlx-restock"},
        json={"text": prompt},
    )
    record("submit", response.json())
    assert response.status_code == 202
    def wait_for(location, pending):
        for attempt in range(140):
            x = c.get(location)
            x.raise_for_status()
            data = x.json()
            if attempt % 5 == 0:
                pressure = subprocess.check_output(["memory_pressure", "-Q"], text=True)
                current = swap_used()
                pressure_level = int(subprocess.check_output(["sysctl", "-n", pressure_key], text=True))
                record("resource", {"pressure": pressure.strip(), "pressure_level": pressure_level,
                                    "swap_mib": current, "delta_mib": current-swap})
                if current - swap > 2048 or pressure_level != 1:
                    raise RuntimeError("resource gate")
            if data["status"] not in pending:
                return data
            time.sleep(2)
        raise TimeoutError(location)
    tid = response.headers["location"].rsplit("/", 1)[1]
    task = wait_for(response.headers["location"], {"created","queued","running"})
    record("task", task)
    trace = c.get(f"/lab/traces/{tid}").raise_for_status().json()
    record("trace", trace)
    if long_window:
        usage = [event["payload"]["input_tokens"] for event in trace if event["type"] == "model_response"]
        assert any(8192 < tokens < 16384 for tokens in usage if tokens is not None), usage
    assert task["status"] == "waiting_approval", task["status"]
    proposal = next(p for p in c.get("/proposals/pending").json()["proposals"] if p["task_id"] == tid)
    record("proposal", proposal)
    assert proposal["proposal"]["arguments"]["items"] == [{"listing_id":"AR-1301","action":"restock","quantity":1}]
    assert stock() == before
    response = c.post(f"/proposals/{proposal['proposal_id']}/approve", headers={"Prefer":"respond-async"}, json={"digest":proposal["digest"]})
    record("approval", response.json())
    response.raise_for_status()
    result = wait_for(response.headers["location"], {"queued","applying"}) if response.status_code == 202 else response.json()
    record("receipt", result)
    after = stock()
    record("stock_after", after)
    assert result["receipt_id"] and after == before + 1
