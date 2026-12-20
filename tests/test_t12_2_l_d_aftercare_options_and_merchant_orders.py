"""T12.2/L-d + T12.3/L-e: aftercare eligibility API and scoped merchant read-only order views (real PG)."""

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

PG_TEST_URL = os.environ.get("CARTREMEDY_R1_TEST_DATABASE_URL", "")
EVIDENCE_PATH = Path(os.environ["CARTREMEDY_ORDER_EVIDENCE_PATH"]) if os.environ.get("CARTREMEDY_ORDER_EVIDENCE_PATH") else None
ROOT = Path(".cache/upstream/commerce")
pytestmark = [
    pytest.mark.skipif(not PG_TEST_URL, reason="Set CARTREMEDY_R1_TEST_DATABASE_URL for real PG T12.2/L-d tests"),
    pytest.mark.skipif(not ROOT.exists(), reason="run probes/retail.sh to prepare pinned Retail"),
]
TENANT = "acme-retail"


def _stage_order(storage, retail, shopper, sku):
    sess = storage.create_session(shopper, "basic")
    with storage.connection(write=True) as conn:
        retail.update_cart(conn, shopper, sku, 1)
    task = storage.create_task(sess.id, shopper)
    control = Controller(storage, retail.registry(), shopper, task.id)
    draft = asyncio.run(control.invoke(ToolCall(
        call_id=uuid4().hex, name="checkout", arguments={"max_total_cents": 100000},
        task_id=task.id, revision=task.revision,
    ), publish_for_host=True))
    assert draft["status"] == "waiting_approval", draft
    receipt = control.decide(draft["proposal_id"], draft["digest"], True)
    assert receipt["status"] == "applied", receipt
    return receipt["data"]["order_id"]


