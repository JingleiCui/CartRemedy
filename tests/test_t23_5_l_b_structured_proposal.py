"""T23.5/L-b: real PG structured proposal atomic idempotency, invalid rejection and rollback."""

import asyncio
import json
import os
from pathlib import Path
from uuid import uuid4

import httpx
import pytest

from cartremedy.adapters.commerce import Retail
from cartremedy.api import create_app
from cartremedy.governance import Controller
from cartremedy.runtime.state import Principal
from cartremedy.storage.postgres import PostgresStorage

PG_TEST_URL = os.environ.get("CARTREMEDY_R1_TEST_DATABASE_URL", "")
EVIDENCE_PATH = Path(os.environ["CARTREMEDY_L_B_EVIDENCE_PATH"]) if os.environ.get("CARTREMEDY_L_B_EVIDENCE_PATH") else None
ROOT = Path(".cache/upstream/commerce")

pytestmark = [
    pytest.mark.skipif(not PG_TEST_URL, reason="Set CARTREMEDY_R1_TEST_DATABASE_URL for real PG T23.5/L-b tests"),
    pytest.mark.skipif(not ROOT.exists(), reason="run probes/retail.sh to prepare pinned Retail"),
]

TENANT = "acme-retail"


def _counts(storage, tag):
    with storage.connection() as conn:
        task = conn.execute("SELECT COUNT(*) AS n FROM tasks t JOIN sessions s ON s.id=t.session_id WHERE s.actor_id LIKE ?", (f"lb-%-{tag}",)).fetchone()["n"]
        prop = conn.execute("SELECT COUNT(*) AS n FROM proposals p JOIN tasks t ON t.id=p.task_id JOIN sessions s ON s.id=t.session_id WHERE s.actor_id LIKE ?", (f"lb-%-{tag}",)).fetchone()["n"]
        sub = conn.execute("SELECT COUNT(*) AS n FROM turn_submissions WHERE actor_id LIKE ?", (f"lb-%-{tag}",)).fetchone()["n"]
        rec = conn.execute("SELECT COUNT(*) AS n FROM receipts r JOIN proposals p ON p.id=r.proposal_id JOIN tasks t ON t.id=p.task_id JOIN sessions s ON s.id=t.session_id WHERE s.actor_id LIKE ?", (f"lb-%-{tag}",)).fetchone()["n"]
    return {"tasks": task, "proposals": prop, "submissions": sub, "receipts": rec}


def _prep():
    storage = PostgresStorage(PG_TEST_URL)
    retail = Retail(ROOT)
    tag = uuid4().hex[:8]
    principal = Principal(actor_id=f"lb-merchant-{tag}", role="merchant", tenant_id=TENANT)
    app1 = create_app(storage, {"tok": principal}, retail=retail, embedded_worker=False)
    app2 = create_app(storage, {"tok": principal}, retail=retail, embedded_worker=False)
    return storage, retail, tag, principal, app1, app2


def _payload(quantity=4):
    return {"tool": "manage_inventory", "arguments": {"items": [{"listing_id": "AR-1302", "action": "restock", "quantity": quantity}]}}


def test_t23_5_l_b_concurrent_same_key_and_conflict_and_lost_response():
    storage, retail, tag, principal, app1, app2 = _prep()
    evidence = {"tag": tag, "steps": []}

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app1), base_url="http://api1") as c1, \
                   httpx.AsyncClient(transport=httpx.ASGITransport(app=app2), base_url="http://api2") as c2:
            sess = (await c1.post("/sessions", headers={"Authorization": "Bearer tok"}, json={"profile": "basic"})).json()
            sid = sess["id"]
            key = f"stage-key-{tag}"

            async def call(client, payload, k=key):
                return await client.post(
                    f"/sessions/{sid}/proposals",
                    headers={"Authorization": "Bearer tok", "Idempotency-Key": k},
                    json=payload,
                )

            resps = await asyncio.gather(*[call(c1 if i % 2 == 0 else c2, _payload()) for i in range(8)])
            assert all(r.status_code == 201 for r in resps), [r.text for r in resps]
            ids = {r.json()["proposal_id"] for r in resps}
            assert len(ids) == 1, ids
            tids = {r.json()["task_id"] for r in resps}
            assert len(tids) == 1, tids
            first = resps[0].json()
            assert first["status"] == "waiting_approval"
            assert first["proposal"]["preview"]["items"][0]["status"] == "staged"
            c = _counts(storage, tag)
            assert c == {"tasks": 1, "proposals": 1, "submissions": 1, "receipts": 0}, c
            evidence["steps"].append({"concurrent": len(resps), "proposal_id": first["proposal_id"], "digest": first["digest"], "counts": c})

            # same key changed arguments -> 409, no extra rows
            diff = await call(c2, _payload(quantity=9))
            assert diff.status_code == 409, diff.text
            assert _counts(storage, tag) == c

            # lost response readback with same key -> original task/proposal/digest
            replay = await call(c1, _payload())
            assert replay.status_code == 201
            rj = replay.json()
            assert (rj["task_id"], rj["proposal_id"], rj["digest"]) == (first["task_id"], first["proposal_id"], first["digest"])

            lookup = await c2.get(
                f"/sessions/{sid}/submissions/{key}?kind=proposal",
                headers={"Authorization": "Bearer tok"},
            )
            assert lookup.status_code == 200
            assert lookup.json() == {"task_id": first["task_id"], "proposal_id": first["proposal_id"],
                                     "status": "waiting_approval"}
            missing = await c2.get(
                f"/sessions/{sid}/submissions/{key}?kind=turn",
                headers={"Authorization": "Bearer tok"},
            )
            assert missing.status_code == 404

            # invalid payload -> 422 and zero new task/proposal/effect
            bad_key = f"bad-{tag}"
            bad = await call(c1, {"tool": "manage_inventory", "arguments": {"items": [{"listing_id": "AR-1302", "action": "restock", "quantity": 0}]}}, bad_key)
            assert bad.status_code == 422, bad.text
            assert _counts(storage, tag) == c

    asyncio.run(run())
    with storage.connection() as conn:
        row = conn.execute("SELECT t.state FROM tasks t JOIN sessions s ON s.id=t.session_id WHERE s.actor_id=? ORDER BY t.revision DESC LIMIT 1", (principal.actor_id,)).fetchone()
    from cartremedy.runtime.state import TaskState
    ts = TaskState.model_validate_json(row["state"])
    assert ts.status == "waiting_approval" and ts.pending_approval is not None
    evidence["final_status"] = {"status": ts.status, "pending_approval": ts.pending_approval}
    if EVIDENCE_PATH:
        EVIDENCE_PATH.parent.mkdir(parents=True, exist_ok=True)
        EVIDENCE_PATH.write_text(json.dumps(evidence, ensure_ascii=False, indent=2))


