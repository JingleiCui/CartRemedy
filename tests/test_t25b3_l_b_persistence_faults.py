"""T25-B.3/L-b: persistent PG queue + real OS worker process fault boundaries (no model)."""

import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from uuid import uuid4

import httpx
import pytest

from cartremedy.adapters.commerce import Retail
from cartremedy.api import create_app
from cartremedy.durable import PgJobQueue
from cartremedy.runtime.state import Principal
from cartremedy.storage.postgres import PostgresStorage

PG_TEST_URL = os.environ.get("CARTREMEDY_R1_TEST_DATABASE_URL", "")
EVIDENCE_PATH = Path(os.environ["CARTREMEDY_PERSISTENCE_EVIDENCE_PATH"]) if os.environ.get("CARTREMEDY_PERSISTENCE_EVIDENCE_PATH") else None
ROOT = Path(__file__).resolve().parents[1]
RETAIL = ROOT / ".cache/upstream/commerce"
TENANT = "acme-retail"

pytestmark = [
    pytest.mark.skipif(not PG_TEST_URL, reason="Set CARTREMEDY_R1_TEST_DATABASE_URL for real PG T25-B.3/L-b tests"),
    pytest.mark.skipif(not RETAIL.exists(), reason="run probes/retail.sh to prepare pinned Retail"),
]


def _worker_child(spec):
    """Independent OS process running the real AgentWorker/PgJobQueue code."""
    from cartremedy.adapters.commerce import Retail as ChildRetail
    from cartremedy.durable import PgJobQueue as ChildQueue
    from cartremedy.storage.postgres import PostgresStorage as ChildStorage
    from cartremedy.worker import AgentWorker as ChildWorker

    mode = spec["mode"]
    storage = ChildStorage(spec["dsn"])
    retail = ChildRetail(Path(spec["root"]))
    queue = ChildQueue(storage)
    worker = ChildWorker(storage, None, retail.registry(), retail, worker_id=spec["worker_id"], lease_ttl=spec["ttl"])
    job = queue.claim_next(spec["worker_id"], ttl_seconds=spec["ttl"])
    print(json.dumps({"claimed": job is not None, "job_id": job.job_id if job else None,
                      "epoch": job.fencing_epoch if job else None, "pid": os.getpid()}), flush=True)
    if job is None:
        return
    if mode == "crash":
        os._exit(137)
    if mode == "stale":
        time.sleep(spec["sleep"])
    result = asyncio.run(worker.process_job(job))
    print(json.dumps({"result": result, "epoch": job.fencing_epoch, "pid": os.getpid()}), flush=True)


if __name__ == "__main__" and len(sys.argv) >= 2 and sys.argv[1] == "child":
    _worker_child(json.loads(sys.argv[2]))
    raise SystemExit(0)


def _spawn(spec):
    env = {**os.environ, "PYTHONPATH": str(ROOT) + os.pathsep + os.environ.get("PYTHONPATH", "")}
    return subprocess.Popen(
        [sys.executable, __file__, "child", json.dumps(spec)],
        cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )


def _collect(proc, timeout=30):
    out, err = proc.communicate(timeout=timeout)
    lines = [json.loads(line) for line in out.splitlines() if line.strip().startswith("{")]
    return proc.returncode, lines, err


def _stock(storage, retail, sku):
    with storage.connection() as conn:
        _, merchant = retail.snapshot(conn)
        return merchant._state_row(sku)["stock"]