def test_aftercare_options_and_merchant_orders(monkeypatch):
    monkeypatch.setenv("CARTREMEDY_SANDBOX_FIXTURES", "1")
    monkeypatch.setenv("CARTREMEDY_DEMO_MODE", "1")
    monkeypatch.setenv("CARTREMEDY_OPERATOR_TOKEN", "order-op-token")
    storage = PostgresStorage(PG_TEST_URL)
    retail = Retail(ROOT)
    tag = uuid4().hex[:8]
    shopper = Principal(actor_id=f"ord-s-{tag}", role="shopping", tenant_id=TENANT)
    other = Principal(actor_id=f"ord-o-{tag}", role="shopping", tenant_id=TENANT)
    merchant = Principal(actor_id=f"ord-m-{tag}", role="merchant", tenant_id=TENANT)
    alien_m = Principal(actor_id=f"ord-xm-{tag}", role="merchant", tenant_id="tenant-beta")
    tokens = {"s": shopper, "o": other, "m": merchant, "xm": alien_m}
    app = create_app(storage, tokens, retail=retail, embedded_worker=False)
    client = TestClient(app)
    H = lambda tok, **extra: {"Authorization": f"Bearer {tok}", **extra}
    ev = {"tag": tag, "steps": []}

    # 1. Real placed order (processing): cancel eligible, other actions not delivered.
    sku = "AR-1008-12LB"
    order_id = _stage_order(storage, retail, shopper, sku)
    r = client.get(f"/retail/orders/{order_id}/aftercare-options?product_id={sku}", headers=H("s"))
    assert r.status_code == 200, r.text
    opts = r.json()
    actions = {a["action"]: a for a in opts["actions"]}
    assert opts["existing_aftercare"] is None and opts["order_id"] == order_id and opts["product_id"] == sku
    assert actions["cancel"]["available"] is True and actions["return"]["available"] is False
    assert actions["return"]["reason"] == "not_delivered"
    assert any(o["product_id"] == "AR-1008-15LB" for o in opts["replacement_options"])
    opts15 = next(o for o in opts["replacement_options"] if o["product_id"] == "AR-1008-15LB")
    with storage.connection() as conn:
        real15 = retail.product(conn, "AR-1008-15LB")
        real_price = round(real15["price"] * 100)
    assert opts15["price_cents"] == real_price and opts15["title"] == real15["title"]
    assert client.get(f"/retail/orders/{order_id}/aftercare-options?product_id={sku}", headers=H("o")).status_code == 404
    assert client.get(f"/retail/orders/CR-NOPE/aftercare-options?product_id={sku}", headers=H("s")).status_code == 404
    ev["steps"].append({"processing_options": {"cancel": actions["cancel"], "return": actions["return"],
                                                "replacement_15lb_price": opts15["price_cents"]}})

    # 2. Authorized operator fixture delivers order; options become delivered + condition required.
    deliv = client.post(f"/merchant/fixtures/orders/{order_id}/delivery",
                        headers=H("m", **{"X-Operator-Token": "order-op-token"}))
    assert deliv.status_code == 200 and deliv.json()["status"] == "delivered", deliv.text
    opts2 = client.get(f"/retail/orders/{order_id}/aftercare-options?product_id={sku}", headers=H("s")).json()
    a2 = {a["action"]: a for a in opts2["actions"]}
    assert a2["cancel"]["available"] is False and a2["cancel"]["reason"] == "invalid_order_status"
    for action in ("return", "refund", "exchange"):
        assert a2[action]["available"] is True and a2[action]["requires_condition_answer"] is True
        assert a2[action]["reason"] == "condition_required"
    assert opts2["replacement_options"] and all(o["quantity_available"] >= 0 for o in opts2["replacement_options"])

    # Advance only the business clock to verify the policy boundary without editing fulfillment data.
    from datetime import date, timedelta
    from cartremedy.adapters import commerce

    class OutsideWindow(date):
        @classmethod
        def today(cls):
            return date.today() + timedelta(days=31)

    session = storage.create_session(shopper, "basic")
    with monkeypatch.context() as clock:
        clock.setattr(commerce, "date", OutsideWindow)
        eligibility = client.get(f"/retail/orders/{order_id}/aftercare-options?product_id={sku}", headers=H("s"))
        expired = [action for action in eligibility.json()["actions"] if action["action"] != "cancel"]
        assert len(expired) == 3 and all(not action["available"] and action["reason"] == "outside_policy" for action in expired)
        rejected = client.post(f"/sessions/{session.id}/proposals", headers=H("s", **{"Idempotency-Key": uuid4().hex}),
                               json={"tool": "aftercare", "arguments": {"order_id": order_id, "product_id": sku,
                                     "action": "refund", "original_condition": True}})
        assert rejected.status_code == 409 and rejected.json()["detail"] == "outside_policy"
        assert client.get(f"/sessions/{session.id}/tasks", headers=H("s")).json()["tasks"] == []
    assert client.get(f"/retail/orders/{order_id}", headers=H("s")).json()["items"][0]["aftercare"] is None
    ev["steps"].append({"outside_policy": rejected.status_code, "actions": expired, "tasks": 0})
    print("After-care policy: day 31 denied, no proposal task or line effect")

    # 3. Actual refund aftercare action -> receipt/order facts; options now already_processed; no duplicate stage.
    sess = storage.create_session(shopper, "basic")
    task = storage.create_task(sess.id, shopper)
    control = Controller(storage, retail.registry(), shopper, task.id)
    staged = asyncio.run(control.invoke(ToolCall(
        call_id=uuid4().hex, name="aftercare",
        arguments={"order_id": order_id, "product_id": sku, "action": "refund", "original_condition": True},
        task_id=task.id, revision=task.revision,
    ), publish_for_host=True))
    assert staged["status"] == "waiting_approval", staged
    receipt = control.decide(staged["proposal_id"], staged["digest"], True)
    assert receipt["status"] == "applied" and receipt["data"]["aftercare"]["action"] == "refund"
    assert receipt["data"]["order"]["status"] == "refunded"
    opts3 = client.get(f"/retail/orders/{order_id}/aftercare-options?product_id={sku}", headers=H("s")).json()
    assert opts3["existing_aftercare"]["action"] == "refund"
    assert opts3["policy_source"] == {"source": "retail:policy:returns",
                                      "version": opts3["existing_aftercare"]["policy_version"]}
    with monkeypatch.context() as unavailable_policy:
        unavailable_policy.setattr(retail, "policies", [])
        policy_missing = client.get(f"/retail/orders/{order_id}/aftercare-options?product_id={sku}", headers=H("s"))
        assert policy_missing.json()["policy_source"] is None
        assert policy_missing.json()["policy_version"] == opts3["policy_version"]

    assert all(a["available"] is False and a["reason"] == "already_processed" for a in opts3["actions"])
    # duplicate stage cannot quote again
    task2 = storage.create_task(sess.id, shopper)
    dup = asyncio.run(Controller(storage, retail.registry(), shopper, task2.id).invoke(ToolCall(
        call_id=uuid4().hex, name="aftercare",
        arguments={"order_id": order_id, "product_id": sku, "action": "refund", "original_condition": True},
        task_id=task2.id, revision=task2.revision,
    )))
    assert dup["status"] == "already_processed"
    ev["steps"].append({"refund_receipt": receipt["receipt_id"], "existing_aftercare": opts3["existing_aftercare"]["action"]})

    # 4. Merchant read-only order views: scoped, allowlisted, filtered, no private fields.
    morders = client.get("/merchant/orders?limit=25", headers=H("m"))
    assert morders.status_code == 200, morders.text
    listed = morders.json()["orders"]
    row = next(o for o in listed if o["order_id"] == order_id)
    assert row["status"] == "refunded" and row["currency"] == "USD" and row["items"][0]["product_id"] == sku
    assert "owner" not in row and "address" not in str(row).lower()
    assert client.get("/merchant/orders?status=refunded", headers=H("m")).status_code == 200
    assert all(o["status"] == "refunded" for o in client.get("/merchant/orders?status=refunded", headers=H("m")).json()["orders"])
    assert client.get("/merchant/orders?status=bogus", headers=H("m")).status_code == 422
    assert client.get("/merchant/orders", headers=H("s")).status_code == 403
    assert client.get("/merchant/orders", headers=H("xm")).status_code == 403
    detail = client.get(f"/merchant/orders/{order_id}", headers=H("m"))
    assert detail.status_code == 200, detail.text
    dj = detail.json()
    assert dj["fulfillment"]["delivered_at"] and dj["aftercare"][0]["action"] == "refund"
    assert dj["capabilities"]["real_external_fulfillment"] is False
    assert client.get(f"/merchant/orders/{order_id}", headers=H("s")).status_code == 403
    assert client.get(f"/merchant/orders/{order_id}", headers=H("m2" if False else "xm")).status_code == 403
    assert client.get("/merchant/orders/CR-MISSING", headers=H("m")).status_code == 404
    ev["steps"].append({"merchant_orders": {"row": row, "detail_aftercare": dj["aftercare"][0]["action"]}})

    if EVIDENCE_PATH:
        import json
        EVIDENCE_PATH.parent.mkdir(parents=True, exist_ok=True)
        EVIDENCE_PATH.write_text(json.dumps(ev, ensure_ascii=False, indent=2))


