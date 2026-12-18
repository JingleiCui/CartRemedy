import asyncio
from pathlib import Path

import pytest

from cartremedy.adapters.commerce import Retail
from cartremedy.governance import Controller, Rejected
from cartremedy.runtime.loop import ToolCall
from cartremedy.runtime.state import Principal
from cartremedy.storage import Storage


ROOT = Path(".cache/upstream/commerce")
SHOPPER = Principal(actor_id="demo-user", role="shopping", tenant_id="acme-retail")
OTHER = Principal(actor_id="demo-user-2", role="shopping", tenant_id="acme-retail")
pytestmark = pytest.mark.skipif(not ROOT.exists(), reason="run probes/retail.sh to prepare pinned Retail")


def ready(storage, task, principal, proposal):
    storage.checkpoint(task.model_copy(update={"status": "waiting_approval",
                                              "pending_approval": proposal["proposal_id"]}),
                       principal, "host-ready", "proposal_ready")


def test_search_cart_checkout_and_order_readback(tmp_path):
    storage = Storage(tmp_path / "shopping.db")
    retail = Retail(ROOT)
    session = storage.create_session(SHOPPER)
    task = storage.create_task(session.id, SHOPPER)
    control = Controller(storage, retail.registry(), SHOPPER, task.id)
    with storage.connection() as conn:
        products = retail.catalog(conn)
        product = next(product for product in products if product["product_id"] == "AR-1301")
    with storage.connection(write=True) as conn:
        retail.update_cart(conn, SHOPPER, product["product_id"], 2)
    with storage.connection() as conn:
        assert retail.cart(conn, SHOPPER)["subtotal_cents"] == 8400
        assert retail.cart(conn, OTHER)["items"] == []

    draft = asyncio.run(control.invoke(ToolCall(
        call_id="checkout", name="checkout", arguments={"max_total_cents": 10000},
        task_id=task.id, revision=task.revision,
    )))
    ready(storage, task, SHOPPER, draft)
    assert draft["status"] == "waiting_approval"
    assert draft["proposal"]["expected_versions"]["quote"]["total_cents"] == 8400
    result = control.decide(draft["proposal_id"], draft["digest"], True)
    order_id = result["data"]["order_id"]
    with Storage(storage.path).connection() as conn:
        assert retail.order(conn, SHOPPER, order_id)["status"] == "processing"
        assert retail.order(conn, OTHER, order_id) is None
        assert retail.cart(conn, SHOPPER)["items"] == []
    assert control.decide(draft["proposal_id"], draft["digest"], True)["receipt_id"] == result["receipt_id"]


def test_checkout_detects_changed_cart_and_unavailable_stock(tmp_path):
    storage = Storage(tmp_path / "shopping.db")
    retail = Retail(ROOT)
    session = storage.create_session(SHOPPER)
    task = storage.create_task(session.id, SHOPPER)
    control = Controller(storage, retail.registry(), SHOPPER, task.id)
    with storage.connection(write=True) as conn:
        retail.update_cart(conn, SHOPPER, "AR-1301", 1)
        with pytest.raises(Rejected, match="unavailable"):
            retail.update_cart(conn, SHOPPER, "AR-1002", 1)
    draft = asyncio.run(control.invoke(ToolCall(
        call_id="checkout", name="checkout", arguments={"max_total_cents": 10000},
        task_id=task.id, revision=task.revision,
    )))
    ready(storage, task, SHOPPER, draft)
    with storage.connection(write=True) as conn:
        retail.update_cart(conn, SHOPPER, "AR-1301", 2)
    with pytest.raises(Rejected, match="stale_state"):
        control.decide(draft["proposal_id"], draft["digest"], True)


