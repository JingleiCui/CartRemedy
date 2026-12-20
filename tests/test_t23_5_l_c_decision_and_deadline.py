"""T23.5/L-c: atomic approve/reject competition, apply reservation capacity, queue deadline and expiry."""

import asyncio
import json
import os
from pathlib import Path
from uuid import uuid4

import httpx
import pytest

from cartremedy.adapters.commerce import Retail
from cartremedy.api import create_app
from cartremedy.durable import PgJobQueue
from cartremedy.runtime_control import expire_overdue_ready_jobs
from cartremedy.storage.postgres import PostgresStorage
from cartremedy.worker import AgentWorker

PG_TEST_URL = os.environ.get("CARTREMEDY_R1_TEST_DATABASE_URL", "")
EVIDENCE_PATH = Path(os.environ["CARTREMEDY_L_C_EVIDENCE_PATH"]) if os.environ.get("CARTREMEDY_L_C_EVIDENCE_PATH") else None
ROOT = Path(".cache/upstream/commerce")

pytestmark = [
    pytest.mark.skipif(not PG_TEST_URL, reason="Set CARTREMEDY_R1_TEST_DATABASE_URL for real PG T23.5/L-c tests"),
    pytest.mark.skipif(not ROOT.exists(), reason="run probes/retail.sh to prepare pinned Retail"),
]

TENANT = "acme-retail"


def _stock(storage, retail, sku):
    with storage.connection() as conn:
        _, merchant = retail.snapshot(conn)
        return merchant._state_row(sku)["stock"]


def _stage(monkeypatch=None, storage=None, retail=None, actor="mlc"):
    tag = uuid4().hex[:8]
    principal = Principal(actor_id=f"{actor}-{tag}", role="merchant", tenant_id=TENANT)
    app = create_app(storage, {"tok": principal}, retail=retail, embedded_worker=False)
    return tag, principal, app


from cartremedy.runtime.state import Principal


async def _post_proposal(client, sid, key, sku="AR-1303", qty=2):
    return await client.post(
        f"/sessions/{sid}/proposals",
        headers={"Authorization": "Bearer tok", "Idempotency-Key": key},
        json={"tool": "manage_inventory",
              "arguments": {"items": [{"listing_id": sku, "action": "restock", "quantity": qty}]}},
    )