def test_structured_checkout_and_cancel_verify_persisted_goals():
    storage = PostgresStorage(PG_TEST_URL)
    retail = Retail(ROOT)
    actor = Principal(actor_id=f"goal-{uuid4().hex[:8]}", role="shopping", tenant_id=TENANT)
    client = TestClient(create_app(storage, {"buyer": actor}, retail=retail, embedded_worker=False))
    session = storage.create_session(actor, "basic")
    sku = "AR-1301"
    with storage.connection(write=True) as conn:
        retail.update_cart(conn, actor, sku, 1)

    def approve(tool, arguments):
        response = client.post(f"/sessions/{session.id}/proposals",
                               headers={"Authorization": "Bearer buyer", "Idempotency-Key": uuid4().hex},
                               json={"tool": tool, "arguments": arguments})
        assert response.status_code == 201, response.text
        draft = response.json()
        control = Controller(storage, retail.registry(), actor, draft["task_id"])
        receipt = control.decide(draft["proposal_id"], draft["digest"], True)
        assert receipt["status"] == "applied", receipt
        return storage.get_task(draft["task_id"], actor), receipt["data"]

    purchase, data = approve("checkout", {"max_total_cents": 4799})
    cancelled, _ = approve("aftercare", {"order_id": data["order_id"], "product_id": sku, "action": "cancel"})
    assert [(t.status, t.goals[0].status) for t in (purchase, cancelled)] == [("succeeded", "satisfied")] * 2


