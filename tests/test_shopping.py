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
    with Storage(tmp_path / "variant-evidence.db").connection() as conn:
        yoga = retail._product_tool(conn, SHOPPER, {"product_id": "AR-1301"})
        live = retail.product(conn, "AR-1301")
    assert yoga["short_description"] == live["short_description"]
    assert yoga["short_description"]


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


def test_catalog_verifier_rejects_swapped_prices_and_accepts_exact_unbudgeted_fact(tmp_path):
    from cartremedy.verification import CatalogGoal, business_goal, infer_read_goal

    storage = Storage(tmp_path / "catalog-facts.db")
    retail = Retail(ROOT)
    import json
    records = [{"product_id": "AR-1301", "price": 42}, {"product_id": "AR-1304", "price": 29}]
    history = [{"role": "tool", "tool_name": "find_products",
                "content": json.dumps({"status": "ok", "data": {"products": records}})},
               {"role": "assistant", "content": "AR-1301: $29; AR-1304: $42"}]
    recommended = business_goal(CatalogGoal(kind="catalog", max_price_cents=5000), storage, retail, SHOPPER)
    assert not asyncio.run(recommended(history))
    history[-1]["content"] = "AR-1301: $42; AR-1304: $29"
    assert asyncio.run(recommended(history))
    exact = infer_read_goal("What is the current price of AR-1301?", SHOPPER, [])
    assert exact is not None and exact.kind == "exact_catalog_fact"
    verify = business_goal(exact, storage, retail, SHOPPER)
    history[-1]["content"] = "AR-1301 is $42.00."
    assert asyncio.run(verify(history))
    assert not asyncio.run(verify(history[-1:]))
    records[0]["price"] = 40
    history[0]["content"] = json.dumps({"status": "ok", "data": {"products": records}})
    assert not asyncio.run(verify(history))


def test_catalog_compare_verifier_requires_live_descriptions(tmp_path):
    from cartremedy.verification import CatalogCompareGoal, business_goal, infer_read_goal
    import json

    storage = Storage(tmp_path / "compare-facts.db")
    retail = Retail(ROOT)
    text = (
        "Search the product catalog separately for exact SKUs AR-1301 and AR-1304. "
        "Compare their catalog descriptions only. Do not buy or change my cart."
    )
    goal = infer_read_goal(text, SHOPPER, [])
    assert isinstance(goal, CatalogCompareGoal)
    verify = business_goal(goal, storage, retail, SHOPPER)
    with storage.connection() as conn:
        left = retail.product(conn, "AR-1301")
        right = retail.product(conn, "AR-1304")
    history = [
        {"role": "tool", "tool_name": "get_product", "content": json.dumps({"status": "ok", "data": {
            "product_id": "AR-1301", "title": left["title"], "price": left["price"],
            "in_stock": left["in_stock"], "short_description": left["short_description"], "variants": [],
        }})},
        {"role": "tool", "tool_name": "get_product", "content": json.dumps({"status": "ok", "data": {
            "product_id": "AR-1304", "title": right["title"], "price": right["price"],
            "in_stock": right["in_stock"], "short_description": right["short_description"], "variants": [],
        }})},
        {"role": "assistant", "content": (
            f"AR-1301 description: {left['short_description']}\n"
            f"AR-1304 description: {right['short_description']}"
        )},
    ]
    assert asyncio.run(verify(history))
    history[-1]["content"] = "AR-1301 and AR-1304 are both in stock."
    assert not asyncio.run(verify(history))
    history[-1]["content"] = f"AR-1301 description: {left['short_description']}"
    assert not asyncio.run(verify(history))


