"""T12.3/L-b: host structured mixed batch rejects atomically with row preview; valid resubmit applies once."""

import asyncio
import os
from pathlib import Path
from uuid import uuid4

import httpx
import pytest

from cartremedy.adapters.commerce import Retail
from cartremedy.api import create_app
from cartremedy.runtime.state import Principal
from cartremedy.storage.postgres import PostgresStorage
from cartremedy.worker import AgentWorker

PG_TEST_URL = os.environ.get("CARTREMEDY_R1_TEST_DATABASE_URL", "")
EVIDENCE_PATH = Path(os.environ["CARTREMEDY_BATCH_EVIDENCE_PATH"]) if os.environ.get("CARTREMEDY_BATCH_EVIDENCE_PATH") else None
ROOT = Path(".cache/upstream/commerce")
pytestmark = [
    pytest.mark.skipif(not PG_TEST_URL, reason="Set CARTREMEDY_R1_TEST_DATABASE_URL for real PG T12.3/L-b test"),
    pytest.mark.skipif(not ROOT.exists(), reason="run probes/retail.sh to prepare pinned Retail"),
]


def _stock(storage, retail, sku):
    with storage.connection() as conn:
        return retail.snapshot(conn)[1]._state_row(sku)["stock"]


def test_mixed_structured_batch_rejected_without_orphans_then_valid_applies():
    storage = PostgresStorage(PG_TEST_URL)
    retail = Retail(ROOT)
    tag = uuid4().hex[:8]
    principal = Principal(actor_id=f"batch-m-{tag}", role="merchant", tenant_id="acme-retail")
    app = create_app(storage, {"m": principal}, retail=retail, embedded_worker=False)
    sku = "AR-1303"
    before = _stock(storage, retail, sku)
    ev = {"tag": tag, "sku": sku, "before": before}

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://b") as c:
            sess = (await c.post("/sessions", headers={"Authorization": "Bearer m"}, json={"profile": "basic"})).json()
            mixed = {"tool": "manage_inventory", "arguments": {"items": [
                {"listing_id": sku, "action": "restock", "quantity": 2},
                {"listing_id": "MISSING-SKU", "action": "restock", "quantity": 3},
            ]}}
            headers = {"Authorization": "Bearer m", "Idempotency-Key": f"mixed-{tag}"}
            r = await c.post(f"/sessions/{sess['id']}/proposals", headers=headers, json=mixed)
            assert r.status_code == 409, r.text
            detail = r.json()["detail"]
            assert detail["error"] == "invalid_batch"
            items = detail["preview"]["items"]
            assert [i["status"] for i in items] == ["staged", "rejected"]
            assert items[0]["change"]["items"][0]["target"] == sku
            assert items[0]["change"]["items"][0]["after"] == before + 2
            with storage.connection() as conn:
                counts = {
                    "tasks": conn.execute("SELECT COUNT(*) AS n FROM tasks t JOIN sessions s ON s.id=t.session_id WHERE s.actor_id=?", (principal.actor_id,)).fetchone()["n"],
                    "proposals": conn.execute("SELECT COUNT(*) AS n FROM proposals p JOIN tasks t ON t.id=p.task_id JOIN sessions s ON s.id=t.session_id WHERE s.actor_id=?", (principal.actor_id,)).fetchone()["n"],
                    "submissions": conn.execute("SELECT COUNT(*) AS n FROM turn_submissions WHERE actor_id=?", (principal.actor_id,)).fetchone()["n"],
                }
            assert counts == {"tasks": 0, "proposals": 0, "submissions": 0}, counts
            assert _stock(storage, retail, sku) == before
            ev["mixed_rejected"] = {"status": r.status_code, "preview_statuses": [i["status"] for i in items], "counts": counts}

            valid = {"tool": "manage_inventory", "arguments": {"items": [
                {"listing_id": sku, "action": "restock", "quantity": 2},
            ]}}
            ok = await c.post(f"/sessions/{sess['id']}/proposals",
                              headers={"Authorization": "Bearer m", "Idempotency-Key": f"valid-{tag}"}, json=valid)
            assert ok.status_code == 201, ok.text
            staged = ok.json()
            assert staged["status"] == "waiting_approval"
            appr = await c.post(f"/proposals/{staged['proposal_id']}/approve",
                                headers={"Authorization": "Bearer m", "Prefer": "respond-async"},
                                json={"digest": staged["digest"]})
            assert appr.status_code == 202, appr.text
            await AgentWorker(storage, None, retail.registry(), retail).run_once()
            with storage.connection() as conn:
                rcpt = conn.execute("SELECT result FROM receipts WHERE proposal_id=?", (staged["proposal_id"],)).fetchone()
                proposals = conn.execute("SELECT COUNT(*) AS n FROM proposals p JOIN tasks t ON t.id=p.task_id JOIN sessions s ON s.id=t.session_id WHERE s.actor_id=?", (principal.actor_id,)).fetchone()["n"]
            assert rcpt is not None and proposals == 1
            import json
            result = json.loads(rcpt["result"])
            body_items = result["data"]["items"]
            assert len(body_items) == 1 and body_items[0]["status"] == "applied"
            assert body_items[0]["change"]["items"][0]["before"] == before
            assert body_items[0]["change"]["items"][0]["after"] == before + 2
            assert _stock(storage, retail, sku) == before + 2
            ev["valid_applied"] = {"receipt_id": result["receipt_id"], "before": before, "after": before + 2, "proposals": proposals}

            async def submit(items, key):
                reply = await c.post(f"/sessions/{sess['id']}/proposals", headers={
                    **headers, "Idempotency-Key": key,
                }, json={"tool": "manage_inventory", "arguments": {"items": items}})
                assert reply.status_code == 201, reply.text
                return reply.json()

            async def apply(proposal):
                pid = proposal["proposal_id"]
                response = await c.post(f"/proposals/{pid}/approve", headers={
                    "Authorization": "Bearer m", "Prefer": "respond-async",
                }, json={"digest": proposal["digest"]})
                assert response.status_code == 202, response.text
                await AgentWorker(storage, None, retail.registry(), retail).run_once()
                response = await c.get(f"/proposals/{pid}/application", headers={"Authorization": "Bearer m"})
                return response.raise_for_status().json()

            other = "AR-1304"
            other_before = _stock(storage, retail, other)
            change = {"listing_id": sku, "action": "restock", "quantity": 1}
            stale = await submit([change, {**change, "listing_id": other}], f"stale-{tag}")
            intervening = await submit([change], f"intervening-{tag}")
            assert (await apply(intervening))["status"] == "applied"
            failure = await apply(stale)
            assert failure["status"] == "failed" and "stale" in failure["error"], failure
            with storage.connection() as conn:
                assert conn.execute("SELECT id FROM receipts WHERE proposal_id=?",
                                    (stale["proposal_id"],)).fetchone() is None
            rejected_task = storage.get_task(stale["task_id"], principal)
            assert rejected_task.status == "failed" and rejected_task.pending_approval is None
            assert _stock(storage, retail, sku) == before + 3
            assert _stock(storage, retail, other) == other_before
            ev["stale_batch"] = {"proposal": stale["proposal_id"], "application": failure,
                                 "stock": {sku: before + 3, other: other_before}, "receipts": 0}

    asyncio.run(run())
    if EVIDENCE_PATH:
        EVIDENCE_PATH.parent.mkdir(parents=True, exist_ok=True)
        EVIDENCE_PATH.write_text(__import__("json").dumps(ev, ensure_ascii=False, indent=2))


