import asyncio
from concurrent.futures import ThreadPoolExecutor
import json

import httpx
import pytest

from cartremedy.adapters.medusa import BACKEND_ID, CAPABILITIES, MedusaAdapter
from cartremedy.durable import LeaseManager
from cartremedy.governance import Controller, Rejected
from cartremedy.runtime.loop import ToolCall
from cartremedy.runtime.state import Principal
from cartremedy.storage import Conflict, Storage
from cartremedy.storage.postgres import PostgresStorage, _translate_qmarks

SHOPPER = Principal(actor_id="alice", role="shopping", tenant_id="acme-retail")
MERCHANT = Principal(actor_id="ops", role="merchant", tenant_id="acme-retail")


def test_medusa_adapter_governed_cart_checkout_and_inventory_contract(tmp_path):
    state = {"stock": 5, "cart_items": [], "orders": []}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/store/products":
            return httpx.Response(200, json={"products": [{"id": "prod_1", "title": "Medusa Tee", "variants": [{"id": "var_1", "sku": "TEE-1"}]}]})
        if path == "/store/carts" and request.method == "POST":
            return httpx.Response(201, json={"cart": {"id": "cart_1", "items": [], "total": 0, "currency_code": "usd"}})
        if path == "/store/carts/cart_1/line-items":
            body = json.loads(request.content)
            state["cart_items"].append(body)
            return httpx.Response(200, json={"cart": {"id": "cart_1", "items": state["cart_items"], "total": 2500, "currency_code": "usd"}})
        if path == "/store/carts/cart_1/complete":
            state["orders"].append("order_1")
            return httpx.Response(200, json={"type": "order", "order": {"id": "order_1", "status": "pending", "total": 2500, "currency_code": "usd"}})
        if path == "/admin/inventory-items/iitem_1":
            return httpx.Response(200, json={"inventory_item": {"id": "iitem_1", "location_levels": [{"location_id": "sloc_default", "stocked_quantity": state["stock"]}]}})
        if path == "/admin/inventory-items/iitem_1/location-levels/sloc_default":
            state["stock"] = json.loads(request.content)["stocked_quantity"]
            return httpx.Response(200, json={"inventory_level": {"stocked_quantity": state["stock"]}})
        return httpx.Response(404)

    adapter = MedusaAdapter(
        "http://127.0.0.1:9000", publishable_key="pk_test", admin_token="adm_test",
        transport=httpx.MockTransport(handler),
    )
    reg = adapter.registry()
    storage = Storage(tmp_path / "medusa.db")

    # Shopper cart & checkout require host approval
    s_sess = storage.create_session(SHOPPER)
    s_task = storage.create_task(s_sess.id, SHOPPER)
    s_ctrl = Controller(storage, reg, SHOPPER, s_task.id)
    found = asyncio.run(s_ctrl.invoke(ToolCall(call_id="c1", name="medusa_search_products", arguments={"query": "Tee"}, task_id=s_task.id, revision=s_task.revision)))
    assert found["data"]["backend"] == BACKEND_ID and found["data"]["products"][0]["product_id"] == "prod_1"

    staged = asyncio.run(s_ctrl.invoke(ToolCall(call_id="c2", name="medusa_stage_cart_item", arguments={"variant_id": "var_1", "quantity": 1}, task_id=s_task.id, revision=s_task.revision), publish_for_host=True))
    assert staged["status"] == "waiting_approval" and state["cart_items"] == []
    applied = s_ctrl.decide(staged["proposal_id"], staged["digest"], True)
    assert applied["status"] == "applied" and applied["data"]["cart_id"] == "cart_1"

    # Merchant inventory update with version check & role isolation
    m_sess = storage.create_session(MERCHANT)
    m_task = storage.create_task(m_sess.id, MERCHANT)
    m_ctrl = Controller(storage, reg, MERCHANT, m_task.id)
    inv_stage = asyncio.run(m_ctrl.invoke(ToolCall(call_id="m1", name="medusa_update_inventory", arguments={"inventory_item_id": "iitem_1", "stocked_quantity": 12}, task_id=m_task.id, revision=m_task.revision), publish_for_host=True))
    assert inv_stage["status"] == "waiting_approval" and state["stock"] == 5
    # Cross-role approval rejected
    with pytest.raises(Rejected, match="not_found"):
        Controller(storage, reg, SHOPPER, m_task.id).decide(inv_stage["proposal_id"], inv_stage["digest"], True)
    m_ctrl.decide(inv_stage["proposal_id"], inv_stage["digest"], True)
    assert state["stock"] == 12

    # Unsupported operations fail safely
    assert CAPABILITIES["automated_aftercare_refund"] is False
    with pytest.raises(Rejected, match="unsupported_on_medusa"):
        adapter.unsupported_aftercare()


def test_two_concurrent_workers_race_for_same_task_lease(tmp_path):
    storage = Storage(tmp_path / "race.db")
    session = storage.create_session(SHOPPER)
    task = storage.create_task(session.id, SHOPPER)
    leases = LeaseManager(storage)

    def try_claim(worker_id):
        return leases.claim(task.id, worker_id, ttl_seconds=30)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(try_claim, ["worker-1", "worker-2"]))
    winners = [r for r in results if r is not None]
    assert len(winners) == 1 and winners[0].fencing_epoch == 1
    assert _translate_qmarks("SELECT * FROM tasks WHERE id = ? AND status = '?'") == "SELECT * FROM tasks WHERE id = %s AND status = '?'"
    assert PostgresStorage.dialect == "postgresql"