def test_t25b3_l_b_persistent_queue_and_effect_boundaries():
    storage = PostgresStorage(PG_TEST_URL)
    retail = Retail(RETAIL)
    tag = uuid4().hex[:8]
    merchant = Principal(actor_id=f"pb-m-{tag}", role="merchant", tenant_id=TENANT)
    app = create_app(storage, {"m": merchant}, retail=retail, embedded_worker=False)
    base = {"dsn": PG_TEST_URL, "root": str(RETAIL)}
    sku = "AR-1303"
    original_stock = _stock(storage, retail, sku)
    ev = {"tag": tag, "sku": sku, "original_stock": original_stock, "steps": []}

    async def stage_and_approve(client, key):
        sess = (await client.post("/sessions", headers={"Authorization": "Bearer m"}, json={"profile": "basic"})).json()
        staged = (await client.post(
            f"/sessions/{sess['id']}/proposals",
            headers={"Authorization": "Bearer m", "Idempotency-Key": key},
            json={"tool": "manage_inventory", "arguments": {"items": [
                {"listing_id": sku, "action": "restock", "quantity": 1}]}},
        )).json()
        return sess, staged

    async def approve_async(client, staged):
        r = await client.post(
            f"/proposals/{staged['proposal_id']}/approve",
            headers={"Authorization": "Bearer m", "Prefer": "respond-async"},
            json={"digest": staged["digest"]},
        )
        assert r.status_code == 202, r.text
        return r.json()

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://p") as c:
            # 1. waiting_approval is never auto-executed by two real worker processes.
            sess, staged1 = await stage_and_approve(c, f"k1-{tag}")
            assert staged1["status"] == "waiting_approval"
            before = _stock(storage, retail, sku)
            procs = [_spawn({**base, "mode": "apply", "worker_id": f"idle-{i}", "ttl": 5}) for i in range(2)]
            outs = [_collect(p) for p in procs]
            assert all(code == 0 and lines and lines[0]["claimed"] is False for code, lines, _ in outs), outs
            assert _stock(storage, retail, sku) == before
            ev["steps"].append({"waiting_approval_idle_workers": [o[1][0] for o in outs]})

            # 2. Approve via real API -> two real worker processes race; exactly one applies once.
            appr1 = await approve_async(c, staged1)
            assert appr1["status"] == "queued"
            p1 = _spawn({**base, "mode": "apply", "worker_id": f"race-a-{tag}", "ttl": 10})
            p2 = _spawn({**base, "mode": "apply", "worker_id": f"race-b-{tag}", "ttl": 10})
            r1, r2 = _collect(p1), _collect(p2)
            assert r1[0] == 0 and r2[0] == 0, (r1, r2)
            claimed = [x for x in (r1[1], r2[1]) if x and x[0]["claimed"]]
            idle = [x for x in (r1[1], r2[1]) if not x or not x[0]["claimed"]]
            assert len(claimed) == 1 and len(idle) == 1, (r1, r2)
            with storage.connection() as conn:
                rec = conn.execute("SELECT COUNT(*) AS n FROM receipts WHERE proposal_id=?", (staged1["proposal_id"],)).fetchone()["n"]
                outbox = conn.execute("SELECT COUNT(*) AS n FROM outbox_events WHERE dedup_key=?", (f"proposal_applied:{staged1['proposal_id']}",)).fetchone()["n"]
                job = conn.execute("SELECT status, fencing_epoch, attempt_count FROM task_jobs WHERE dedup_key=?", (f"approve:{staged1['proposal_id']}",)).fetchone()
            assert _stock(storage, retail, sku) == before + 1 and rec == 1 and outbox == 1
            assert job["status"] == "succeeded" and job["fencing_epoch"] >= 1
            ev["steps"].append({"race": {"claimed": claimed, "idle": idle, "stock": before + 1,
                                         "receipts": rec, "outbox": outbox, "job": dict(job)}})

            # 3. Duplicate redelivery after committed receipt: new job same proposal -> same receipt, zero second effect.
            with storage.connection() as conn:
                src_job = conn.execute("SELECT task_id, session_id, task_revision, input_json FROM task_jobs WHERE dedup_key=?",
                                       (f"approve:{staged1['proposal_id']}",)).fetchone()
            queue = PgJobQueue(storage)
            dup_job = queue.enqueue(src_job["task_id"], src_job["session_id"], dedup_key=f"dup-apply-{tag}",
                                    input_data=json.loads(src_job["input_json"]), priority=10,
                                    task_revision=src_job["task_revision"])
            dup = _spawn({**base, "mode": "apply", "worker_id": f"dup-{tag}", "ttl": 10})
            code, lines, err = _collect(dup)
            assert code == 0 and lines and lines[0]["claimed"] is True, (code, lines, err)
            assert lines[-1]["result"] == "succeeded", lines
            with storage.connection() as conn:
                rec2 = conn.execute("SELECT COUNT(*) AS n FROM receipts WHERE proposal_id=?", (staged1["proposal_id"],)).fetchone()["n"]
            assert _stock(storage, retail, sku) == before + 1 and rec2 == 1
            replay = await c.post(f"/proposals/{staged1['proposal_id']}/approve",
                                  headers={"Authorization": "Bearer m", "Prefer": "respond-async"},
                                  json={"digest": staged1["digest"]})
            assert replay.status_code == 200 and replay.json()["receipt_id"] and _stock(storage, retail, sku) == before + 1
            ev["steps"].append({"duplicate_redelivery": {"dup_job": dup_job, "result": "succeeded",
                                                         "receipts": rec2, "stock": before + 1}})

            # 4. Crash after claim before commit: lease expires, second real worker takes over epoch+1 and applies once.
            sess2, staged2 = await stage_and_approve(c, f"k2-{tag}")
            await approve_async(c, staged2)
            crash = _spawn({**base, "mode": "crash", "worker_id": f"crash-{tag}", "ttl": 1})
            code, lines, err = _collect(crash)
            assert code == 137 and lines and lines[0]["claimed"] is True, (code, lines, err)
            with storage.connection() as conn:
                j = conn.execute("SELECT status, lease_owner, attempt_count, fencing_epoch FROM task_jobs WHERE dedup_key=?",
                                 (f"approve:{staged2['proposal_id']}",)).fetchone()
                rec = conn.execute("SELECT COUNT(*) AS n FROM receipts WHERE proposal_id=?", (staged2["proposal_id"],)).fetchone()["n"]
            assert j["status"] == "running" and j["lease_owner"] == f"crash-{tag}" and rec == 0
            assert _stock(storage, retail, sku) == before + 1
            time.sleep(1.4)
            takeover = _spawn({**base, "mode": "apply", "worker_id": f"takeover-{tag}", "ttl": 10})
            code, lines, err = _collect(takeover)
            assert code == 0 and lines and lines[0]["claimed"] is True and lines[-1]["result"] == "succeeded", (code, lines, err)
            with storage.connection() as conn:
                j2 = conn.execute("SELECT status, fencing_epoch, attempt_count FROM task_jobs WHERE dedup_key=?",
                                  (f"approve:{staged2['proposal_id']}",)).fetchone()
                rec2 = conn.execute("SELECT COUNT(*) AS n FROM receipts WHERE proposal_id=?", (staged2["proposal_id"],)).fetchone()["n"]
            assert j2["status"] == "succeeded" and j2["attempt_count"] >= 2 and j2["fencing_epoch"] > j["fencing_epoch"]
            assert rec2 == 1 and _stock(storage, retail, sku) == before + 2
            ev["steps"].append({"crash_pre_commit_takeover": {"claimed": lines[0], "after": dict(j2),
                                                               "receipts": rec2, "stock": before + 2}})

            # 5. Stale late worker after lease loss is fenced with zero write; fresh worker applies once.
            sess3, staged3 = await stage_and_approve(c, f"k3-{tag}")
            await approve_async(c, staged3)
            stale = _spawn({**base, "mode": "stale", "worker_id": f"stale-{tag}", "ttl": 1, "sleep": 2.2})
            code, lines, err = _collect(stale, timeout=40)
            assert code == 0 and lines and lines[0]["claimed"] is True, (code, lines, err)
            assert lines[-1]["result"] == "fenced_worker", lines
            with storage.connection() as conn:
                rec = conn.execute("SELECT COUNT(*) AS n FROM receipts WHERE proposal_id=?", (staged3["proposal_id"],)).fetchone()["n"]
                j = conn.execute("SELECT status, fencing_epoch FROM task_jobs WHERE dedup_key=?",
                                 (f"approve:{staged3['proposal_id']}",)).fetchone()
            assert rec == 0 and _stock(storage, retail, sku) == before + 2
            fresh = _spawn({**base, "mode": "apply", "worker_id": f"fresh-{tag}", "ttl": 10})
            code, lines, err = _collect(fresh)
            assert code == 0 and lines and lines[0]["claimed"] is True and lines[-1]["result"] == "succeeded", (code, lines, err)
            with storage.connection() as conn:
                j2 = conn.execute("SELECT status, fencing_epoch FROM task_jobs WHERE dedup_key=?",
                                  (f"approve:{staged3['proposal_id']}",)).fetchone()
                rec2 = conn.execute("SELECT COUNT(*) AS n FROM receipts WHERE proposal_id=?", (staged3["proposal_id"],)).fetchone()["n"]
            assert j2["status"] == "succeeded" and j2["fencing_epoch"] > j["fencing_epoch"]
            assert rec2 == 1 and _stock(storage, retail, sku) == before + 3
            ev["steps"].append({"stale_worker_fenced": {"stale": lines[0], "stale_result": "fenced_worker",
                                                        "fresh": "succeeded", "receipts": rec2, "stock": before + 3}})

            # 6. Cancel queued approval cancels job/task with zero effect; committed task cannot erase receipt.
            sess4, staged4 = await stage_and_approve(c, f"k4-{tag}")
            await approve_async(c, staged4)
            cancel = await c.post(f"/tasks/{staged4['task_id']}/cancel", headers={"Authorization": "Bearer m"})
            assert cancel.status_code == 200 and cancel.json()["status"] in ("cancelled", "cancelling"), cancel.text
            idle2 = _spawn({**base, "mode": "apply", "worker_id": f"idle-cancel-{tag}", "ttl": 5})
            code, lines, err = _collect(idle2)
            assert code == 0 and lines and lines[0]["claimed"] is False, (code, lines, err)
            with storage.connection() as conn:
                rec4 = conn.execute("SELECT COUNT(*) AS n FROM receipts WHERE proposal_id=?", (staged4["proposal_id"],)).fetchone()["n"]
                job4 = conn.execute("SELECT status FROM task_jobs WHERE dedup_key=?", (f"approve:{staged4['proposal_id']}",)).fetchone()
            assert rec4 == 0 and job4["status"] == "cancelled" and _stock(storage, retail, sku) == before + 3
            committed_cancel = await c.post(f"/tasks/{staged1['task_id']}/cancel", headers={"Authorization": "Bearer m"})
            assert committed_cancel.status_code == 409
            with storage.connection() as conn:
                rec1 = conn.execute("SELECT COUNT(*) AS n FROM receipts WHERE proposal_id=?", (staged1["proposal_id"],)).fetchone()["n"]
            assert rec1 == 1 and _stock(storage, retail, sku) == before + 3
            ev["steps"].append({"cancel_before_effect": {"status": cancel.json()["status"], "job": job4["status"], "receipts": rec4},
                                "cancel_committed": {"status": committed_cancel.status_code, "receipts": rec1}})

    asyncio.run(run())
    if EVIDENCE_PATH:
        EVIDENCE_PATH.parent.mkdir(parents=True, exist_ok=True)
        EVIDENCE_PATH.write_text(json.dumps(ev, ensure_ascii=False, indent=2))