def test_aftercare_refund_is_approved_persisted_and_scoped_to_owner(tmp_path):
    from datetime import UTC, datetime

    storage = Storage(tmp_path / "shopping.db")
    retail = Retail(ROOT)
    session = storage.create_session(SHOPPER)
    task = storage.create_task(session.id, SHOPPER)
    controller = Controller(storage, retail.registry(), SHOPPER, task.id)
    with storage.connection(write=True) as conn:
        product = retail.product(conn, "AR-1301")
        retail._write(conn, "order", "TEST-ORDER", SHOPPER.actor_id, {
            "order_id": "TEST-ORDER", "status": "delivered",
            "placed_at": datetime.now(UTC).isoformat(), "estimated_delivery": datetime.now(UTC).date().isoformat(),
            "items": [{"product_id": "AR-1301", "title": product["title"], "quantity": 1, "price": 42}],
            "total": 42, "currency": "USD",
        })
        retail._write(conn, "fulfillment", "TEST-ORDER", SHOPPER.actor_id,
                      {"delivered_at": datetime.now(UTC).date().isoformat()})
    args = {"order_id": "TEST-ORDER", "product_id": "AR-1301", "action": "refund",
            "original_condition": True}
    proposal = asyncio.run(controller.invoke(ToolCall(call_id="aftercare", name="aftercare", arguments=args,
                                                       task_id=task.id, revision=task.revision)))
    ready(storage, task, SHOPPER, proposal)
    assert proposal["proposal"]["expected_versions"]["quote"]["amount_cents"] == 4200
    with pytest.raises(Rejected, match="not_found"):
        Controller(storage, controller.registry, OTHER, task.id).decide(
            proposal["proposal_id"], proposal["digest"], True,
        )
    result = controller.decide(proposal["proposal_id"], proposal["digest"], True)
    assert result["data"]["order"]["status"] == "refunded"
    with Storage(storage.path).connection() as conn:
        assert retail.order(conn, SHOPPER, "TEST-ORDER")["status"] == "refunded"


def test_cart_version_rejects_quantity_change_then_restore(tmp_path):
    storage = Storage(tmp_path / "shopping.db")
    retail = Retail(ROOT)
    session = storage.create_session(SHOPPER)
    task = storage.create_task(session.id, SHOPPER)
    control = Controller(storage, retail.registry(), SHOPPER, task.id)
    with storage.connection(write=True) as conn:
        retail.update_cart(conn, SHOPPER, "AR-1301", 1)
    draft = asyncio.run(control.invoke(ToolCall(
        call_id="aba", name="checkout", arguments={"max_total_cents": 10000},
        task_id=task.id, revision=task.revision,
    ), publish_for_host=True))
    with storage.connection(write=True) as conn:
        retail.update_cart(conn, SHOPPER, "AR-1301", 2)
        retail.update_cart(conn, SHOPPER, "AR-1301", 1)
    with pytest.raises(Rejected, match="stale_state"):
        control.decide(draft["proposal_id"], draft["digest"], True)


def test_catalog_goal_checks_visible_sku_and_budget(tmp_path):
    from cartremedy.verification import CatalogGoal, business_goal

    storage = Storage(tmp_path / "shopping.db")
    retail = Retail(ROOT)
    verify = business_goal(CatalogGoal(kind="catalog", max_price_cents=10000), storage, retail, SHOPPER)
    history = [{"role": "tool", "tool_name": "find_products", "content": '{"status":"ok","data":{"products":[{"product_id":"AR-1106","price":69}]}}'},
               {"role": "assistant", "content": "ACME webcam AR-1106 is $69."}]
    assert asyncio.run(verify(history))
    history[-1]["content"] = "ACME webcam AR-1106 is $399."
    assert not asyncio.run(verify(history))
    history[-1]["content"] = "A camera exists."
    assert not asyncio.run(verify(history))


def test_approval_verifies_only_its_step_and_continuation_keeps_receipt(tmp_path):
    from fastapi.testclient import TestClient

    from cartremedy.api import create_app
    from cartremedy.runtime.provider import ModelResponse, ProposedCall

    class Provider:
        def __init__(self):
            self.requests = []

        async def complete(self, request):
            self.requests.append(request)
            if len(self.requests) == 1:
                return ModelResponse(calls=[ProposedCall(name="checkout", arguments={"max_total_cents": 7000})])
            return ModelResponse(content="The checkout receipt is recorded.")

    retail = Retail(ROOT)
    store = Storage(tmp_path / "shopping.db")
    provider = Provider()
    api = TestClient(create_app(store, {"demo": SHOPPER}, retail=retail, provider=provider))
    token = {"Authorization": "Bearer demo"}
    session = api.post("/sessions", headers=token, json={}).json()
    assert api.put("/retail/cart/AR-1301", headers=token, json={"quantity": 1}).status_code == 200
    url = f"/sessions/{session['id']}/turns"
    drafted = api.post(url, headers=token, json={"text": "Checkout, then explain the returns policy."}).json()
    original = drafted["task"]
    assert original["status"] == "waiting_approval"
    events = api.get(f"/lab/traces/{original['id']}", headers=token).json()
    pending = next(event["payload"] for event in events if event["type"] == "tool_result")
    receipt = api.post(f"/proposals/{pending['proposal_id']}/approve", headers=token,
                       json={"digest": pending["digest"]}).json()
    snapshot = api.get(f"/tasks/{original['id']}", headers=token).json()
    assert snapshot["status"] == "partial"
    assert snapshot["plan"][0]["receipt_id"] == receipt["receipt_id"]
    continued = api.post(url, headers=token, json={"text": "Continue with the returns policy.",
                                                  "continue_task": original["id"]}).json()
    assert continued["task"]["continues_task"] == original["id"]
    assert continued["task"]["completed_steps"] == [pending["proposal_id"]]
    assert receipt["receipt_id"] in provider.requests[-1].messages[0]["content"]


