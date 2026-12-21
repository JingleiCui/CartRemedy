"""C1: merchant pending-approval list tool, projection, and independent verification."""

import asyncio
import os
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from cartremedy.adapters.commerce import Retail
from cartremedy.api import create_app
from cartremedy.governance import Controller
from cartremedy.runtime.loop import ToolCall
from cartremedy.runtime.state import Principal
from cartremedy.storage.postgres import PostgresStorage
from cartremedy.tool_projection import select_domain_tools
from cartremedy.verification import business_goal, infer_read_goal

PG_TEST_URL = os.environ.get("CARTREMEDY_R1_TEST_DATABASE_URL", "")
ROOT = Path(".cache/upstream/commerce")
MERCHANT = Principal(actor_id="demo-operator", role="merchant", tenant_id="acme-retail")
OTHER = Principal(actor_id="other-operator", role="merchant", tenant_id="acme-retail")

pytestmark = [
    pytest.mark.skipif(not PG_TEST_URL, reason="Set CARTREMEDY_R1_TEST_DATABASE_URL for real PG C1 tests"),
    pytest.mark.skipif(not ROOT.exists(), reason="run probes/retail.sh to prepare pinned Retail"),
]


def test_pending_approval_read_goal_is_distinct_from_approve():
    goal = infer_read_goal("List every proposal currently waiting for my approval.", MERCHANT, [])
    assert goal is not None
    assert goal.kind == "pending_approvals"
    assert infer_read_goal("Approve proposal abc after I review it.", MERCHANT, []) is None


def test_pending_approval_tool_survives_merchant_domain_projection():
    permitted = [
        "get_overview", "get_listings", "analyze_sales", "list_store_orders", "get_store_order",
        "manage_inventory", "manage_pricing", "list_pending_approvals", "read_tool_page",
    ]
    selected = select_domain_tools(
        "merchant", "List every proposal currently waiting for my approval.", permitted, "merchant-inventory",
    )
    assert "list_pending_approvals" in selected


def _stage(storage, retail, principal, listing_id, action, quantity=None, new_price_cents=None):
    session = storage.create_session(principal)
    task = storage.create_task(session.id, principal)
    control = Controller(storage, retail.registry(storage), principal, task.id)
    if action == "restock":
        arguments = {"items": [{"listing_id": listing_id, "action": "restock", "quantity": quantity}]}
        name = "manage_inventory"
    else:
        arguments = {"items": [{"listing_id": listing_id, "new_price_cents": new_price_cents}]}
        name = "manage_pricing"
    draft = asyncio.run(control.invoke(ToolCall(
        call_id=uuid4().hex, name=name, arguments=arguments, task_id=task.id, revision=task.revision,
    )))
    assert draft["status"] == "waiting_approval", draft
    storage.checkpoint(task.model_copy(update={
        "status": "waiting_approval", "pending_approval": draft["proposal_id"],
    }), principal, uuid4().hex, "proposal_ready")
    return draft