def test_exact_catalog_fact_accepts_split_sentence_price_and_stock(tmp_path):
    from cartremedy.verification import ExactCatalogFactGoal, business_goal, infer_read_goal
    import json

    storage = Storage(tmp_path / "fact-split.db")
    retail = Retail(ROOT)
    sku = "AR-1106"
    goal = infer_read_goal(f"What is the current price and stock of {sku}? Do not buy.", SHOPPER, [])
    assert isinstance(goal, ExactCatalogFactGoal) and goal.product_id == sku
    verify = business_goal(goal, storage, retail, SHOPPER)
    with storage.connection() as conn:
        real = retail.product(conn, sku)
    tool = {"role": "tool", "tool_name": "get_product", "content": json.dumps(
        {"status": "ok", "data": {
            "product_id": sku, "title": real["title"], "price": real["price"],
            "in_stock": real["in_stock"], "variants": [],
        }})}
    avail = "in stock" if real["in_stock"] else "out of stock"
    split = {"role": "assistant", "content": (
        f"{sku} is the {real['title']}. It's currently priced at ${real['price']:.2f} and is {avail}."
    )}
    assert asyncio.run(verify([tool, split]))
    wrong_price = {"role": "assistant", "content": (
        f"{sku} is the {real['title']}. It's currently priced at $1.00 and is {avail}."
    )}
    assert not asyncio.run(verify([tool, wrong_price]))
    missing_stock = {"role": "assistant", "content": f"{sku} is currently priced at ${real['price']:.2f}."}
    assert not asyncio.run(verify([tool, missing_stock]))


def test_exact_catalog_fact_matrix_variant_stock_missing_evidence_and_multi_claim(tmp_path):
    from cartremedy.verification import ExactCatalogFactGoal, business_goal, infer_read_goal
    import json

    storage = Storage(tmp_path / "fact-matrix.db")
    retail = Retail(ROOT)
    variant = "AR-1008-12LB"
    goal = infer_read_goal(f"What is the price and stock of {variant}?", SHOPPER, [])
    assert isinstance(goal, ExactCatalogFactGoal) and goal.product_id == variant
    assert set(goal.requested_fields) == {"price", "in_stock"}
    verify = business_goal(goal, storage, retail, SHOPPER)
    with storage.connection() as conn:
        real = retail.product(conn, variant)
    price = f"${real['price']:.2f}"
    avail = "In stock" if real["in_stock"] else "Out of stock"
    with storage.connection() as conn:
        mother = retail.product(conn, "AR-1008")
    variant_row = next(v for v in mother["variants"] if v["product_id"] == variant)
    # Real get_product on a variant returns the mother root plus its variants list (upstream shape).
    good_tool = {"role": "tool", "tool_name": "get_product", "content": json.dumps(
        {"status": "ok", "data": {
            "product_id": mother["product_id"], "title": mother["title"],
            "price": mother["price"], "in_stock": mother["in_stock"],
            "variants": [{"product_id": variant, "price": variant_row["price"], "in_stock": variant_row["in_stock"]}],
        }})}
    good_answer = {"role": "assistant", "content": f"{variant}: {price}, {avail}."}
    assert asyncio.run(verify([good_tool, good_answer]))
    # Wrong field value / wrong SKU / missing required field are unverified.
    assert not asyncio.run(verify([good_tool, {"role": "assistant", "content": f"{variant}: {price}."}]))
    assert not asyncio.run(verify([good_tool, {"role": "assistant", "content": "AR-1301: $1.00, In stock."}]))
    # Missing tool evidence cannot be replaced by answer text alone.
    assert not asyncio.run(verify([good_answer]))
    # Tool evidence for another SKU cannot verify the requested target.
    other_tool = {"role": "tool", "tool_name": "get_product", "content": json.dumps(
        {"status": "ok", "data": {"product_id": "AR-1301", "title": "lamp", "price": 42, "in_stock": True, "variants": []}})}
    assert not asyncio.run(verify([other_tool, good_answer]))
    # Stale observed price (differs from current DB) is rejected even if answer matches DB.
    stale_tool = {"role": "tool", "tool_name": "get_product", "content": json.dumps(
        {"status": "ok", "data": {
            "product_id": mother["product_id"], "title": mother["title"],
            "price": mother["price"], "in_stock": mother["in_stock"],
            "variants": [{"product_id": variant, "price": variant_row["price"] + 1,
                          "in_stock": variant_row["in_stock"]}],
        }})}
    assert not asyncio.run(verify([stale_tool, good_answer]))
    # Multi-SKU answer with one swapped/wrong displayed pair fails overall.
    records = [{"product_id": "AR-1301", "price": 42, "in_stock": True},
               {"product_id": "AR-1304", "price": 29, "in_stock": True}]
    catalog_goal = infer_read_goal("Recommend in-stock products under $50 (show prices).", SHOPPER,
                                   [__import__("cartremedy.runtime.state", fromlist=["Constraint"]).Constraint(
                                       id="b", source_message_id="b", text="$50", kind="hard",
                                       predicate={"usd_budget_cents": 5000})])
    if catalog_goal is not None:
        verify_catalog = business_goal(catalog_goal, storage, retail, SHOPPER)
        tool = {"role": "tool", "tool_name": "recommend_products",
                "content": json.dumps({"status": "ok", "data": {"products": records}})}
        assert not asyncio.run(verify_catalog([tool, {"role": "assistant", "content": "AR-1301: $29; AR-1304: $42"}]))
        assert asyncio.run(verify_catalog([tool, {"role": "assistant", "content": "AR-1301: $42; AR-1304: $29"}]))


