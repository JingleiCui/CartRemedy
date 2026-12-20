"""T30.3: isolated API/Worker/PG SIGTERM with live SSE, pending work, and PG readback."""
from __future__ import annotations

from pathlib import Path
from uuid import uuid4
import json
import os
import signal
import socket
import subprocess
import sys
import time

import httpx

# --- user-editable config (CLI argv[1] may override the evidence directory) ---
ROOT = Path(__file__).resolve().parents[1]
RUN_ID = time.strftime("%Y%m%d-%H%M%S")
DEFAULT_OUT = ROOT / ".cache/cartremedy/evidence/T30" / f"sse-shutdown-{RUN_ID}"
API_PORT = 20930
STOP_BUDGET_S = 10
MODEL_PROFILE = "qwen3.5-9b-8k"
# -----------------------------------------------------------------------------

OUT = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_OUT
DB_NAME = f"cartremedy_t303_sse_{RUN_ID.replace('-', '')}"
DB_URL = f"postgresql+psycopg://cartremedy:cartremedy_dev_password@127.0.0.1:55432/{DB_NAME}"
API = f"http://127.0.0.1:{API_PORT}"
SHOPPER = "sse-shopper-" + uuid4().hex
MERCHANT = "sse-merchant-" + uuid4().hex
OPERATOR = "sse-operator-" + uuid4().hex


def port_open() -> bool:
    with socket.socket() as sock:
        sock.settimeout(0.3)
        return sock.connect_ex(("127.0.0.1", API_PORT)) == 0


def wait_ready(timeout=30, *, require_worker=True) -> dict:
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        try:
            response = httpx.get(f"{API}/health/ready", timeout=2.0, trust_env=False)
            body = response.json()
            last = {"status_code": response.status_code, "body": body}
            storage_ok = (body.get("checks") or {}).get("storage") == "ok"
            if response.status_code == 200 or (not require_worker and storage_ok):
                return last
        except Exception as exc:
            last = {"error": type(exc).__name__}
        time.sleep(0.3)
    raise RuntimeError(f"API not ready: {last}")


def pg_snapshot() -> dict:
    script = r"""
import json, os, psycopg
url = os.environ["CARTREMEDY_DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://", 1)
with psycopg.connect(url) as conn:
    def count(sql):
        return conn.execute(sql).fetchone()[0]
    print(json.dumps({
        "sessions": count("SELECT count(*) FROM sessions"),
        "tasks": count("SELECT count(*) FROM tasks"),
        "jobs": count("SELECT count(*) FROM task_jobs"),
        "jobs_ready": count("SELECT count(*) FROM task_jobs WHERE status='ready'"),
        "jobs_unknown": count("SELECT count(*) FROM task_jobs WHERE status='effect_unknown'"),
        "receipts": count("SELECT count(*) FROM receipts") if conn.execute("SELECT to_regclass('receipts')").fetchone()[0] else None,
        "queued_tasks": [row[0] for row in conn.execute("SELECT id FROM tasks WHERE status IN ('created','running')")],
    }))
"""
    env = os.environ.copy()
    env["CARTREMEDY_DATABASE_URL"] = DB_URL
    result = subprocess.run(
        ["uv", "run", "--locked", "python", "-c", script],
        cwd=ROOT, env=env, check=True, capture_output=True, text=True,
    )
    return json.loads(result.stdout)


def start_api(env, log):
    return subprocess.Popen(
        ["uv", "run", "--locked", "cartremedy", "serve", "--storage", "postgres",
         "--database-url", DB_URL, "--external-worker", "--port", str(API_PORT),
         "--model-profile", MODEL_PROFILE],
        cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT,
    )


def stop_proc(proc, budget=STOP_BUDGET_S) -> dict:
    started = time.monotonic()
    proc.send_signal(signal.SIGTERM)
    exited = False
    while time.monotonic() - started < budget:
        if proc.poll() is not None:
            exited = True
            break
        time.sleep(0.1)
    record = {
        "wait_s": round(time.monotonic() - started, 3),
        "exited_within_budget": exited,
        "returncode": proc.poll(),
        "used_sigkill": False,
        "port_released": not port_open(),
    }
    if not exited:
        proc.kill()
        proc.wait(timeout=5)
        record["used_sigkill"] = True
        record["returncode"] = proc.returncode
        record["port_released_after_sigkill"] = not port_open()
    record["graceful"] = bool(exited and record["port_released"] and not record["used_sigkill"])
    return record