def test_list_pending_approvals_matches_actionable_api_and_rejects_false_answers():
    storage = PostgresStorage(PG_TEST_URL)
    retail = Retail(ROOT)
    tag = uuid4().hex[:8]
    merchant = Principal(actor_id=f"c1-m-{tag}", role="merchant", tenant_id="acme-retail")
    other = Principal(actor_id=f"c1-o-{tag}", role="merchant", tenant_id="acme-retail")
    first = _stage(storage, retail, merchant, "AR-1306", "restock", quantity=1)
    second = _stage(storage, retail, merchant, "AR-2002", "price", new_price_cents=650)
    _stage(storage, retail, other, "AR-1108", "restock", quantity=1)

    registry = retail.registry(storage)
    tool = registry.get("list_pending_approvals")
    assert tool is not None
    assert tool.roles == frozenset({"merchant"})
    session = storage.create_session(merchant)
    task = storage.create_task(session.id, merchant)
    control = Controller(storage, registry, merchant, task.id)
    listed = asyncio.run(control.invoke(ToolCall(
        call_id=uuid4().hex, name="list_pending_approvals", arguments={"limit": 20},
        task_id=task.id, revision=task.revision,
    )))
    assert listed["status"] == "ok", listed
    rows = listed["data"]["proposals"]
    ids = {row["proposal_id"] for row in rows}
    assert ids == {first["proposal_id"], second["proposal_id"]}
    by_id = {row["proposal_id"]: row for row in rows}
    assert by_id[first["proposal_id"]]["status"] == "pending"
    assert by_id[first["proposal_id"]]["action"] == "manage_inventory"
    assert "AR-1306" in by_id[first["proposal_id"]]["skus"]
    assert by_id[second["proposal_id"]]["action"] == "manage_pricing"
    assert "AR-2002" in by_id[second["proposal_id"]]["skus"]

    app = create_app(storage, {"tok": merchant, "other": other}, retail=retail, embedded_worker=False)
    client = TestClient(app)
    api_rows = client.get("/proposals/pending", headers={"Authorization": "Bearer tok"}, params={"status": "actionable"}).json()
    assert {row["proposal_id"] for row in api_rows["proposals"]} == ids
    other_rows = client.get("/proposals/pending", headers={"Authorization": "Bearer other"}, params={"status": "actionable"}).json()
    assert first["proposal_id"] not in {row["proposal_id"] for row in other_rows["proposals"]}

    goal = infer_read_goal("List every proposal currently waiting for my approval.", merchant, [])
    verify = business_goal(goal, storage, retail, merchant)
    history_ok = [
        {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "function": {"name": "list_pending_approvals", "arguments": {}}}]},
        {"role": "tool", "tool_name": "list_pending_approvals", "tool_call_id": "c1",
         "content": __import__("json").dumps({"status": "ok", "data": listed["data"]})},
        {"role": "assistant", "content": (
            f"{first['proposal_id']} manage_inventory AR-1306 pending; "
            f"{second['proposal_id']} manage_pricing AR-2002 pending"
        )},
    ]
    assert asyncio.run(verify(history_ok)) is True
    history_zero = history_ok[:-1] + [{"role": "assistant", "content": "There are 0 pending approvals."}]
    assert asyncio.run(verify(history_zero)) is False
    history_missing = history_ok[:-1] + [{"role": "assistant", "content": f"{first['proposal_id']} manage_inventory AR-1306 pending"}]
    assert asyncio.run(verify(history_missing)) is False
    history_overview = [
        {"role": "assistant", "content": "", "tool_calls": [{"id": "c2", "function": {"name": "get_overview", "arguments": {}}}]},
        {"role": "tool", "tool_name": "get_overview", "tool_call_id": "c2", "content": '{"status":"ok","data":{}}'},
        {"role": "assistant", "content": "There are 0 pending approvals."},
    ]
    assert asyncio.run(verify(history_overview)) is False

    paged = asyncio.run(control.invoke(ToolCall(
        call_id=uuid4().hex, name="list_pending_approvals", arguments={"limit": 1},
        task_id=task.id, revision=storage.get_task(task.id, merchant).revision,
    )))
    assert paged["status"] == "ok"
    assert len(paged["data"]["proposals"]) == 1
    assert paged["data"]["next_cursor"]
    rest = asyncio.run(control.invoke(ToolCall(
        call_id=uuid4().hex, name="list_pending_approvals",
        arguments={"limit": 1, "cursor": paged["data"]["next_cursor"]},
        task_id=task.id, revision=storage.get_task(task.id, merchant).revision,
    )))
    assert {paged["data"]["proposals"][0]["proposal_id"], rest["data"]["proposals"][0]["proposal_id"]} == ids


