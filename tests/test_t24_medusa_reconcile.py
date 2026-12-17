"""T24 Medusa remote write unknown-outcome reconciliation & manual-stop safety tests."""

import asyncio
from datetime import datetime, timedelta
import json
from uuid import uuid4

import httpx

from cartremedy.adapters.medusa import MedusaAdapter
from cartremedy.governance import Controller
from cartremedy.runtime.loop import ToolCall
from cartremedy.runtime.state import Principal
from cartremedy.storage import Storage

MERCHANT = Principal(actor_id="op-medusa", role="merchant", tenant_id="acme-retail")


def test_medusa_remote_write_response_lost_does_not_claim_attribution(tmp_path):
    """Matching inventory after a dropped response cannot establish effect attribution."""
    state = {"stocked_quantity": 10, "post_calls": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/admin/inventory-items/iitem_1":
            return httpx.Response(200, json={
                "inventory_item": {
                    "id": "iitem_1",
                    "location_levels": [{"location_id": "sloc_1", "stocked_quantity": state["stocked_quantity"]}],
                }
            })
        if request.method == "POST" and request.url.path == "/admin/inventory-items/iitem_1/location-levels/sloc_1":
            state["post_calls"] += 1
            # Simulate remote write succeeded on server, then network dropped before client received response!
            state["stocked_quantity"] = json.loads(request.content)["stocked_quantity"]
            raise httpx.ReadTimeout("simulated response loss after remote commit")
        return httpx.Response(404)

    adapter = MedusaAdapter(
        "http://127.0.0.1:9000", publishable_key="pk_test", admin_token="adm_test",
        location_id="sloc_1", transport=httpx.MockTransport(handler),
    )
    storage = Storage(tmp_path / "medusa_rec.db")
    session = storage.create_session(MERCHANT, profile="full")
    task = storage.create_task(session.id, MERCHANT)
    task = storage.checkpoint(task.model_copy(update={"status": "running"}), MERCHANT, uuid4().hex, "turn_started")

    ctrl = Controller(storage, adapter.registry(), MERCHANT, task.id)
    staged = asyncio.run(ctrl.invoke(
        ToolCall(call_id="c1", name="medusa_update_inventory",
                 arguments={"inventory_item_id": "iitem_1", "stocked_quantity": 15},
                 task_id=task.id, revision=task.revision),
        publish_for_host=True,
    ))
    assert staged["status"] == "waiting_approval"

    receipt = ctrl.decide(staged["proposal_id"], staged["digest"], True)
    assert receipt["status"] == "effect_unknown"
    assert receipt["manual_action_required"] is True
    assert state["stocked_quantity"] == 15
    assert state["post_calls"] == 1  # Zero blind retry!
    events = [e.type for e in storage.trace(task.id, MERCHANT)]
    assert "operation_intent" in events and "effect_unknown" in events


def test_medusa_remote_write_unconfirmed_stops_at_effect_unknown(tmp_path):
    """When Medusa write times out and readback cannot confirm it happened, stop at effect_unknown / manual handling without blind retry."""
    state = {"stocked_quantity": 10, "post_calls": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/admin/inventory-items/iitem_2":
            return httpx.Response(200, json={
                "inventory_item": {
                    "id": "iitem_2",
                    "location_levels": [{"location_id": "sloc_1", "stocked_quantity": state["stocked_quantity"]}],
                }
            })
        if request.method == "POST" and request.url.path == "/admin/inventory-items/iitem_2/location-levels/sloc_1":
            state["post_calls"] += 1
            raise httpx.ConnectTimeout("simulated network timeout")
        return httpx.Response(404)

    adapter = MedusaAdapter(
        "http://127.0.0.1:9000", publishable_key="pk_test", admin_token="adm_test",
        location_id="sloc_1", transport=httpx.MockTransport(handler),
    )
    storage = Storage(tmp_path / "medusa_unk.db")
    session = storage.create_session(MERCHANT, profile="full")
    task = storage.create_task(session.id, MERCHANT)
    task = storage.checkpoint(task.model_copy(update={"status": "running"}), MERCHANT, uuid4().hex, "turn_started")

    ctrl = Controller(storage, adapter.registry(), MERCHANT, task.id)
    staged = asyncio.run(ctrl.invoke(
        ToolCall(call_id="c2", name="medusa_update_inventory",
                 arguments={"inventory_item_id": "iitem_2", "stocked_quantity": 25},
                 task_id=task.id, revision=task.revision),
        publish_for_host=True,
    ))
    result = ctrl.decide(staged["proposal_id"], staged["digest"], True)
    assert result["status"] == "effect_unknown"
    assert result["reconciliation_required"] is True
    assert result["manual_action_required"] is True
    assert state["post_calls"] == 1  # Zero blind retry!
    assert storage.get_task(task.id, MERCHANT).status == "partial"
    events = [e.type for e in storage.trace(task.id, MERCHANT)]
    assert "operation_intent" in events and "effect_unknown" in events


def test_medusa_prior_intent_recovery_reconciles_without_re_sending_http_or_duplicate_approval(tmp_path):
    """A2: When a prior operation_intent exists without a receipt, recovery must ONLY reconcile via readback and NEVER re-send POST or duplicate approval."""
    state = {"stocked_quantity": 20, "post_calls": 0, "get_calls": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/admin/inventory-items/iitem_rec":
            state["get_calls"] += 1
            return httpx.Response(200, json={
                "inventory_item": {
                    "id": "iitem_rec",
                    "location_levels": [{"location_id": "sloc_1", "stocked_quantity": state["stocked_quantity"]}],
                }
            })
        if request.method == "POST":
            state["post_calls"] += 1
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(404)

    adapter = MedusaAdapter(
        "http://127.0.0.1:9000", publishable_key="pk_test", admin_token="adm_test",
        location_id="sloc_1", transport=httpx.MockTransport(handler),
    )
    storage = Storage(tmp_path / "medusa_a2.db")
    session = storage.create_session(MERCHANT, profile="full")
    task = storage.create_task(session.id, MERCHANT)
    task = storage.checkpoint(task.model_copy(update={"status": "running"}), MERCHANT, uuid4().hex, "turn_started")

    # Stage at 20, then simulate a remote effect changing the version before recovery
    ctrl = Controller(storage, adapter.registry(), MERCHANT, task.id)
    staged = asyncio.run(ctrl.invoke(
        ToolCall(call_id="c-a2", name="medusa_update_inventory",
                 arguments={"inventory_item_id": "iitem_rec", "stocked_quantity": 25},
                 task_id=task.id, revision=task.revision),
        publish_for_host=True,
    ))
    # Simulate prior worker wrote approval + operation_intent and crashed before writing receipt
    storage.append_event(
        task.id, MERCHANT, uuid4().hex, "operation_intent",
        {"proposal_id": staged["proposal_id"], "tool": "medusa_update_inventory", "digest": staged["digest"]},
    )
    with storage.connection(write=True) as conn:
        conn.execute("INSERT INTO approvals VALUES (?, 'approved', '2026-12-17T00:00:00+00:00')", (staged["proposal_id"],))

    state["stocked_quantity"] = 25

    # Recovery decide() must NOT call POST and must NOT fail on duplicate approval
    expired_clock = datetime.fromisoformat(staged["proposal"]["expires_at"]) + timedelta(seconds=1)
    ctrl = Controller(storage, adapter.registry(), MERCHANT, task.id, clock=lambda: expired_clock)
    receipt = ctrl.decide(staged["proposal_id"], staged["digest"], True)
    assert receipt["status"] == "effect_unknown"
    assert receipt["manual_action_required"] is True
    assert state["post_calls"] == 0
    assert state["get_calls"] >= 2