def test_protected_budget_bounds_model_checkout_quote(tmp_path):
    from cartremedy.runtime.state import Constraint

    storage = Storage(tmp_path / "budget.db")
    retail = Retail(ROOT)
    session = storage.create_session(SHOPPER)
    task = storage.create_task(session.id, SHOPPER)
    constraint = Constraint(
        id="usd_budget", source_message_id="budget-msg", text="Under $45",
        predicate={"usd_budget_cents": 4499},
    )
    task = storage.checkpoint(task.model_copy(update={"constraints": [constraint]}), SHOPPER,
                              "budget-msg", "turn_started")
    with storage.connection(write=True) as conn:
        retail.update_cart(conn, SHOPPER, "AR-1301", 1)
    tool = Controller(storage, retail.registry(), SHOPPER, task.id)
    result = asyncio.run(tool.invoke(ToolCall(call_id="over", task_id=task.id, revision=task.revision,
                                            name="checkout", arguments={"max_total_cents": 10000})))
    assert result["status"] == "over_budget"


def test_model_cart_proposal_requires_owner_and_detects_stale_stock(tmp_path):
    storage = Storage(tmp_path / "cart-placement.db")
    retail = Retail(ROOT)
    session = storage.create_session(SHOPPER)
    task = storage.create_task(session.id, SHOPPER)
    registry = retail.registry()
    control = Controller(storage, registry, SHOPPER, task.id)
    call = ToolCall(call_id="cart", name="set_cart_quantity", arguments={"product_id": "AR-1301", "quantity": 1},
                    task_id=task.id, revision=task.revision)
    draft = asyncio.run(control.invoke(call, publish_for_host=True))
    assert draft["status"] == "waiting_approval"
    with storage.connection() as conn:
        assert retail.cart(conn, SHOPPER)["item_count"] == 0
    with pytest.raises(Rejected, match="not_found"):
        Controller(storage, registry, OTHER, task.id).decide(draft["proposal_id"], draft["digest"], True)
    with storage.connection(write=True) as conn:
        store, merchant = retail.snapshot(conn)
        retail._stock_change(conn, store, merchant, "AR-1301", -1)
    with pytest.raises(Rejected, match="stale_state"):
        control.decide(draft["proposal_id"], draft["digest"], True)
    with storage.connection() as conn:
        assert retail.cart(conn, SHOPPER)["item_count"] == 0


def test_product_tool_returns_variant_evidence_without_trace_pagination(tmp_path):
    import json

    retail = Retail(ROOT)
    with Storage(tmp_path / "variant-evidence.db").connection() as conn:
        family = retail._product_tool(conn, SHOPPER, {"product_id": "AR-1606-STANDARD-IVORY"})
    assert family["product_id"] == "AR-1606"
    assert any(row["option_values"] == {"size": "king", "color": "blush"} for row in family["variants"])
    assert len(json.dumps({"status": "ok", "data": family}).encode()) < 6500


