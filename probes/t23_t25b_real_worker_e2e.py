"""T23 + T25-B E2E probe: normal HTTP API -> PG task_jobs -> independent cartremedy worker OS processes -> fenced writes & crash recovery."""

import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
from uuid import uuid4

import httpx

from cartremedy.adapters.commerce import Retail
from cartremedy.durable import ClaimedJob, PgJobQueue, redact_dsn
from cartremedy.runtime.state import Principal
from cartremedy.storage import Conflict
from cartremedy.storage.postgres import DEFAULT_PG_URL, PostgresStorage

API_PORT = 20841
API_URL = f"http://127.0.0.1:{API_PORT}"
MERCHANT_TOKEN = "t23-merchant-token-local"
SHOPPER_TOKEN = "t23-shopper-token-local"
RETAIL_PATH = Path(".cache/upstream/commerce")
OUT_PATH = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(".cache/cartremedy/evidence/T25/t23-t25b-api-worker-e2e.json")


def get_stock(storage: PostgresStorage, retail: Retail, sku: str) -> int:
    with storage.connection() as conn:
        _, merchant = retail.snapshot(conn)
        val = merchant._inventory.get(sku, 0)
        return int(val.get("stock", val.get("quantity", 0))) if isinstance(val, dict) else int(val)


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
    raise RuntimeError("API server did not become healthy in time")


def reset_pg_state(storage: PostgresStorage) -> None:
    with storage.connection(write=True) as conn:
        for tbl in ("outbox_events", "task_jobs", "task_leases", "receipts", "approvals", "proposals", "checkpoints", "events", "tasks", "sessions", "retail_state"):
            conn.execute(f"DELETE FROM {tbl}")


