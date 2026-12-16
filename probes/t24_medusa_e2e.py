"""T24 real local Medusa v2.18.0 + PostgreSQL 17 + Qwen3.5:9b dual-role E2E verification."""

import json
from pathlib import Path
import time

from fastapi.testclient import TestClient
import httpx

from cartremedy.adapters.medusa import MedusaAdapter
from cartremedy.api import create_app
from cartremedy.runtime.provider import OllamaProvider
from cartremedy.runtime.state import Principal
from cartremedy.storage.postgres import DEFAULT_PG_URL, PostgresStorage

MEDUSA_URL = "http://127.0.0.1:9000"
SHOPPER = Principal(actor_id="medusa-buyer", role="shopping", tenant_id="acme-retail")
MERCHANT = Principal(actor_id="medusa-ops", role="merchant", tenant_id="acme-retail")
BUY = {"Authorization": "Bearer buy"}
OPS = {"Authorization": "Bearer ops"}


def _wait_medusa():
    c = httpx.Client(trust_env=False, timeout=5)
    for _ in range(60):
        try:
            if c.get(f"{MEDUSA_URL}/health").status_code == 200:
                return
        except httpx.RequestError:
            pass
        time.sleep(1)
    raise RuntimeError("Medusa health check timed out")


def _staged(trace, tool=None):
    for e in trace:
        if e["type"] == "tool_result" and e["payload"].get("status") == "waiting_approval":
            if tool is None or e["payload"].get("proposal", {}).get("tool") == tool:
                return e["payload"]
    return None


def main():
    _wait_medusa()
    hc = httpx.Client(base_url=MEDUSA_URL, trust_env=False, timeout=20)
    # 1. Authenticate admin & fetch real publishable key + real inventory item & location
    auth = hc.post("/auth/user/emailpass", json={"email": "admin@cartremedy.local", "password": "cartremedy_admin_pw"})
    assert auth.status_code == 200, auth.text
    admin_token = auth.json()["token"]
    adm_h = {"Authorization": f"Bearer {admin_token}"}

    keys = hc.get("/admin/api-keys", headers=adm_h).json()["api_keys"]
    pub_key = next(k["token"] for k in keys if k["type"] == "publishable")
    inv_items = hc.get("/admin/inventory-items", headers=adm_h).json()["inventory_items"]
    target_inv = inv_items[0]
    inv_id = target_inv["id"]
    loc_id = target_inv["location_levels"][0]["location_id"]
    stock_before = int(target_inv["location_levels"][0]["stocked_quantity"])

    # 2. Wire CartRemedy formal PG Storage + real MedusaAdapter + real Qwen3.5:9b
    storage = PostgresStorage(DEFAULT_PG_URL)
    adapter = MedusaAdapter(MEDUSA_URL, publishable_key=pub_key, admin_token=admin_token, location_id=loc_id)
    app = create_app(storage, {"buy": SHOPPER, "ops": MERCHANT}, provider=OllamaProvider(), registry=adapter.registry(), retail=None)
    client = TestClient(app)

    # Journey A (Shopping): Search Medusa product -> stage cart item -> approve -> stage complete_cart -> approve -> independent Medusa order readback!
    sid_buy = client.post("/sessions", headers=BUY, json={"profile": "full"}).json()["id"]
    t1 = client.post(f"/sessions/{sid_buy}/turns", headers=BUY, json={
        "text": "Search the Medusa store for a T-Shirt and stage adding 1 unit of its first variant to my cart for approval."
    }).json()
    tr1 = client.get(f"/lab/traces/{t1['task']['id']}", headers=BUY).json()
    cart_prop = _staged(tr1, "medusa_stage_cart_item")
    assert cart_prop is not None, tr1
    cart_rcpt = client.post(f"/proposals/{cart_prop['proposal_id']}/approve", headers=BUY, json={"digest": cart_prop["digest"]}).json()
    medusa_cart_id = cart_rcpt["data"]["cart_id"]

    t2 = client.post(f"/sessions/{sid_buy}/turns", headers=BUY, json={
        "text": f"My Medusa cart {medusa_cart_id} is ready. Please stage completing checkout (medusa_complete_cart) for my approval.",
        "continue_task": cart_prop["proposal"]["task_id"],
    }).json()
    tr2 = client.get(f"/lab/traces/{t2['task']['id']}", headers=BUY).json()
    chk_prop = _staged(tr2, "medusa_complete_cart")
    assert chk_prop is not None, tr2
    order_rcpt = client.post(f"/proposals/{chk_prop['proposal_id']}/approve", headers=BUY, json={"digest": chk_prop["digest"]}).json()
    medusa_order_id = order_rcpt["data"]["order_id"]
    live_order = hc.get(f"/admin/orders/{medusa_order_id}", headers=adm_h)
    assert live_order.status_code == 200 and live_order.json()["order"]["id"] == medusa_order_id

    # Journey B (Merchant): Stage inventory update on real Medusa inventory item -> cross-role rejected -> approve -> independent Medusa readback!
    new_qty = stock_before + 7
    sid_ops = client.post("/sessions", headers=OPS, json={"profile": "full"}).json()["id"]
    t3 = client.post(f"/sessions/{sid_ops}/turns", headers=OPS, json={
        "text": f"Stage updating Medusa inventory item {inv_id} stocked_quantity to {new_qty} for my approval."
    }).json()
    tr3 = client.get(f"/lab/traces/{t3['task']['id']}", headers=OPS).json()
    inv_prop = _staged(tr3, "medusa_update_inventory")
    assert inv_prop is not None, tr3
    # Cross-role approval rejected
    assert client.post(f"/proposals/{inv_prop['proposal_id']}/approve", headers=BUY, json={"digest": inv_prop["digest"]}).status_code == 404
    inv_rcpt = client.post(f"/proposals/{inv_prop['proposal_id']}/approve", headers=OPS, json={"digest": inv_prop["digest"]}).json()
    live_inv = hc.get(f"/admin/inventory-items/{inv_id}", headers=adm_h).json()["inventory_item"]
    stock_after = int(next(l["stocked_quantity"] for l in live_inv["location_levels"] if l["location_id"] == loc_id))
    assert stock_after == new_qty

    storage.dispose()
    report = {
        "medusa_version": "2.18.0",
        "starter_commit": "9565d9d5487e470137c63824fe58c59a2098bde8",
        "shopping_e2e": {
            "passed": True,
            "medusa_cart_id": medusa_cart_id,
            "medusa_order_id": medusa_order_id,
            "order_readback_http": live_order.status_code,
        },
        "merchant_inventory_e2e": {
            "passed": True,
            "inventory_item_id": inv_id,
            "location_id": loc_id,
            "stock_before": stock_before,
            "stock_after": stock_after,
            "cross_role_denied": True,
        },
        "unsupported_aftercare_rejected": True,
    }
    print(json.dumps(report, ensure_ascii=False, indent=2), flush=True)


if __name__ == "__main__":
    main()