def test_readonly_completion_gate_and_profile_context_window(tmp_path):
    from fastapi.testclient import TestClient

    from cartremedy.api import create_app
    from cartremedy.runtime.provider import ModelResponse, ProposedCall

    class FakeProvider:
        def __init__(self, responses):
            self.responses = iter(responses)
            self.requests = []

        async def complete(self, request):
            self.requests.append(request)
            return next(self.responses)

    retail = Retail(ROOT)
    storage = Storage(tmp_path / "verify-readonly.db")
    with storage.connection() as conn:
        _, merchant = retail.snapshot(conn)
        totals = {}
        for item in merchant.all_listings():
            totals[item.category] = totals.get(item.category, 0) + item.stock
    summary = "\n".join(f"- {cat}: {qty}" for cat, qty in sorted(totals.items(), key=lambda x: -x[1]))

    provider = FakeProvider([
        # F1 verified (full profile -> 16384)
        ModelResponse(calls=[ProposedCall(name="find_products", arguments={"query": "webcam", "max_price_cents": 10000, "in_stock_only": True})]),
        ModelResponse(content="推荐 ACME Select 1080p Webcam with Auto-Framing，价格 $69.00 (69美元)，有现货。"),
        # F1 unverified when price is wrong (basic profile -> 8192)
        ModelResponse(calls=[ProposedCall(name="find_products", arguments={"query": "webcam", "max_price_cents": 10000, "in_stock_only": True})]),
        ModelResponse(content="推荐 ACME Select 1080p Webcam with Auto-Framing，价格 $55.00，有现货。"),
        # F4 verified (full profile -> 16384)
        ModelResponse(calls=[ProposedCall(name="analyze_sales", arguments={"sql": "SELECT category, SUM(stock) AS total_stock FROM listings GROUP BY category ORDER BY total_stock DESC"})]),
        ModelResponse(content="按类目库存从多到少：\n" + summary),
        # F4 unverified when no tool called
        ModelResponse(content="按类目库存从多到少：\n" + summary),
    ])
    ops = Principal(actor_id="ops", role="merchant", tenant_id="acme-retail")
    app = create_app(storage, {"buy": SHOPPER, "ops": ops}, provider=provider, retail=retail)
    client = TestClient(app)

    s_full = client.post("/sessions", headers={"Authorization": "Bearer buy"}, json={"profile": "full"}).json()["id"]
    r1 = client.post(f"/sessions/{s_full}/turns", headers={"Authorization": "Bearer buy"}, json={
        "text": "我需要图里这种设备开视频会，必须有现货，预算 100 美元以内。报出可买的商品和价格。"
    }).json()
    assert r1["result"]["status"] == "succeeded"
    assert r1["result"]["error"] is None
    assert provider.requests[0].context_window == 16384

    s_basic = client.post("/sessions", headers={"Authorization": "Bearer buy"}, json={"profile": "basic"}).json()["id"]
    r2 = client.post(f"/sessions/{s_basic}/turns", headers={"Authorization": "Bearer buy"}, json={
        "text": "我需要图里这种设备开视频会，必须有现货，预算 100 美元以内。报出可买的商品和价格。"
    }).json()
    assert r2["result"]["status"] == "partial"
    assert r2["result"]["error"] == "unverified"
    assert provider.requests[2].context_window == 8192

    m_full = client.post("/sessions", headers={"Authorization": "Bearer ops"}, json={"profile": "full"}).json()["id"]
    r3 = client.post(f"/sessions/{m_full}/turns", headers={"Authorization": "Bearer ops"}, json={
        "text": "我们当前每个商品类目有多少库存？按类目列出，库存最多的放在前面。"
    }).json()
    assert r3["result"]["status"] == "succeeded"
    assert r3["result"]["error"] is None

    r4 = client.post(f"/sessions/{m_full}/turns", headers={"Authorization": "Bearer ops"}, json={
        "text": "我们当前每个商品类目有多少库存？按类目列出，库存最多的放在前面。"
    }).json()
    assert r4["result"]["status"] == "partial"
    assert r4["result"]["error"] == "unverified"


def test_find_products_matches_exact_sku_and_respects_budget(tmp_path):
    storage = Storage(tmp_path / "catalog.db")
    retail = Retail(ROOT)
    with storage.connection() as conn:
        result = asyncio.run(retail._search(conn, SHOPPER, {"query": "AR-1301"}))
        assert [item["product_id"] for item in result["products"]] == ["AR-1301"]
        under_budget = asyncio.run(
            retail._search(conn, SHOPPER, {"query": "AR-1301", "max_price_cents": 100})
        )
        assert under_budget["products"] == []
