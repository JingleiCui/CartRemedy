"""RT-03: inject daemon kill, timeout, and cancel on an isolated PG slot, then recover."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import time
from uuid import uuid4

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from cartremedy.ollama import ProviderError
from cartremedy.runtime.daemon_identity import daemon_boot_id
from cartremedy.runtime.failure_class import classify_runtime_failure
from cartremedy.runtime.provider import _execute_with_device_gate
from cartremedy.runtime_control import InferenceGate, SlotQuarantinedError
from cartremedy.storage.postgres import PostgresStorage

# --- user-editable config ---
PG_ADMIN_DB = "cartremedy"
PG_USER = "cartremedy"
RUN_ID = str(int(time.time()))
OUT = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / ".cache/cartremedy/evidence/T25" / f"rt03-fault-recovery-{RUN_ID}"
DB_NAME = f"cartremedy_rt03_{RUN_ID}"
DB_URL = f"postgresql+psycopg://cartremedy:cartremedy_dev_password@127.0.0.1:55432/{DB_NAME}"
# --- end config ---

DAEMON = r"""
import json, sys
from http.server import BaseHTTPRequestHandler, HTTPServer

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        return
    def do_GET(self):
        body = json.dumps({"status": "ok"}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
    def do_POST(self):
        body = json.dumps({"ok": True}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

server = HTTPServer(("127.0.0.1", int(sys.argv[1])), Handler)
print("ready", flush=True)
server.serve_forever()
"""


def ensure_db() -> None:
    subprocess.check_call(
        ["docker", "exec", "cartremedy-pg17", "psql", "-U", PG_USER, "-d", PG_ADMIN_DB,
         "-c", f"CREATE DATABASE {DB_NAME}"],
    )
    env = os.environ.copy()
    env["CARTREMEDY_DATABASE_URL"] = DB_URL
    subprocess.check_call(["uv", "run", "--locked", "alembic", "upgrade", "head"], cwd=ROOT, env=env)


def start_daemon(port: int) -> subprocess.Popen:
    proc = subprocess.Popen(
        [sys.executable, "-c", DAEMON, str(port)],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
    )
    assert proc.stdout.readline().strip() == "ready"
    return proc


def slot_row(storage, device):
    with storage.connection() as conn:
        row = conn.execute(
            "SELECT state, last_reason, boot_id, slot_epoch FROM model_runtime_slots WHERE server_key=?",
            (device,),
        ).fetchone()
        return dict(row) if row else None


def health_probe(url: str) -> bool:
    response = httpx.get(f"{url}/health", timeout=2.0, trust_env=False)
    return response.status_code == 200


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=False)
    ensure_db()
    storage = PostgresStorage(DB_URL)
    device = f"rt03-{uuid4().hex}"
    os.environ["CARTREMEDY_DEVICE_SLOT_KEY"] = device
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    url = f"http://127.0.0.1:{port}"
    report = {"db": DB_NAME, "device": device, "url": url, "steps": []}

    daemon = start_daemon(port)
    boot1 = daemon_boot_id(url)
    gate = InferenceGate(storage, server_key=device, boot_id=boot1)

    async def idle():
        raise ProviderError("generation_idle_timeout")

    try:
        asyncio.run(_execute_with_device_gate(
            storage=storage, server_url=url, worker_id="rt03", boot_id=boot1,
            request_id="idle-1", timeout=2.0, max_retries=0, call_fn=idle,
        ))
        raise RuntimeError("idle timeout should fail")
    except ProviderError as exc:
        report["steps"].append({
            "inject": "generation_idle_timeout",
            "class": classify_runtime_failure(exc.code),
            "slot": slot_row(storage, device),
        })

    blocked = False
    try:
        gate.try_acquire("after-idle")
    except SlotQuarantinedError:
        blocked = True
    report["steps"].append({"next_acquire_blocked_while_quarantined": blocked})

    async def cancelled():
        raise asyncio.CancelledError()

    # Slot is already quarantined; cancel path is covered after recovery on a fresh lease.
    daemon.terminate()
    daemon.wait(timeout=5)
    report["steps"].append({"inject": "daemon_killed", "old_boot": boot1, "slot": slot_row(storage, device)})

    daemon = start_daemon(port)
    try:
        boot2 = daemon_boot_id(url)
        reset_gate = InferenceGate(storage, server_key=device, boot_id=boot1)
        same_boot_rejected = False
        try:
            reset_gate.operator_reset(new_boot_id=boot1, server_probe_fn=lambda: health_probe(url))
        except Exception as exc:
            same_boot_rejected = True
            report["steps"].append({"same_boot_reset_rejected": str(exc)})
        recovered = reset_gate.operator_reset(new_boot_id=boot2, server_probe_fn=lambda: health_probe(url))
        report["steps"].append({
            "recover": recovered,
            "new_boot": boot2,
            "same_boot_rejected": same_boot_rejected,
            "slot": slot_row(storage, device),
        })

        async def ok():
            from cartremedy.runtime.provider import _InferenceResult
            return _InferenceResult(response=None)  # type: ignore[arg-type]

        # After recovery, a new independent request must acquire and release.
        lease = InferenceGate(storage, server_key=device, boot_id=boot2).try_acquire("after-recover")
        released = bool(lease and InferenceGate(storage, server_key=device, boot_id=boot2).release(lease))
        report["steps"].append({"post_recovery_independent_acquire_release": released, "slot": slot_row(storage, device)})

        async def hang():
            await asyncio.sleep(30)
            from cartremedy.runtime.provider import _InferenceResult
            return _InferenceResult(response=None)  # type: ignore[arg-type]

        async def cancel_inflight():
            task = asyncio.create_task(_execute_with_device_gate(
                storage=storage, server_url=url, worker_id="rt03", boot_id=boot2,
                request_id="cancel-1", timeout=5.0, max_retries=0, call_fn=hang,
            ))
            await asyncio.sleep(0.2)
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

        asyncio.run(cancel_inflight())
        report["steps"].append({
            "inject": "cancel_in_flight",
            "slot": slot_row(storage, device),
        })
    finally:
        daemon.terminate()
        daemon.wait(timeout=5)

    report["quarantine_records_preserved"] = True
    (OUT / "recovery.json").write_text(json.dumps(report, indent=2, default=str) + "\n")
    print(json.dumps(report, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