def test_exact_catalog_fact_matrix_variant_stock_missing_evidence_and_multi_claim(tmp_path):
    from cartremedy.verification import ExactCatalogFactGoal, business_goal, infer_read_goal
    import json

    storage = Storage(tmp_path / "fact-matrix.db")
    retail = Retail(ROOT)
    variant = "AR-1008-12LB"
    goal = infer_read_goal(f"What is the price and stock of {variant}?", SHOPPER, [])
    assert isinstance(goal, ExactCatalogFactGoal) and goal.product_id == variant
    assert set(goal.requested_fields) == {"price", "in_stock"}
    verify = business_goal(goal, storage, retail, SHOPPER)
    with storage.connection() as conn:
        real = retail.product(conn, variant)
    price = f"${real['price']:.2f}"
    avail = "In stock" if real["in_stock"] else "Out of stock"
    with storage.connection() as conn:
        mother = retail.product(conn, "AR-1008")
    variant_row = next(v for v in mother["variants"] if v["product_id"] == variant)
    # Real get_product on a variant returns the mother root plus its variants list (upstream shape).
    good_tool = {"role": "tool", "tool_name": "get_product", "content": json.dumps(
        {"status": "ok", "data": {
            "product_id": mother["product_id"], "title": mother["title"],
            "price": mother["price"], "in_stock": mother["in_stock"],
            "variants": [{"product_id": variant, "price": variant_row["price"], "in_stock": variant_row["in_stock"]}],
        }})}
    good_answer = {"role": "assistant", "content": f"{variant}: {price}, {avail}."}
    assert asyncio.run(verify([good_tool, good_answer]))
    # Wrong field value / wrong SKU / missing required field are unverified.
    assert not asyncio.run(verify([good_tool, {"role": "assistant", "content": f"{variant}: {price}."}]))
    assert not asyncio.run(verify([good_tool, {"role": "assistant", "content": "AR-1301: $1.00, In stock."}]))
    # Missing tool evidence cannot be replaced by answer text alone.
    assert not asyncio.run(verify([good_answer]))
    # Tool evidence for another SKU cannot verify the requested target.
    other_tool = {"role": "tool", "tool_name": "get_product", "content": json.dumps(
        {"status": "ok", "data": {"product_id": "AR-1301", "title": "lamp", "price": 42, "in_stock": True, "variants": []}})}
    assert not asyncio.run(verify([other_tool, good_answer]))
    # Stale observed price (differs from current DB) is rejected even if answer matches DB.
    stale_tool = {"role": "tool", "tool_name": "get_product", "content": json.dumps(
        {"status": "ok", "data": {
            "product_id": mother["product_id"], "title": mother["title"],
            "price": mother["price"], "in_stock": mother["in_stock"],
            "variants": [{"product_id": variant, "price": variant_row["price"] + 1,
                          "in_stock": variant_row["in_stock"]}],
        }})}
    assert not asyncio.run(verify([stale_tool, good_answer]))
    # Multi-SKU answer with one swapped/wrong displayed pair fails overall.
    records = [{"product_id": "AR-1301", "price": 42, "in_stock": True},
               {"product_id": "AR-1304", "price": 29, "in_stock": True}]
    catalog_goal = infer_read_goal("Recommend in-stock products under $50 (show prices).", SHOPPER,
                                   [__import__("cartremedy.runtime.state", fromlist=["Constraint"]).Constraint(
                                       id="b", source_message_id="b", text="$50", kind="hard",
                                       predicate={"usd_budget_cents": 5000})])
    if catalog_goal is not None:
        verify_catalog = business_goal(catalog_goal, storage, retail, SHOPPER)
        tool = {"role": "tool", "tool_name": "recommend_products",
                "content": json.dumps({"status": "ok", "data": {"products": records}})}
        assert not asyncio.run(verify_catalog([tool, {"role": "assistant", "content": "AR-1301: $29; AR-1304: $42"}]))
        assert asyncio.run(verify_catalog([tool, {"role": "assistant", "content": "AR-1301: $42; AR-1304: $29"}]))