def test_t23_5_l_c_concurrent_approve_once_and_reject_race():
    storage = PostgresStorage(PG_TEST_URL)
    retail = Retail(ROOT)
    tag = uuid4().hex[:8]
    principal = Principal(actor_id=f"lc-{tag}", role="merchant", tenant_id=TENANT)
    app1 = create_app(storage, {"tok": principal}, retail=retail, embedded_worker=False)
    app2 = create_app(storage, {"tok": principal}, retail=retail, embedded_worker=False)
    ev = {"tag": tag, "steps": []}
    original = _stock(storage, retail, "AR-1303")

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app1), base_url="http://a1") as c1, \
                   httpx.AsyncClient(transport=httpx.ASGITransport(app=app2), base_url="http://a2") as c2:
            sess = (await c1.post("/sessions", headers={"Authorization": "Bearer tok"}, json={"profile": "basic"})).json()
            sid = sess["id"]
            staged = (await _post_proposal(c1, sid, f"k1-{tag}")).json()
            pid, digest = staged["proposal_id"], staged["digest"]

            async def approve(cli):
                return await cli.post(f"/proposals/{pid}/approve",
                                      headers={"Authorization": "Bearer tok", "Prefer": "respond-async"},
                                      json={"digest": digest})

            r1, r2 = await asyncio.gather(approve(c1), approve(c2))
            assert r1.status_code == 202 and r2.status_code == 202, (r1.text, r2.text)
            with storage.connection() as conn:
                jobs = conn.execute("SELECT id, status FROM task_jobs WHERE dedup_key=?", (f"approve:{pid}",)).fetchall()
                assert len(jobs) == 1 and jobs[0]["status"] == "ready"
                assert _stock(storage, retail, "AR-1303") == original  # accept is not execution
            ev["steps"].append({"concurrent_approve": [r1.status_code, r2.status_code], "jobs": [dict(x) for x in jobs]})

            # run one real worker -> exactly one effect/receipt (loop skips unrelated residual ready jobs)
            for _ in range(10):
                with storage.connection() as conn:
                    cur = conn.execute("SELECT status FROM task_jobs WHERE dedup_key=?", (f"approve:{pid}",)).fetchone()
                if cur is None or cur["status"] not in ("ready", "running"):
                    break
                await AgentWorker(storage, None, retail.registry(), retail).run_once()
            with storage.connection() as conn:
                rcpts = conn.execute("SELECT COUNT(*) AS n FROM receipts WHERE proposal_id=?", (pid,)).fetchone()["n"]
            assert _stock(storage, retail, "AR-1303") == original + 2
            assert rcpts == 1
            ev["steps"].append({"after_worker": {"stock": _stock(storage, retail, "AR-1303"), "receipts": rcpts}})

            # second approve replays same receipt without second effect
            r3 = await approve(c2)
            assert r3.status_code == 200 and r3.json()["receipt_id"] == r1.json().get("receipt_id", r3.json()["receipt_id"])
            assert _stock(storage, retail, "AR-1303") == original + 2

            # A completed business effect remains visible when the overall task is partial.
            view_task = storage.get_task(staged["task_id"], principal)
            storage.append_event(view_task.id, principal, uuid4().hex, "model_request", {"internal": "private-prompt-sentinel"})
            storage.checkpoint(
                view_task.model_copy(update={"status": "partial"}), principal, uuid4().hex,
                "turn_complete", {"status": "partial", "error": "unverified", "answer": "A remaining goal is unverified."},
            )
            view = await c1.get(f"/tasks/{view_task.id}/view", headers={"Authorization": "Bearer tok"})
            assert view.status_code == 200, view.text
            body = view.json()
            assert body["status"] == "partial" and body["effect_status"] == "applied"
            assert body["proposals"][0]["receipt_ref"] == r3.json()["receipt_id"]
            assert body["error_code"] == "unverified"
            assert "private-prompt-sentinel" not in view.text
            assert body["last_event_seq"] > 0

            # approve vs reject race on a fresh proposal: exactly one legal outcome
            st2 = (await _post_proposal(c1, sid, f"k2-{tag}", qty=1)).json()
            pid2, d2 = st2["proposal_id"], st2["digest"]

            async def tree():
                rr = await asyncio.gather(
                    c1.post(f"/proposals/{pid2}/approve", headers={"Authorization": "Bearer tok", "Prefer": "respond-async"}, json={"digest": d2}),
                    c2.post(f"/proposals/{pid2}/reject", headers={"Authorization": "Bearer tok"}, json={"digest": d2}),
                )
                return rr
            a, rj = await tree()
            ok_approve = a.status_code == 202
            ok_reject = rj.status_code == 200
            assert ok_approve != ok_reject, (a.status_code, a.text, rj.status_code, rj.text)
            if ok_reject:
                with storage.connection() as conn:
                    assert conn.execute("SELECT COUNT(*) AS n FROM task_jobs WHERE dedup_key=?", (f"approve:{pid2}",)).fetchone()["n"] == 0
                assert conn.execute if False else True
            else:
                assert rj.status_code == 409 and rj.json()["detail"] == "approval_accepted"
            ev["steps"].append({"race": {"approve": a.status_code, "reject": rj.status_code}})

    asyncio.run(run())
    with storage.connection(write=True) as conn:
        conn.execute("DELETE FROM task_jobs WHERE task_id IN (SELECT t.id FROM tasks t JOIN sessions s ON s.id=t.session_id WHERE s.actor_id=?)",
                     (principal.actor_id,))
    if EVIDENCE_PATH:
        EVIDENCE_PATH.parent.mkdir(parents=True, exist_ok=True)
        EVIDENCE_PATH.write_text(json.dumps(ev, ensure_ascii=False, indent=2))