def test_t23_5_l_b_rollback_before_commit_leaves_no_orphans(monkeypatch):
    storage, retail, tag, principal, app1, _ = _prep()

    def crash(*args, **kwargs):
        raise RuntimeError("simulated_crash_before_commit")

    monkeypatch.setattr(Controller, "_stage_conn", crash)

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app1, raise_app_exceptions=False), base_url="http://api") as c:
            sess = (await c.post("/sessions", headers={"Authorization": "Bearer tok"}, json={"profile": "basic"})).json()
            r = await c.post(f"/sessions/{sess['id']}/proposals",
                             headers={"Authorization": "Bearer tok", "Idempotency-Key": f"crash-{tag}"},
                             json=_payload())
            assert r.status_code == 500, r.text
        # verify task/proposal/submission all rolled back (only the session remains)
        with storage.connection() as conn:
            assert conn.execute("SELECT COUNT(*) AS n FROM tasks t JOIN sessions s ON s.id=t.session_id WHERE s.actor_id LIKE ?", (f"lb-%-{tag}",)).fetchone()["n"] == 0
            assert conn.execute("SELECT COUNT(*) AS n FROM proposals p JOIN tasks t ON t.id=p.task_id JOIN sessions s ON s.id=t.session_id WHERE s.actor_id LIKE ?", (f"lb-%-{tag}",)).fetchone()["n"] == 0
            assert conn.execute("SELECT COUNT(*) AS n FROM turn_submissions WHERE actor_id LIKE ?", (f"lb-%-{tag}",)).fetchone()["n"] == 0
            assert conn.execute("SELECT COUNT(*) AS n FROM receipts r JOIN proposals p ON p.id=r.proposal_id JOIN tasks t ON t.id=p.task_id JOIN sessions s ON s.id=t.session_id WHERE s.actor_id LIKE ?", (f"lb-%-{tag}",)).fetchone()["n"] == 0

    asyncio.run(run())


def test_actionable_proposal_survives_history_limit():
    _, _, tag, _, app, _ = _prep()
    async def check():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            headers = {"Authorization": "Bearer tok"}
            sid = (await client.post("/sessions", headers=headers, json={"profile": "full"})).json()["id"]
            async def stage(key):
                return (await client.post(f"/sessions/{sid}/proposals",
                    headers=headers | {"Idempotency-Key": key}, json=_payload())).json()
            actionable = await stage(f"open-{tag}")
            history = []
            for index in range(60):
                item = await stage(f"old-{tag}-{index}")
                response = await client.post(f"/proposals/{item['proposal_id']}/reject",
                                             headers=headers, json={"digest": item["digest"]})
                assert response.status_code == 200, response.text
                history.append(item["proposal_id"])
            waiting = await client.get("/proposals/pending?status=actionable&limit=1", headers=headers)
            assert [row["proposal_id"] for row in waiting.json()["proposals"]] == [actionable["proposal_id"]]
            cursor = None
            seen = []
            for _ in range(4):
                params = {"status": "history", "limit": 17}
                if cursor:
                    params["cursor"] = cursor
                page = (await client.get("/proposals/pending", params=params, headers=headers)).json()
                seen += [row["proposal_id"] for row in page["proposals"]]
                cursor = page["next_cursor"]
            assert seen == list(reversed(history)) and cursor is None

    asyncio.run(check())