def test_catalog_recommendation_keeps_hard_budget_with_saved_preference(tmp_path):
    import json

    from fastapi.testclient import TestClient

    from cartremedy.api import create_app
    from cartremedy.runtime.provider import ModelResponse, ProposedCall

    class ScriptedProvider:
        def __init__(self):
            self.requests = []

        async def complete(self, request):
            self.requests.append(request)
            if len(self.requests) == 1:
                # The preferred item is deliberately over the user's hard limit.
                return ModelResponse(calls=[
                    ProposedCall(name="find_products", arguments={"query": "AR-1301", "max_price_cents": 9999}),
                    ProposedCall(name="find_products", arguments={"query": "AR-2009", "max_price_cents": 9999}),
                ])
            tools = [json.loads(item["content"]) for item in request.messages if item["role"] == "tool"]
            assert tools[0]["data"]["products"] == []
            assert [row["product_id"] for row in tools[1]["data"]["products"]] == ["AR-2009"]
            return ModelResponse(content="AR-2009: $7.00")

    storage = Storage(tmp_path / "preference-budget.db")
    retail = Retail(ROOT)
    provider = ScriptedProvider()
    headers = {"Authorization": "Bearer buyer"}
    with TestClient(create_app(storage, {"buyer": SHOPPER}, provider=provider, retail=retail)) as client:
        preference = client.put("/retail/memory/preferred_item", headers=headers,
                                json={"value": "AR-1301", "confirmed": True})
        assert preference.status_code == 200
        session = client.post("/sessions", headers=headers, json={"profile": "full"}).json()
        reply = client.post(f"/sessions/{session['id']}/turns", headers=headers,
                            json={"text": "Recommend in-stock products under $15 per item. Give SKU and price."})
        assert reply.status_code == 201
        assert reply.json()["result"]["status"] == "succeeded"
        assert "preferred_item" in json.dumps(provider.requests[0].messages)
        assert "Keep prices and stock claims" in json.dumps(provider.requests[0].messages)
        assert "Start directly with the first SKU. Omit headings, introductions, and summaries." in json.dumps(provider.requests[-1].messages)
        assert client.get("/retail/cart", headers=headers).json()["items"] == []


def test_recommend_products_falls_back_when_embedding_unavailable(tmp_path, monkeypatch):
    from cartremedy.ollama import ProviderError

    async def missing_embed(texts, url=None, *, storage=None):
        raise ProviderError("local_embedding_unavailable")

    monkeypatch.setattr("cartremedy.adapters.commerce.embed", missing_embed)
    storage = Storage(tmp_path / "recommend-fallback.db")
    retail = Retail(ROOT)
    with storage.connection() as conn:
        grocery = asyncio.run(
            retail._recommend(conn, SHOPPER, {"query": "grocery", "max_price_cents": 1500}, storage=storage)
        )
        generic = asyncio.run(
            retail._recommend(conn, SHOPPER, {"query": "products", "max_price_cents": 1500}, storage=storage)
        )
        yoga = asyncio.run(
            retail._recommend(conn, SHOPPER, {"query": "yoga mat"}, storage=storage)
        )
        empty = asyncio.run(
            retail._recommend(conn, SHOPPER, {"query": "", "max_price_cents": 1500}, storage=storage)
        )
    grocery_ids = [item["product_id"] for item in grocery["products"]]
    generic_ids = [item["product_id"] for item in generic["products"]]
    yoga_ids = [item["product_id"] for item in yoga["products"]]
    assert grocery_ids
    assert all(item["in_stock"] and item["price"] <= 15 for item in grocery["products"])
    assert generic_ids
    assert all(item["in_stock"] and item["price"] <= 15 for item in generic["products"])
    assert yoga_ids == ["AR-1301"]
    assert grocery["source"] == "retail:catalog"
    assert generic.get("fallback") == "lexical_budget"
    assert empty["products"]
    assert all(item["in_stock"] and item["price"] <= 15 for item in empty["products"])


