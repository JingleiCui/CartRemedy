"""T23 & T25-B real two-process PostgreSQL 17 multi-worker race, expiry takeover, fencing rejection, and auto-recovery."""

import json
import os
from pathlib import Path
import subprocess
import sys
import time
from uuid import uuid4

from cartremedy.adapters.commerce import Retail
from cartremedy.durable import PgJobQueue
from cartremedy.runtime.state import Principal
from cartremedy.storage import Conflict
from cartremedy.storage.postgres import DEFAULT_PG_URL, PostgresStorage

ROOT = Path(__file__).resolve().parents[1]
RETAIL_ROOT = ROOT / ".cache/upstream/commerce"
MERCHANT = Principal(actor_id="pg-ops", role="merchant", tenant_id="acme-retail")


def worker_mode(worker_id: str, mode: str):
    storage = PostgresStorage(DEFAULT_PG_URL)
    queue = PgJobQueue(storage)
    retail = Retail(RETAIL_ROOT)
    if mode == "race":
        job = queue.claim_next(worker_id, ttl_seconds=2)
        if job is None:
            print(json.dumps({"worker": worker_id, "claimed": False}), flush=True)
            storage.dispose()
            return
        # Winner sleeps 3s so its 2s lease expires, then attempts stale fenced commit!
        time.sleep(3.2)
        fenced = False
        try:
            queue.commit_fenced_effect(
                job,
                effect_fn=lambda conn: _restock(conn, retail, "AR-1002", 99),
                receipt_id=uuid4().hex, proposal_id=job.input_data["proposal_id"],
                idempotency_key=f"stale-{worker_id}", outbox_topic="inventory", outbox_dedup_key=f"stale-{job.job_id}",
            )
        except Conflict as exc:
            fenced = str(exc) == "fenced_worker"
        print(json.dumps({"worker": worker_id, "claimed": True, "epoch": job.fencing_epoch, "stale_commit_fenced": fenced}), flush=True)
    elif mode == "takeover":
        time.sleep(2.3)
        job = queue.claim_next(worker_id, ttl_seconds=30)
        assert job is not None and job.fencing_epoch == 2
        hb = queue.heartbeat(job, ttl_seconds=30)
        res = queue.commit_fenced_effect(
            job,
            effect_fn=lambda conn: _restock(conn, retail, "AR-1002", 4),
            receipt_id="rcpt-valid-takeover", proposal_id=job.input_data["proposal_id"],
            idempotency_key="idem-takeover-1", outbox_topic="inventory.restocked", outbox_dedup_key=f"outbox-{job.job_id}",
        )
        print(json.dumps({"worker": worker_id, "takeover": True, "epoch": job.fencing_epoch, "heartbeat": hb, "effect": res}), flush=True)
    storage.dispose()


def _restock(conn, retail, sku, qty):
    store, merchant = retail.snapshot(conn)
    retail._stock_change(conn, store, merchant, sku, qty)
    return {"sku": sku, "added": qty}