def test_invalid_merchant_changes_leave_no_proposals_or_effects():
    from fastapi.testclient import TestClient

    storage = PostgresStorage(PG_TEST_URL)
    retail = Retail(ROOT)
    principal = Principal(actor_id=uuid4().hex, role="merchant", tenant_id="acme-retail")
    app = create_app(storage, {"merchant": principal}, retail=retail, embedded_worker=False)
    session = storage.create_session(principal, "full")
    sku = "AR-1301"

    def current():
        with storage.connection() as conn:
            return {
                "product": retail.product(conn, sku),
                "promotion": len(retail._promotions(conn, sku)),
                **{table: conn.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"]
                   for table in ("tasks", "proposals", "receipts", "retail_state", "business_events")},
            }

    cases = [
        ("empty_description", "update_listing", {"items": [{"listing_id": sku, "changes": {"short_description": ""}}]}),
        ("blank_description", "update_listing", {"items": [{"listing_id": sku, "changes": {"short_description": "  "}}]}),
        ("unknown_field", "update_listing", {"items": [{"listing_id": sku, "changes": {"unsupported_field": "text"}}]}),
        ("reversed_dates", "manage_promotion", {"items": [{"listing_ids": [sku], "name": "Reversed",
            "discount_pct": 10, "starts": "2026-12-23", "ends": "2026-12-20"}]}),
        ("invalid_campaign_sku", "draft_campaign", {"name": "Draft", "listing_ids": [sku, "MISSING-SKU"]}),
    ]
    before = current()
    failures = {}
    with TestClient(app) as client:
        for label, tool, arguments in cases:
            response = client.post(f"/sessions/{session.id}/proposals",
                                   headers={"Authorization": "Bearer merchant", "Idempotency-Key": uuid4().hex},
                                   json={"tool": tool, "arguments": arguments})
            failures[label] = response.status_code
    after = current()
    print({"statuses": failures, "unchanged": after == before})
    assert failures == {"empty_description": 422, "blank_description": 409, "unknown_field": 409, "reversed_dates": 409,
                        "invalid_campaign_sku": 404}
    assert after == before