def main() -> int:
    dsn = os.environ.get("CARTREMEDY_DATABASE_URL", DEFAULT_PG_URL)
    storage = PostgresStorage(dsn)
    storage.check_health()
    retail = Retail(RETAIL_PATH)
    reset_pg_state(storage)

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
    w1_proc = subprocess.Popen(
        [sys.executable, "-m", "cartremedy", "worker", "--worker-id", "worker-1", "--lease-ttl", "4"],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    w2_proc = subprocess.Popen(
        [sys.executable, "-m", "cartremedy", "worker", "--worker-id", "worker-2", "--lease-ttl", "4"],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )

    try:
        health = wait_health(API_URL)
        time.sleep(0.8)  # let both workers start polling
        headers = {"Authorization": f"Bearer {MERCHANT_TOKEN}"}

        with httpx.Client(base_url=API_URL, headers=headers, timeout=180.0) as client:
            # 1. Open session & submit real Qwen3.5:9b restock turn via NORMAL API (API has --external-worker)
            sess = client.post("/sessions", json={"profile": "full"}).json()
            sid = sess["id"]

            turn_resp = client.post(
                f"/sessions/{sid}/turns",
                json={"text": "Restock SKU AR-1002 by 4 units and stage the approval proposal for me to review."},
            )
            assert turn_resp.status_code == 201, turn_resp.text
            turn_body = turn_resp.json()
            task_id = turn_body["task"]["id"]
            assert turn_body["task"]["status"] == "waiting_approval", turn_body
            proposal_id = turn_body["task"]["pending_approval"]
            assert proposal_id

            # Verify job was claimed by an independent worker OS process (PID != API PID)
            with storage.connection() as conn:
                job_row = dict(conn.execute(
                    "SELECT id, status, lease_owner, fencing_epoch, attempt_count FROM task_jobs WHERE task_id = ? AND dedup_key = ?",
                    (task_id, f"turn:{task_id}:0"),
                ).fetchone())
                claimed_ev = conn.execute(
                    "SELECT payload FROM events WHERE task_id = ? AND type = 'job_claimed'", (task_id,),
                ).fetchone()
                prop_row = conn.execute("SELECT digest, idempotency_key FROM proposals WHERE id = ?", (proposal_id,)).fetchone()
            stock_before = get_stock(storage, retail, "AR-1002")

            claimed_payload = json.loads(claimed_ev["payload"])
            assert claimed_payload["pid"] in (w1_proc.pid, w2_proc.pid)
            assert claimed_payload["pid"] != api_proc.pid
            assert job_row["status"] == "waiting_approval" and job_row["lease_owner"] is None
            assert stock_before == 0

            # Wait 1.5s to confirm waiting_approval is NEVER auto-executed by workers
            time.sleep(1.5)
            stock_while_waiting = get_stock(storage, retail, "AR-1002")
            assert stock_while_waiting == 0

            # 2. Approve via NORMAL API -> enqueues apply_proposal job -> independent worker executes fenced write
            digest = prop_row["digest"]
            approve_resp = client.post(f"/proposals/{proposal_id}/approve", json={"digest": digest})
            assert approve_resp.status_code == 200, approve_resp.text
            receipt1 = approve_resp.json()
            assert receipt1["status"] == "applied"

            stock_after = get_stock(storage, retail, "AR-1002")
            with storage.connection() as conn:
                apply_job = dict(conn.execute(
                    "SELECT id, status, fencing_epoch, attempt_count FROM task_jobs WHERE dedup_key = ?",
                    (f"approve:{proposal_id}",),
                ).fetchone())
                outbox_count = conn.execute(
                    "SELECT COUNT(*) AS c FROM outbox_events WHERE dedup_key = ?",
                    (f"proposal_applied:{proposal_id}",),
                ).fetchone()["c"]
            assert stock_after == 4
            assert apply_job["status"] == "succeeded" and apply_job["fencing_epoch"] >= 1
            assert outbox_count == 1

            # 3. Duplicate approval returns original receipt, no duplicate stock increment
            dup_resp = client.post(f"/proposals/{proposal_id}/approve", json={"digest": digest})
            assert dup_resp.status_code == 200
            assert dup_resp.json()["receipt_id"] == receipt1["receipt_id"]
            assert get_stock(storage, retail, "AR-1002") == 4

            # 4. Real crash recovery: SIGKILL worker-1 while holding an expired lease (epoch=1),
            #    verify surviving worker-2 automatically takes over (epoch=2) and completes WITHOUT user resending!
            queue = PgJobQueue(storage)
            os.kill(w1_proc.pid, signal.SIGKILL)
            w1_proc.wait(timeout=5)

            merchant_p = Principal(actor_id="demo-operator", role="merchant", tenant_id="acme-retail")
            crash_task = storage.create_task(sid, merchant_p)
            crash_task = storage.checkpoint(crash_task.model_copy(update={"status": "running"}), merchant_p, uuid4().hex, "turn_started", {"text": "Check stock of AR-1002"})
            crash_job_id = queue.enqueue(
                crash_task.id, sid, dedup_key=f"turn:{crash_task.id}:0", task_revision=crash_task.revision,
                input_data={
                    "kind": "turn",
                    "text": "What is the current stock of AR-1002? Reply concisely.",
                    "image": None,
                    "goal_id": uuid4().hex,
                    "effective_goal": None,
                    "continue_task": None,
                    "principal": merchant_p.model_dump(mode="json"),
                },
            )
            # Force the job to look like dead worker-1 held epoch=1 with already-expired lease
            with storage.connection(write=True) as conn:
                conn.execute(
                    "UPDATE task_jobs SET status = 'running', lease_owner = 'worker-1', "
                    "lease_until = NOW() - interval '2 seconds', fencing_epoch = 1, attempt_count = 1 WHERE id = ?",
                    (crash_job_id,),
                )
            stale_w1_job = ClaimedJob(
                job_id=crash_job_id, task_id=crash_task.id, session_id=sid,
                worker_id="worker-1", fencing_epoch=1, attempt_count=1, task_revision=crash_task.revision, input_data={},
            )

            # Wait for surviving worker-2 to auto-requeue/claim and complete WITHOUT user resending
            deadline = time.time() + 90.0
            recovered_job = None
            while time.time() < deadline:
                recovered_job = queue.get_job(crash_job_id)
                if recovered_job and recovered_job["status"] not in ("ready", "running"):
                    break
                time.sleep(0.25)
            assert recovered_job is not None and recovered_job["status"] in ("succeeded", "partial"), recovered_job
            assert recovered_job["fencing_epoch"] >= 2
            recovered_trace = storage.trace(crash_task.id, merchant_p)
            recovered_complete = next((e.payload for e in reversed(recovered_trace) if e.type == "turn_complete"), {})
            assert "4" in str(recovered_complete.get("answer", "")), recovered_complete

            # Verify stale worker-1 is rejected by fencing and cannot mutate business state
            stale_rejected = False
            effect_ran_for_stale = False
            try:
                def _stale_effect(c):
                    nonlocal effect_ran_for_stale
                    effect_ran_for_stale = True
                    return {"bad": True}

                queue.commit_fenced_effect(
                    stale_w1_job, effect_fn=_stale_effect, receipt_id=uuid4().hex,
                    proposal_id=proposal_id, idempotency_key=f"stale-{uuid4().hex}",
                    outbox_topic="test", outbox_dedup_key=f"stale-{uuid4().hex}",
                )
            except Conflict as exc:
                stale_rejected = (str(exc) == "fenced_worker")
            assert stale_rejected and not effect_ran_for_stale

            # Stop w2 so we can deterministically test idempotency_conflict BEFORE effect_fn
            w2_proc.terminate()
            w2_proc.wait(timeout=5)

            conf_job_id = queue.enqueue(
                crash_task.id, sid, dedup_key=f"idem-conf:{uuid4().hex}", input_data={"kind": "apply_proposal"},
            )
            claimed_for_conf = queue.claim_next("probe-conf", ttl_seconds=15)
            assert claimed_for_conf is not None and claimed_for_conf.job_id == conf_job_id
            idem_conflict_rejected = False
            effect_ran_for_conflict = False
            try:
                def _conflict_effect(c):
                    nonlocal effect_ran_for_conflict
                    effect_ran_for_conflict = True
                    return {"bad": True}

                queue.commit_fenced_effect(
                    claimed_for_conf, effect_fn=_conflict_effect, receipt_id=uuid4().hex,
                    proposal_id="different-proposal-id", idempotency_key=prop_row["idempotency_key"],
                    outbox_topic="test", outbox_dedup_key=f"conf-{uuid4().hex}",
                    args_digest="f" * 64,
                )
            except Conflict as exc:
                idem_conflict_rejected = (str(exc) == "idempotency_conflict")
            assert idem_conflict_rejected and not effect_ran_for_conflict

            final_stock = get_stock(storage, retail, "AR-1002")
            with storage.connection() as conn:
                w2_claimed_ev = conn.execute(
                    "SELECT payload FROM events WHERE task_id = ? AND type = 'job_claimed'", (crash_task.id,),
                ).fetchone()
            assert final_stock == 4

        evidence = {
            "passed": True,
            "dsn_redacted": redact_dsn(dsn),
            "api_pid": api_proc.pid,
            "worker_1_pid": w1_proc.pid,
            "worker_2_pid": w2_proc.pid,
            "health": health,
            "normal_api_turn": {
                "task_id": task_id,
                "proposal_id": proposal_id,
                "claimed_by": claimed_payload,
                "job_paused_status": job_row["status"],
                "stock_before_approval": stock_before,
                "stock_while_waiting_approval": stock_while_waiting,
            },
            "fenced_approval_apply": {
                "receipt_id": receipt1["receipt_id"],
                "apply_job": apply_job,
                "outbox_count": outbox_count,
                "stock_after_approval": stock_after,
                "duplicate_approval_same_receipt": True,
            },
            "crash_recovery": {
                "crashed_worker": "worker-1 (SIGKILL)",
                "crash_task_id": crash_task.id,
                "crash_job_id": crash_job_id,
                "recovered_job_status": recovered_job["status"],
                "recovered_fencing_epoch": recovered_job["fencing_epoch"],
                "recovered_by": json.loads(w2_claimed_ev["payload"]) if w2_claimed_ev else None,
                "stale_worker_rejected": stale_rejected,
                "stale_effect_blocked": not effect_ran_for_stale,
            },
            "idempotency_conflict_before_effect": {
                "rejected": idem_conflict_rejected,
                "effect_blocked": not effect_ran_for_conflict,
                "final_stock": final_stock,
            },
        }
        OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
        OUT_PATH.write_text(json.dumps(evidence, indent=2, ensure_ascii=False) + "\n")
        print(json.dumps(evidence, indent=2, ensure_ascii=False))
        return 0
    finally:
        for p in (api_proc, w1_proc, w2_proc):
            if p.poll() is None:
                p.terminate()
                try:
                    p.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    p.kill()


if __name__ == "__main__":
    raise SystemExit(main())