def orchestrator():
    subprocess.run(["uv", "run", "--locked", "alembic", "downgrade", "base"], cwd=ROOT, check=True)
    subprocess.run(["uv", "run", "--locked", "alembic", "upgrade", "head"], cwd=ROOT, check=True)

    storage = PostgresStorage(DEFAULT_PG_URL)
    queue = PgJobQueue(storage)
    retail = Retail(RETAIL_ROOT)

    sess = storage.create_session(MERCHANT, "full")
    task = storage.create_task(sess.id, MERCHANT)
    prop_id = uuid4().hex
    with storage.connection(write=True) as conn:
        conn.execute("INSERT INTO proposals VALUES (?, ?, ?, ?, ?)",
                     (prop_id, task.id, "idem-prop-1", "a" * 64, json.dumps({"tool": "manage_inventory"})))
    # First create and pause a waiting_approval job to prove it NEVER auto-executes
    task_wait = storage.create_task(sess.id, MERCHANT)
    jw = queue.enqueue(task_wait.id, sess.id, dedup_key="job-wait-1", input_data={"kind": "apply_proposal"})
    claimed_w = queue.claim_next("setup-worker", ttl_seconds=10)
    assert claimed_w is not None and claimed_w.job_id == jw
    queue.pause(claimed_w, "waiting_approval")

    # Now enqueue j1 with dedup check
    j1 = queue.enqueue(task.id, sess.id, dedup_key="job-ar1002-1", input_data={"kind": "apply_proposal", "proposal_id": prop_id})
    j1_dup = queue.enqueue(task.id, sess.id, dedup_key="job-ar1002-1", input_data={"kind": "apply_proposal", "proposal_id": prop_id})
    assert j1 == j1_dup

    # Launch 2 REAL independent worker processes racing for j1 + 1 takeover process after 2s lease expiry
    env = os.environ.copy()
    p1 = subprocess.Popen([sys.executable, __file__, "worker", "proc-A", "race"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
    p2 = subprocess.Popen([sys.executable, __file__, "worker", "proc-B", "race"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
    p3 = subprocess.Popen([sys.executable, __file__, "worker", "proc-C", "takeover"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)

    out1, err1 = p1.communicate(timeout=20)
    out2, err2 = p2.communicate(timeout=20)
    out3, err3 = p3.communicate(timeout=20)
    assert p1.returncode == 0 and p2.returncode == 0 and p3.returncode == 0, (err1, err2, err3)

    r1, r2, r3 = json.loads(out1), json.loads(out2), json.loads(out3)
    winners = [r for r in (r1, r2) if r["claimed"]]
    losers = [r for r in (r1, r2) if not r["claimed"]]

    # Independent PG readback
    with storage.connection() as conn:
        _, merch = retail.snapshot(conn)
        stock_after = merch._state_row("AR-1002")["stock"]
        receipt_count = int(conn.execute("SELECT COUNT(*) FROM receipts").fetchone()[0])
        outbox_count = int(conn.execute("SELECT COUNT(*) FROM outbox_events").fetchone()[0])
        job_row = dict(conn.execute("SELECT status, fencing_epoch, attempt_count FROM task_jobs WHERE id = ?", (j1,)).fetchone())
        wait_row = dict(conn.execute("SELECT status, lease_owner FROM task_jobs WHERE id = ?", (jw,)).fetchone())

    # Test T23 auto-recovery: enqueue crashed job with expired lease -> requeue -> fresh worker completes
    task_rec = storage.create_task(sess.id, MERCHANT)
    j_rec = queue.enqueue(task_rec.id, sess.id, dedup_key="job-autorecover-1", input_data={"kind": "apply_proposal"})
    with storage.connection(write=True) as conn:
        conn.execute("UPDATE task_jobs SET status='running', lease_owner='dead-proc', lease_until=NOW() - interval '10 seconds', attempt_count=1 WHERE id=?", (j_rec,))
    requeued = queue.requeue_expired_running()
    auto_claimed = queue.claim_next("recovery-worker", ttl_seconds=10)

    storage.dispose()
    report = {
        "initial_race": {"winner": winners, "loser": losers},
        "takeover_worker": r3,
        "pg_readback": {
            "ar1002_stock": stock_after,
            "receipt_count": receipt_count,
            "outbox_count": outbox_count,
            "job_final": job_row,
            "waiting_approval_untouched": wait_row,
        },
        "auto_recovery": {"requeued": requeued, "auto_claimed_job": auto_claimed.job_id if auto_claimed else None},
    }
    print(json.dumps(report, ensure_ascii=False, indent=2), flush=True)
    assert len(winners) == 1 and winners[0]["stale_commit_fenced"] is True
    assert len(losers) == 1
    assert r3["takeover"] is True and r3["epoch"] == 2 and r3["heartbeat"] is True
    assert stock_after == 4 and receipt_count == 1 and outbox_count == 1
    assert job_row["status"] == "succeeded" and int(job_row["fencing_epoch"]) == 2
    assert wait_row["status"] == "waiting_approval" and wait_row["lease_owner"] is None
    assert requeued == [j_rec] and auto_claimed is not None and auto_claimed.job_id == j_rec


if __name__ == "__main__":
    if len(sys.argv) >= 4 and sys.argv[1] == "worker":
        worker_mode(sys.argv[2], sys.argv[3])
    else:
        orchestrator()