def test_approved_merchant_write_succeeds_when_request_goal_has_empty_predicate(tmp_path):
    from cartremedy.runtime.state import Goal

    storage = Storage(tmp_path / "merchant-write-goal.db")
    retail = Retail(ROOT)
    merchant = Principal(actor_id="demo-operator", role="merchant", tenant_id="acme-retail")
    session = storage.create_session(merchant)
    task = storage.create_task(session.id, merchant)
    goal = Goal(
        id="price-goal", source_message_id="price-goal",
        text="Change the base price of listing AR-2002 to 6.50 dollars.",
        target_ref="AR-2002",
    )
    storage.checkpoint(task.model_copy(update={"goals": [goal]}), merchant, "goal", "intent_updated")
    control = Controller(storage, retail.registry(), merchant, task.id)
    current = storage.get_task(task.id, merchant)
    draft = asyncio.run(control.invoke(ToolCall(
        call_id="price", name="manage_pricing",
        arguments={"items": [{"listing_id": "AR-2002", "new_price_cents": 650}]},
        task_id=task.id, revision=current.revision,
    ), publish_for_host=True))
    assert draft["status"] == "waiting_approval"
    receipt = control.decide(draft["proposal_id"], draft["digest"], True)
    assert receipt["status"] == "applied"
    after = storage.get_task(task.id, merchant)
    assert after.status == "succeeded"
    assert after.goals[0].status == "satisfied"
    with storage.connection() as conn:
        assert retail.product(conn, "AR-2002")["base_price"] == 6.5


def test_order_lookup_verifier_accepts_live_status_case_and_requires_latest_order(tmp_path):
    import json

    from cartremedy.verification import OrderLookupGoal, business_goal, infer_read_goal

    storage = Storage(tmp_path / "order-lookup.db")
    retail = Retail(ROOT)
    goal = infer_read_goal(
        "Show my most recent order status, items, and the current return policy source. Do not change anything.",
        SHOPPER, [],
    )
    assert isinstance(goal, OrderLookupGoal)
    assert goal.latest is True
    with storage.connection() as conn:
        orders = retail.orders(conn, SHOPPER)
    newest = orders[0]
    older = orders[1]
    verify = business_goal(goal, storage, retail, SHOPPER)
    history = [
        {"role": "tool", "tool_name": "list_orders",
         "content": json.dumps({"status": "ok", "data": {"orders": orders[:2]}})},
        {"role": "assistant", "content": f"Most recent order {older['order_id']} is {older['status'].title()}."},
    ]
    assert not asyncio.run(verify(history))
    history[-1]["content"] = f"Most recent order {newest['order_id']} is {newest['status'].title()}."
    assert goal.require_policy is True
    assert not asyncio.run(verify(history))
    history.insert(0, {
        "role": "tool", "tool_name": "search_policy",
        "content": json.dumps({"status": "ok", "data": {"policies": [{
            "policy_id": "returns", "source": "retail:policy:returns", "title": "Returns & refunds",
            "version": retail.policy_digest,
        }]}}),
    })
    history[-1]["content"] = (
        f"Most recent order {newest['order_id']} is {newest['status'].title()}. "
        f"Return policy source: retail:policy:returns version {retail.policy_digest}."
    )
    assert asyncio.run(verify(history))


def test_retrieve_policy_falls_back_to_lexical_search_when_embedding_unavailable(tmp_path, monkeypatch):
    import json

    from cartremedy.ollama import ProviderError

    async def missing_embed(texts, url=None, *, storage=None):
        raise ProviderError("local_embedding_unavailable")

    monkeypatch.setattr("cartremedy.adapters.commerce.embed", missing_embed)
    storage = Storage(tmp_path / "policy-fallback.db")
    retail = Retail(ROOT)
    with storage.connection() as conn:
        result = asyncio.run(retail._hybrid_policy(conn, SHOPPER, {"query": "return policy"}, storage=storage))
    assert result["policies"]
    assert any("return" in json.dumps(item).lower() or item.get("id") == "returns" or item.get("policy_id") == "returns"
               for item in result["policies"])
    assert result.get("fallback") == "lexical"