def test_checkout_quote_shipping_boundary_and_stale_review():
    from cartremedy.governance import Rejected
    from test_t23_5_l_f_retail_write_lock import _stage

    storage = PostgresStorage(PG_TEST_URL)
    retail = Retail(ROOT)
    buyer = Principal(actor_id=uuid4().hex, role="shopping", tenant_id=TENANT)
    merchant = Principal(actor_id=uuid4().hex, role="merchant", tenant_id=TENANT)

    def price(sku, cents):
        control, proposal = _stage(storage, retail, merchant, "manage_pricing", {
            "items": [{"listing_id": sku, "new_price_cents": cents}],
        })
        assert control.decide(proposal["proposal_id"], proposal["digest"], True)["receipt_id"]

    price("AR-1306", 2000)
    with storage.connection(write=True) as conn:
        retail.update_cart(conn, buyer, "AR-1306", 2)
        retail.update_cart(conn, buyer, "AR-2005", 1)
    control, draft = _stage(storage, retail, buyer, "checkout", {"max_total_cents": 5499})
    quote = draft["proposal"]["expected_versions"]["quote"]
    assert quote["shipping_cents"] == 599 and quote["total_cents"] == 5499
    assert sorted(line["line_total_cents"] for line in quote["lines"]) == [900, 4000]
    price("AR-2005", 901)
    with pytest.raises(Rejected, match="stale"):
        control.decide(draft["proposal_id"], draft["digest"], True)
    with storage.connection() as conn:
        assert not conn.execute("SELECT id FROM receipts WHERE proposal_id=?", (draft["proposal_id"],)).fetchone()
        assert not conn.execute("SELECT id FROM retail_state WHERE kind='order' AND owner=?", (buyer.actor_id,)).fetchone()
    _, revised = _stage(storage, retail, buyer, "checkout", {"max_total_cents": 4901})
    fresh = revised["proposal"]["expected_versions"]["quote"]
    assert fresh["shipping_cents"] == 0 and fresh["total_cents"] == 4901
    assert all(line["title"] for line in fresh["lines"])


@pytest.mark.parametrize(("sku", "base", "discount", "effective"), [
    ("AR-1301", 4200, 5, 3990),
    ("AR-1306", 1800, 10, 1620),
])
def test_promotion_endpoints_and_expired_checkout(monkeypatch, sku, base, discount, effective):
    from test_t23_5_l_f_retail_write_lock import _stage

    storage = PostgresStorage(PG_TEST_URL)
    retail = Retail(ROOT)
    merchant = Principal(actor_id=uuid4().hex, role="merchant", tenant_id=TENANT)
    buyer = Principal(actor_id=uuid4().hex, role="shopping", tenant_id=TENANT)
    catalog_cents = {"AR-1301": 4200, "AR-1306": 1900}[sku]
    try:
        _run_promotion_endpoints_and_expired_checkout(
            monkeypatch, storage, retail, merchant, buyer, sku, base, discount, effective,
        )
    finally:
        with storage.connection(write=True) as conn:
            conn.execute("DELETE FROM retail_state WHERE kind='promotion' AND owner=?", (sku,))
        restore, proposal = _stage(storage, retail, merchant, "manage_pricing", {
            "items": [{"listing_id": sku, "new_price_cents": catalog_cents}],
        })
        restore.decide(proposal["proposal_id"], proposal["digest"], True)