def test_pending_approvals_exclude_foreign_expired_applied_superseded_and_reject_bad_cursors():
    storage = PostgresStorage(PG_TEST_URL)
    retail = Retail(ROOT)
    tag = uuid4().hex[:8]
    merchant = Principal(actor_id=f"c1b-m-{tag}", role="merchant", tenant_id="acme-retail")
    other = Principal(actor_id=f"c1b-o-{tag}", role="merchant", tenant_id="acme-retail")
    empty = Principal(actor_id=f"c1b-e-{tag}", role="merchant", tenant_id="acme-retail")
    live = _stage(storage, retail, merchant, "AR-1306", "restock", quantity=1)
    expired = _stage(storage, retail, merchant, "AR-2002", "price", new_price_cents=650)
    applied = _stage(storage, retail, merchant, "AR-1108", "restock", quantity=1)
    superseded = _stage(storage, retail, merchant, "AR-1501", "restock", quantity=1)
    _stage(storage, retail, other, "AR-1306", "restock", quantity=1)
    _stage(storage, retail, other, "AR-2002", "price", new_price_cents=640)

    with storage.connection(write=True) as conn:
        row = conn.execute("SELECT body FROM proposals WHERE id=?", (expired["proposal_id"],)).fetchone()
        body = __import__("json").loads(row["body"])
        body["expires_at"] = "2000-01-01T00:00:00+00:00"
        conn.execute("UPDATE proposals SET body=? WHERE id=?", (__import__("json").dumps(body), expired["proposal_id"]))
    applied_task = storage.get_task(
        next(
            item["task_id"]
            for item in __import__("cartremedy.proposal_views", fromlist=["list_filtered_proposals"]).list_filtered_proposals(
                storage, merchant, backend="retail", status="actionable", limit=20, cursor=None,
            )["proposals"]
            if item["proposal_id"] == applied["proposal_id"]
        ),
        merchant,
    )
    Controller(storage, retail.registry(storage), merchant, applied_task.id).decide(
        applied["proposal_id"], applied["digest"], True,
    )
    superseded_row = next(
        item
        for item in __import__("cartremedy.proposal_views", fromlist=["list_filtered_proposals"]).list_filtered_proposals(
            storage, merchant, backend="retail", status="actionable", limit=20, cursor=None,
        )["proposals"]
        if item["proposal_id"] == superseded["proposal_id"]
    )
    superseded_task = storage.get_task(superseded_row["task_id"], merchant)
    storage.checkpoint(superseded_task.model_copy(update={"pending_approval": None, "status": "running"}), merchant, uuid4().hex, "supersede")

    registry = retail.registry(storage)
    session = storage.create_session(merchant)
    task = storage.create_task(session.id, merchant)
    control = Controller(storage, registry, merchant, task.id)
    listed = asyncio.run(control.invoke(ToolCall(
        call_id=uuid4().hex, name="list_pending_approvals", arguments={"limit": 20},
        task_id=task.id, revision=task.revision,
    )))
    assert listed["status"] == "ok", listed
    ids = {row["proposal_id"] for row in listed["data"]["proposals"]}
    assert ids == {live["proposal_id"]}
    assert expired["proposal_id"] not in ids
    assert applied["proposal_id"] not in ids
    assert superseded["proposal_id"] not in ids

    empty_session = storage.create_session(empty)
    empty_task = storage.create_task(empty_session.id, empty)
    empty_listed = asyncio.run(Controller(storage, registry, empty, empty_task.id).invoke(ToolCall(
        call_id=uuid4().hex, name="list_pending_approvals", arguments={"limit": 20},
        task_id=empty_task.id, revision=empty_task.revision,
    )))
    assert empty_listed["status"] == "ok"
    assert empty_listed["data"]["proposals"] == []

    other_session = storage.create_session(other)
    other_task = storage.create_task(other_session.id, other)
    other_page = asyncio.run(Controller(storage, registry, other, other_task.id).invoke(ToolCall(
        call_id=uuid4().hex, name="list_pending_approvals", arguments={"limit": 1},
        task_id=other_task.id, revision=other_task.revision,
    )))
    stolen = (other_page.get("data") or {}).get("next_cursor")
    assert stolen
    foreign = asyncio.run(control.invoke(ToolCall(
        call_id=uuid4().hex, name="list_pending_approvals",
        arguments={"limit": 1, "cursor": stolen},
        task_id=task.id, revision=storage.get_task(task.id, merchant).revision,
    )))
    assert foreign["status"] != "ok"
    invalid = asyncio.run(control.invoke(ToolCall(
        call_id=uuid4().hex, name="list_pending_approvals",
        arguments={"limit": 1, "cursor": "not-a-cursor"},
        task_id=task.id, revision=storage.get_task(task.id, merchant).revision,
    )))
    assert invalid["status"] != "ok"

    shopper = Principal(actor_id=f"c1b-s-{tag}", role="shopping", tenant_id="acme-retail")
    assert registry.get("list_pending_approvals").roles == frozenset({"merchant"})
    shop_session = storage.create_session(shopper)
    shop_task = storage.create_task(shop_session.id, shopper)
    denied = asyncio.run(Controller(storage, registry, shopper, shop_task.id).invoke(ToolCall(
        call_id=uuid4().hex, name="list_pending_approvals", arguments={"limit": 20},
        task_id=shop_task.id, revision=shop_task.revision,
    )))
    assert denied["status"] != "ok"

    with storage.connection() as conn:
        _, merchant_store = retail.snapshot(conn)
        stock_before = next(item.stock for item in merchant_store.all_listings() if item.listing_id == "AR-1306")
        approvals_before = conn.execute("SELECT COUNT(*) AS n FROM approvals").fetchone()["n"]
        receipts_before = conn.execute("SELECT COUNT(*) AS n FROM receipts").fetchone()["n"]
    asyncio.run(control.invoke(ToolCall(
        call_id=uuid4().hex, name="list_pending_approvals", arguments={"limit": 20},
        task_id=task.id, revision=storage.get_task(task.id, merchant).revision,
    )))
    with storage.connection() as conn:
        _, merchant_store = retail.snapshot(conn)
        stock_after = next(item.stock for item in merchant_store.all_listings() if item.listing_id == "AR-1306")
        approvals_after = conn.execute("SELECT COUNT(*) AS n FROM approvals").fetchone()["n"]
        receipts_after = conn.execute("SELECT COUNT(*) AS n FROM receipts").fetchone()["n"]
    assert stock_after == stock_before
    assert approvals_after == approvals_before
    assert receipts_after == receipts_before

    goal = infer_read_goal("List every proposal currently waiting for my approval.", merchant, [])
    verify = business_goal(goal, storage, retail, merchant)
    history_wrong = [
        {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "function": {"name": "list_pending_approvals", "arguments": {}}}]},
        {"role": "tool", "tool_name": "list_pending_approvals", "tool_call_id": "c1",
         "content": __import__("json").dumps({"status": "ok", "data": listed["data"]})},
        {"role": "assistant", "content": f"{live['proposal_id']} manage_inventory AR-2002 pending"},
    ]
    assert asyncio.run(verify(history_wrong)) is False
    stale = dict(listed["data"])
    stale["proposals"] = []
    history_stale = history_wrong[:-1] + [{"role": "assistant", "content": "There are 0 pending approvals."}]
    history_stale[1] = {
        "role": "tool", "tool_name": "list_pending_approvals", "tool_call_id": "c1",
        "content": __import__("json").dumps({"status": "ok", "data": stale}),
    }
    assert asyncio.run(verify(history_stale)) is False