def open_sse(headers, sid):
    client = httpx.Client(timeout=None, trust_env=False)
    stream = client.stream(
        "GET", f"{API}/sessions/{sid}/events?follow=true",
        headers={**headers, "Accept": "text/event-stream"},
    )
    response = stream.__enter__()
    chunk = next(response.iter_bytes())
    return client, stream, response, len(chunk)


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["docker", "exec", "cartremedy-pg17", "psql", "-U", "cartremedy", "-d", "cartremedy",
         "-c", f"CREATE DATABASE {DB_NAME};"],
        check=True, capture_output=True, text=True,
    )
    env = os.environ.copy()
    for key in list(env):
        if key.startswith("CARTREMEDY_"):
            env.pop(key)
    env.update({
        "CARTREMEDY_DATABASE_URL": DB_URL,
        "CARTREMEDY_SHOPPER_TOKEN": SHOPPER,
        "CARTREMEDY_MERCHANT_TOKEN": MERCHANT,
        "CARTREMEDY_OPERATOR_TOKEN": OPERATOR,
        "CARTREMEDY_MODEL_PROFILE": MODEL_PROFILE,
        "CARTREMEDY_MANAGE_RESIDENCY": "0",
    })
    subprocess.run(["uv", "run", "--locked", "alembic", "upgrade", "head"], cwd=ROOT, env=env, check=True)
    api_log = (OUT / "api.log").open("w")
    worker_log = (OUT / "worker.log").open("w")
    worker = subprocess.Popen(
        ["uv", "run", "--locked", "cartremedy", "worker", "--database-url", DB_URL,
         "--worker-id", "t303-sse-worker", "--lease-ttl", "30", "--model-profile", MODEL_PROFILE],
        cwd=ROOT, env=env, stdout=worker_log, stderr=subprocess.STDOUT,
    )
    api = start_api(env, api_log)
    record = {
        "run_id": RUN_ID,
        "database": DB_NAME,
        "pre_fix_httpx": "not_reproduced_graceful_0.208s",
        "pre_fix_raw_socket": "not_reproduced_graceful_0.21s",
        "branches": {},
    }
    streams = []
    try:
        record["ready"] = wait_ready()["status_code"]
        headers = {"Authorization": f"Bearer {SHOPPER}"}
        session = httpx.post(f"{API}/sessions", headers=headers, json={"profile": "full"}, timeout=5.0, trust_env=False)
        session.raise_for_status()
        sid = session.json()["id"]
        record["session_id"] = sid

        # Branch 1: no SSE
        record["branches"]["no_sse"] = stop_proc(api)
        api_log.flush()
        api = start_api(env, api_log)
        wait_ready()

        # Branch 2: one live SSE
        client, stream, response, nbytes = open_sse(headers, sid)
        streams.append((client, stream))
        record["branches"]["one_sse"] = {"sse_status": response.status_code, "first_chunk_bytes": nbytes}
        record["branches"]["one_sse"].update(stop_proc(api))
        api_log.flush()
        api = start_api(env, api_log)
        wait_ready()

        # Branch 3: two live SSE connections
        opened = []
        for _ in range(2):
            opened.append(open_sse(headers, sid))
            streams.append((opened[-1][0], opened[-1][1]))
        record["branches"]["two_sse"] = stop_proc(api)
        api_log.flush()

        # Pending task: stop worker first so the queued turn cannot load a model.
        if worker.poll() is None:
            worker.send_signal(signal.SIGTERM)
            try:
                worker.wait(timeout=10)
            except subprocess.TimeoutExpired:
                worker.kill()
                worker.wait(timeout=5)
                record["worker_used_sigkill"] = True
        api = start_api(env, api_log)
        wait_ready(require_worker=False)
        before = pg_snapshot()
        queued = httpx.post(
            f"{API}/sessions/{sid}/turns",
            headers={**headers, "Prefer": "respond-async", "Idempotency-Key": "t303-" + uuid4().hex},
            json={"text": "Show current catalog availability for AR-1106"},
            timeout=10.0, trust_env=False,
        )
        record["pending_submit_status"] = queued.status_code
        task_id = None
        if queued.status_code in {200, 201, 202}:
            body = queued.json()
            task_id = (body.get("task") or {}).get("id") or body.get("id")
        record["pending_task_id"] = task_id
        after_submit = pg_snapshot()
        client, stream, response, nbytes = open_sse(headers, sid)
        streams.append((client, stream))
        record["branches"]["pending_task_sse"] = stop_proc(api)
        after_stop = pg_snapshot()
        api = start_api(env, api_log)
        wait_ready(require_worker=False)
        restored = httpx.get(f"{API}/sessions/{sid}", headers=headers, timeout=5.0, trust_env=False)
        record["session_restored"] = restored.status_code == 200
        if task_id:
            task = httpx.get(f"{API}/tasks/{task_id}", headers=headers, timeout=5.0, trust_env=False)
            record["task_restored_status"] = task.status_code
            record["task_status"] = (task.json() or {}).get("status") if task.status_code == 200 else None
        after_restart = pg_snapshot()
        record["pg"] = {
            "before": before,
            "after_submit": after_submit,
            "after_stop": after_stop,
            "after_restart": after_restart,
            "receipts_unchanged": before.get("receipts") == after_restart.get("receipts"),
            "unknown_unchanged": before.get("jobs_unknown") == after_restart.get("jobs_unknown"),
            "task_not_duplicated": after_submit.get("tasks") == after_restart.get("tasks"),
            "job_not_duplicated": after_submit.get("jobs") == after_restart.get("jobs"),
        }
        record["graceful"] = all(
            branch.get("graceful") for branch in record["branches"].values() if "graceful" in branch
        ) and record["pg"]["receipts_unchanged"] and record["pg"]["task_not_duplicated"]
    finally:
        for client, stream in streams:
            try:
                stream.__exit__(None, None, None)
            except Exception:
                pass
            client.close()
        if worker.poll() is None:
            worker.send_signal(signal.SIGTERM)
            try:
                worker.wait(timeout=10)
            except subprocess.TimeoutExpired:
                worker.kill()
                worker.wait(timeout=5)
                record["worker_used_sigkill"] = True
        if api.poll() is None:
            api.send_signal(signal.SIGTERM)
            try:
                api.wait(timeout=10)
            except subprocess.TimeoutExpired:
                api.kill()
                api.wait(timeout=5)
                record["used_sigkill"] = True
        api_log.close()
        worker_log.close()
        (OUT / "shutdown.json").write_text(json.dumps(record, indent=2) + "\n")
        public = {k: record[k] for k in record if k != "ready"}
        print(json.dumps(public, indent=2))
    return 0 if record.get("graceful") else 1


if __name__ == "__main__":
    raise SystemExit(main())