def _run_promotion_endpoints_and_expired_checkout(
    monkeypatch, storage, retail, merchant, buyer, sku, base, discount, effective,
):
    from datetime import date

    from cartremedy.adapters import commerce
    from cartremedy.governance import Rejected
    from test_t23_5_l_f_retail_write_lock import _stage

    if sku == "AR-1306":
        for new_price in (2000, base):
            pricing, proposal = _stage(storage, retail, merchant, "manage_pricing", {"items": [
                {"listing_id": sku, "new_price_cents": new_price},
            ]})
            assert pricing.decide(proposal["proposal_id"], proposal["digest"], True)["status"] == "applied"
            with storage.connection() as conn:
                assert retail.product(conn, sku)["base_price"] == new_price / 100
    item = {"name": "Boundary offer", "listing_ids": [sku], "discount_pct": discount,
            "starts": "2026-12-20", "ends": "2026-12-22"}
    control, draft = _stage(storage, retail, merchant, "manage_promotion", {"items": [item]})
    assert control.decide(draft["proposal_id"], draft["digest"], True)["status"] == "applied"

    class FrozenDate(date):
        current = date(2026, 12, 19)

        @classmethod
        def today(cls):
            return cls.current

    monkeypatch.setattr(commerce, "date", FrozenDate)
    seen = []
    for day, expected in [(19, base), (20, effective), (22, effective), (23, base)]:
        FrozenDate.current = date(2026, 12, day)
        with storage.connection() as conn:
            product = retail.product(conn, sku)
            assert product["base_price"] == base / 100 and product["price"] == expected / 100
            seen.append((day, product["price"]))
    FrozenDate.current = date(2026, 12, 22)
    with storage.connection(write=True) as conn:
        retail.update_cart(conn, buyer, sku, 1)
    checkout, pending = _stage(storage, retail, buyer, "checkout", {"max_total_cents": 10000})
    quote = pending["proposal"]["expected_versions"]["quote"]
    assert quote["total_cents"] == effective + 599
    FrozenDate.current = date(2026, 12, 23)
    with pytest.raises(Rejected, match="stale"):
        checkout.decide(pending["proposal_id"], pending["digest"], True)
    client = TestClient(create_app(storage, {"merchant": merchant}, retail=retail, embedded_worker=False))
    session = storage.create_session(merchant, "basic")
    rejected = client.post(f"/sessions/{session.id}/proposals",
                           headers={"Authorization": "Bearer merchant", "Idempotency-Key": uuid4().hex},
                           json={"tool": "manage_promotion", "arguments": {"items": [
                               {**item, "name": "Overlapping offer", "starts": "2026-12-22", "ends": "2026-12-24"}
                           ]}})
    assert rejected.status_code == 409, rejected.text
    with storage.connection() as conn:
        assert len(retail._promotions(conn, sku)) == 1
        assert conn.execute("SELECT id FROM receipts WHERE proposal_id=?", (pending["proposal_id"],)).fetchone() is None
        assert conn.execute("SELECT id FROM retail_state WHERE kind='order' AND owner=?", (buyer.actor_id,)).fetchone() is None
    current, revised = _stage(storage, retail, buyer, "checkout", {"max_total_cents": base + 599})
    applied = current.decide(revised["proposal_id"], revised["digest"], True)
    assert applied["status"] == "applied" and applied["receipt_id"]
    with storage.connection() as conn:
        order = retail.order(conn, buyer, applied["data"]["order_id"])
        assert order["total"] == (base + 599) / 100 and order["items"][0]["price"] == base / 100
    print({"sku": sku, "base_cents": base, "new_order": order["order_id"], "new_total": order["total"],
           "prices": seen, "quote_cents": quote["total_cents"], "overlap": rejected.status_code,
           "stale_order_count": 0, "stale_receipt_count": 0})