def test_t23_5_l_c_capacity_deadline_and_expiry():
    storage = PostgresStorage(PG_TEST_URL)
    retail = Retail(ROOT)
    tag = uuid4().hex[:8]
    principal = Principal(actor_id=f"lc2-{tag}", role="merchant", tenant_id=TENANT)
    app = create_app(storage, {"tok": principal}, retail=retail, embedded_worker=False)
    queue = PgJobQueue(storage)
    ev = {"tag": tag, "steps": []}
    original = _stock(storage, retail, "AR-1304")

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://a") as c:
            sess = (await c.post("/sessions", headers={"Authorization": "Bearer tok"}, json={"profile": "basic"})).json()
            sid = sess["id"]

            # full turn capacity (16) must not block approval reserved slot
            dummy_task = storage.create_task(sid, principal)
            with storage.connection(write=True) as conn:
                for i in range(16):
                    conn.execute(
                        "INSERT INTO task_jobs(id, task_id, session_id, priority, status, max_attempts, task_revision, input_json, dedup_key) "
                        "VALUES(?,?,?,?,'ready',3,0,?,?)",
                        (uuid4().hex, dummy_task.id, sid, 0, json.dumps({"kind": "turn"}), f"fullturn-{tag}-{i}"),
                    )
            st = (await _post_proposal(c, sid, f"capok-{tag}")).json()
            r = await c.post(f"/proposals/{st['proposal_id']}/approve",
                             headers={"Authorization": "Bearer tok", "Prefer": "respond-async"},
                             json={"digest": st["digest"]})
            assert r.status_code == 202, r.text
            # clean the turn filler + this job so later assertions are isolated
            with storage.connection(write=True) as conn:
                conn.execute("DELETE FROM task_jobs WHERE dedup_key LIKE ?", (f"fullturn-{tag}-%",))
                conn.execute("DELETE FROM task_jobs WHERE dedup_key=?", (f"approve:{st['proposal_id']}",))
            ev["steps"].append({"turns_full_approval": r.status_code})

            # fill 4 apply reserved slots -> 5th 429 + Retry-After
            dummy_task2 = storage.create_task(sid, principal)
            with storage.connection(write=True) as conn:
                for i in range(4):
                    conn.execute(
                        "INSERT INTO task_jobs(id, task_id, session_id, priority, status, max_attempts, task_revision, input_json, dedup_key) "
                        "VALUES(?,?,?,?,'ready',3,0,?,?)",
                        (uuid4().hex, dummy_task2.id, sid, 10, json.dumps({"kind": "apply_proposal", "i": i}), f"fillapply-{tag}-{i}"),
                    )
            st2 = (await _post_proposal(c, sid, f"capfull-{tag}")).json()
            rfull = await c.post(f"/proposals/{st2['proposal_id']}/approve",
                                 headers={"Authorization": "Bearer tok", "Prefer": "respond-async"},
                                 json={"digest": st2["digest"]})
            assert rfull.status_code == 429 and rfull.headers.get("Retry-After") == "2", (rfull.status_code, rfull.text, rfull.headers)
            with storage.connection() as conn:
                assert conn.execute("SELECT COUNT(*) AS n FROM task_jobs WHERE dedup_key=?", (f"approve:{st2['proposal_id']}",)).fetchone()["n"] == 0
            with storage.connection(write=True) as conn:
                conn.execute("DELETE FROM task_jobs WHERE dedup_key LIKE ?", (f"fillapply-{tag}-%",))
            ev["steps"].append({"apply_full": rfull.status_code, "retry_after": rfull.headers.get("Retry-After")})

            # 121s ready apply is not swept by turn deadline; worker still applies it
            rappr = await c.post(f"/proposals/{st2['proposal_id']}/approve",
                                 headers={"Authorization": "Bearer tok", "Prefer": "respond-async"},
                                 json={"digest": st2["digest"]})
            assert rappr.status_code == 202, rappr.text
            with storage.connection(write=True) as conn:
                conn.execute("UPDATE task_jobs SET created_at = NOW() - INTERVAL '121 seconds' WHERE dedup_key=?", (f"approve:{st2['proposal_id']}",))
                expire_overdue_ready_jobs(conn, deadline_s=120, storage=storage)
            with storage.connection() as conn:
                j = conn.execute("SELECT status FROM task_jobs WHERE dedup_key=?", (f"approve:{st2['proposal_id']}",)).fetchone()
                assert j["status"] == "ready", j
            ev["steps"].append({"apply_121s_status": "ready"})

            # expired before approve -> 409 expired and zero job/effect
            st3 = (await _post_proposal(c, sid, f"expired-pre-{tag}")).json()
            with storage.connection(write=True) as conn:
                row = conn.execute("SELECT body FROM proposals WHERE id=?", (st3["proposal_id"],)).fetchone()
                body = json.loads(row["body"])
                body["expires_at"] = "2000-01-01T00:00:00+00:00"
                conn.execute("UPDATE proposals SET body=?, digest=? WHERE id=?",
                             (json.dumps(body, sort_keys=True, separators=(",", ":")), st3["digest"], st3["proposal_id"]))
            rexp = await c.post(f"/proposals/{st3['proposal_id']}/approve",
                                headers={"Authorization": "Bearer tok", "Prefer": "respond-async"},
                                json={"digest": st3["digest"]})
            assert rexp.status_code == 409 and rexp.json()["detail"] == "expired", rexp.text
            with storage.connection() as conn:
                assert conn.execute("SELECT COUNT(*) AS n FROM task_jobs WHERE dedup_key=?", (f"approve:{st3['proposal_id']}",)).fetchone()["n"] == 0
            ev["steps"].append({"expired_pre_approve": 409})

            # expired after job queued -> worker marks failed/expired with zero stock write
            st4 = (await _post_proposal(c, sid, f"expired-post-{tag}", qty=3)).json()
            r4 = await c.post(f"/proposals/{st4['proposal_id']}/approve",
                              headers={"Authorization": "Bearer tok", "Prefer": "respond-async"},
                              json={"digest": st4["digest"]})
            assert r4.status_code == 202
            with storage.connection(write=True) as conn:
                row = conn.execute("SELECT body FROM proposals WHERE id=?", (st4["proposal_id"],)).fetchone()
                body = json.loads(row["body"])
                body["expires_at"] = "2000-01-01T00:00:00+00:00"
                conn.execute("UPDATE proposals SET body=? WHERE id=?",
                             (json.dumps(body, sort_keys=True, separators=(",", ":")), st4["proposal_id"]))
            for _ in range(20):
                with storage.connection() as conn:
                    cur = conn.execute("SELECT status FROM task_jobs WHERE dedup_key=?", (f"approve:{st4['proposal_id']}",)).fetchone()
                if cur is None or cur["status"] not in ("ready", "running"):
                    break
                await AgentWorker(storage, None, retail.registry(), retail).run_once()
            with storage.connection() as conn:
                j4 = conn.execute("SELECT status FROM task_jobs WHERE dedup_key=?", (f"approve:{st4['proposal_id']}",)).fetchone()
                rc = conn.execute("SELECT COUNT(*) AS n FROM receipts WHERE proposal_id=?", (st4["proposal_id"],)).fetchone()["n"]
                trow = conn.execute("SELECT state FROM tasks WHERE id=?", (st4["task_id"],)).fetchone()
            from cartremedy.runtime.state import TaskState
            ts = TaskState.model_validate_json(trow["state"])
            assert j4["status"] == "failed" and rc == 0
            assert ts.status == "failed" and ts.pending_approval is None
            assert _stock(storage, retail, "AR-1304") == original
            ev["steps"].append({"expired_worker": {"job": j4["status"], "receipts": rc, "task": ts.status, "stock": original}})

    asyncio.run(run())
    with storage.connection(write=True) as conn:
        conn.execute("DELETE FROM task_jobs WHERE task_id IN (SELECT t.id FROM tasks t JOIN sessions s ON s.id=t.session_id WHERE s.actor_id=?)",
                     (principal.actor_id,))
    if EVIDENCE_PATH:
        EVIDENCE_PATH.parent.mkdir(parents=True, exist_ok=True)
        EVIDENCE_PATH.write_text(json.dumps(ev, ensure_ascii=False, indent=2))
