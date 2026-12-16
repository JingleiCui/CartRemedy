"""T28 real local Qwen3.5:9b verification for the remaining 5 business journeys (S2, S7, M2, M4+cross-end, M5)."""

from datetime import date, timedelta
import json
from pathlib import Path
import tempfile

from fastapi.testclient import TestClient

from cartremedy.adapters.commerce import Retail
from cartremedy.api import create_app
from cartremedy.context import Memory
from cartremedy.events import RetailEvents
from cartremedy.runtime.provider import OllamaProvider
from cartremedy.runtime.state import Principal
from cartremedy.storage import Storage

ROOT = Path(__file__).resolve().parents[1] / ".cache/upstream/commerce"
SHOPPER = Principal(actor_id="alice", role="shopping", tenant_id="acme-retail")
MERCHANT = Principal(actor_id="ops", role="merchant", tenant_id="acme-retail")
BUY = {"Authorization": "Bearer buy"}
OPS = {"Authorization": "Bearer ops"}


def _staged(trace, tool_name=None):
    for e in trace:
        if e["type"] == "tool_result" and e["payload"].get("status") == "waiting_approval":
            if tool_name is None or e["payload"].get("proposal", {}).get("tool") == tool_name:
                return e["payload"]
    return None


def main():
    results = {}
    with tempfile.TemporaryDirectory(prefix="cartremedy-t28-") as tmp:
        storage = Storage(Path(tmp) / "t28.db")
        retail = Retail(ROOT)
        app = create_app(storage, {"buy": SHOPPER, "ops": MERCHANT}, provider=OllamaProvider(), retail=retail)
        client = TestClient(app)
        events = RetailEvents(storage, retail)

        # 1. S2: Cross-session preference personalization + delete
        mem = Memory(storage)
        mem.save(SHOPPER, "material_preference", "eco-friendly", source="user", confirmed=True)
        sid_s2 = client.post("/sessions", headers=BUY, json={"profile": "full"}).json()["id"]
        t_s2 = client.post(f"/sessions/{sid_s2}/turns", headers=BUY, json={
            "text": "请结合我的偏好，推荐一款现货瑜伽垫，说明价格和特点。"
        }).json()
        tr_s2 = client.get(f"/lab/traces/{t_s2['task']['id']}", headers=BUY).json()
        s2_ok = ("AR-1301" in t_s2["result"]["answer"] or "Yoga Mat" in t_s2["result"]["answer"]) and "42" in t_s2["result"]["answer"]
        mem.delete(SHOPPER, "material_preference")
        s2_deleted = mem.list(SHOPPER) == {}
        results["S2"] = {"passed": s2_ok and s2_deleted, "calls": [e["payload"]["name"] for e in tr_s2 if e["type"] == "tool_call"],
                         "deleted": s2_deleted, "answer": t_s2["result"]["answer"][:200]}

        # 2. S7: Proactive stock alert subscription -> merchant restock -> deduplicated notification
        sid_s7 = client.post("/sessions", headers=BUY, json={"profile": "full"}).json()["id"]
        t_s7 = client.post(f"/sessions/{sid_s7}/turns", headers=BUY, json={
            "text": "商品 AR-1002 目前缺货，请帮我订阅它的到货提醒（stock alert）。"
        }).json()
        subs = events.subscriptions(SHOPPER)
        with storage.connection(write=True) as conn:
            store, merch = retail.snapshot(conn)
            retail._stock_change(conn, store, merch, "AR-1002", 2)
            events.publish(conn, "restocked", "AR-1002")
        consumed = events.consume()
        notifs = events.notifications(SHOPPER)
        s7_ok = len(subs) >= 1 and subs[0]["product_id"] == "AR-1002" and consumed >= 1 and len(notifs) == 1
        results["S7"] = {"passed": s7_ok, "subscriptions": len(subs), "consumed": consumed, "notifications": len(notifs)}

        # 3. M2: Listing description update -> approval -> shopper reads updated description
        sid_m2 = client.post("/sessions", headers=OPS, json={"profile": "full"}).json()["id"]
        t_m2 = client.post(f"/sessions/{sid_m2}/turns", headers=OPS, json={
            "text": "请把商品 AR-1804 的英文短描述（short_description）修改为 'Ergonomic memory foam travel pillow with washable cover.'，先提交审核预览。"
        }).json()
        tr_m2 = client.get(f"/lab/traces/{t_m2['task']['id']}", headers=OPS).json()
        draft_m2 = _staged(tr_m2, "update_listing")
        m2_ok = False
        if draft_m2:
            app_m2 = client.post(f"/proposals/{draft_m2['proposal_id']}/approve", headers=OPS, json={"digest": draft_m2["digest"]})
            live_m2 = client.get("/retail/catalog/AR-1804", headers=BUY).json()
            m2_ok = app_m2.status_code == 200 and "washable cover" in (live_m2.get("short_description") or "").lower()
        results["M2"] = {"passed": m2_ok, "staged": bool(draft_m2), "status": t_m2["result"]["status"],
                         "calls": [e["payload"]["name"] for e in tr_m2 if e["type"] == "tool_call"]}

        # 4. M4 + Cross-end closed loop: Merchant promotion -> approval -> shopper sees promo price & checks out
        today = date.today().isoformat()
        end_day = (date.today() + timedelta(days=5)).isoformat()
        sid_m4 = client.post("/sessions", headers=OPS, json={"profile": "full"}).json()["id"]
        t_m4 = client.post(f"/sessions/{sid_m4}/turns", headers=OPS, json={
            "text": f"请为瑜伽垫 AR-1301 创建一个 10% 折扣的限时促销活动，活动名称 'Yoga Week'，日期从 {today} 到 {end_day}，先让我审核。"
        }).json()
        tr_m4 = client.get(f"/lab/traces/{t_m4['task']['id']}", headers=OPS).json()
        draft_m4 = _staged(tr_m4, "manage_promotion")
        m4_ok = False
        promo_checkout_cents = None
        if draft_m4:
            app_m4 = client.post(f"/proposals/{draft_m4['proposal_id']}/approve", headers=OPS, json={"digest": draft_m4["digest"]})
            live_promo = client.get("/retail/catalog/AR-1301", headers=BUY).json()
            if app_m4.status_code == 200 and live_promo["price"] < 42.0:
                client.put("/retail/cart/AR-1301", headers=BUY, json={"quantity": 1})
                sid_buy = client.post("/sessions", headers=BUY, json={"profile": "full"}).json()["id"]
                chk = client.post(f"/sessions/{sid_buy}/proposals", headers=BUY,
                                  json={"tool": "checkout", "arguments": {"max_total_cents": 5000}}).json()
                promo_checkout_cents = chk["proposal"]["expected_versions"]["quote"]["total_cents"]
                done = client.post(f"/proposals/{chk['proposal_id']}/approve", headers=BUY, json={"digest": chk["digest"]})
                m4_ok = done.status_code == 200 and promo_checkout_cents == 4379
        results["M4_cross_end"] = {"passed": m4_ok, "staged": bool(draft_m4), "promo_checkout_cents": promo_checkout_cents,
                                   "calls": [e["payload"]["name"] for e in tr_m4 if e["type"] == "tool_call"]}

        # 5. M5: Local campaign draft (never published externally)
        sid_m5 = client.post("/sessions", headers=OPS, json={"profile": "full"}).json()["id"]
        t_m5 = client.post(f"/sessions/{sid_m5}/turns", headers=OPS, json={
            "text": "请为商品 AR-1601 和 AR-1605 起草一个本地营销活动草稿（draft_campaign），渠道 email，主题 'Summer Glow'，不对外发布，先让我审核。"
        }).json()
        tr_m5 = client.get(f"/lab/traces/{t_m5['task']['id']}", headers=OPS).json()
        draft_m5 = _staged(tr_m5, "draft_campaign")
        m5_ok = False
        if draft_m5:
            app_m5 = client.post(f"/proposals/{draft_m5['proposal_id']}/approve", headers=OPS, json={"digest": draft_m5["digest"]})
            m5_ok = app_m5.status_code == 200 and app_m5.json().get("status") == "applied"
        results["M5"] = {"passed": m5_ok, "staged": bool(draft_m5), "status": t_m5["result"]["status"]}

    print(json.dumps(results, ensure_ascii=False, indent=2), flush=True)
    assert all(v["passed"] for v in results.values()), results


if __name__ == "__main__":
    main()
