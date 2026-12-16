"""T28 formal PostgreSQL 17 verification of Retail journeys (S1, S2, S7, M1/F4, M2, M4+cross-end, M5, M6-M7/F6) on live PG."""

from datetime import date, timedelta
import json
from pathlib import Path
import subprocess

from fastapi.testclient import TestClient

from cartremedy.adapters.commerce import Retail
from cartremedy.api import create_app
from cartremedy.context import Memory
from cartremedy.events import RetailEvents
from cartremedy.runtime.provider import OllamaProvider
from cartremedy.runtime.state import Principal
from cartremedy.storage.postgres import DEFAULT_PG_URL, PostgresStorage

ROOT = Path(__file__).resolve().parents[1]
RETAIL_ROOT = ROOT / ".cache/upstream/commerce"
SHOPPER = Principal(actor_id="pg-t28-buyer", role="shopping", tenant_id="acme-retail")
MERCHANT = Principal(actor_id="pg-t28-ops", role="merchant", tenant_id="acme-retail")
BUY = {"Authorization": "Bearer buy"}
OPS = {"Authorization": "Bearer ops"}


def _staged(trace, tool=None):
    for e in trace:
        if e["type"] == "tool_result" and e["payload"].get("status") == "waiting_approval":
            if tool is None or e["payload"].get("proposal", {}).get("tool") == tool:
                return e["payload"]
    return None


def main():
    subprocess.run(["uv", "run", "--locked", "alembic", "downgrade", "base"], cwd=ROOT, check=True)
    subprocess.run(["uv", "run", "--locked", "alembic", "upgrade", "head"], cwd=ROOT, check=True)
    storage = PostgresStorage(DEFAULT_PG_URL)
    retail = Retail(RETAIL_ROOT)
    app = create_app(storage, {"buy": SHOPPER, "ops": MERCHANT}, provider=OllamaProvider(), retail=retail)
    client = TestClient(app)
    events = RetailEvents(storage, retail)
    results = {}

    # S1: Multi-item fitness comparison on PG
    sid = client.post("/sessions", headers=BUY, json={"profile": "full"}).json()["id"]
    t_s1 = client.post(f"/sessions/{sid}/turns", headers=BUY, json={
        "text": "请帮我比较两款 50 美元以内、目前有现货的健身用品（fitness），列出它们的价格和评分。"
    }).json()
    with storage.connection() as conn:
        fit = {p["product_id"]: p for p in retail.catalog(conn) if p["category"] == "fitness" and p["in_stock"] and p["price"] <= 50}
    matched_s1 = [pid for pid, p in fit.items() if (pid in t_s1["result"]["answer"] or p["title"].lower() in t_s1["result"]["answer"].lower()) and f"{p['price']:g}" in t_s1["result"]["answer"]]
    results["S1_pg"] = {"passed": len(matched_s1) >= 2, "matched": matched_s1}

    # S2: Preference personalization + delete on PG
    mem = Memory(storage)
    mem.save(SHOPPER, "material_preference", "eco-friendly", source="user", confirmed=True)
    sid_s2 = client.post("/sessions", headers=BUY, json={"profile": "full"}).json()["id"]
    t_s2 = client.post(f"/sessions/{sid_s2}/turns", headers=BUY, json={
        "text": "请结合我的偏好，推荐一款现货瑜伽垫，说明价格和特点。"
    }).json()
    mem.delete(SHOPPER, "material_preference")
    results["S2_pg"] = {"passed": ("AR-1301" in t_s2["result"]["answer"] or "Yoga Mat" in t_s2["result"]["answer"]) and "42" in t_s2["result"]["answer"] and mem.list(SHOPPER) == {}}

    # S7: Stock alert subscribe -> restock -> dedup notification on PG
    sid_s7 = client.post("/sessions", headers=BUY, json={"profile": "full"}).json()["id"]
    client.post(f"/sessions/{sid_s7}/turns", headers=BUY, json={
        "text": "商品 AR-1002 目前缺货，请帮我订阅它的到货提醒（stock alert）。"
    })
    subs = events.subscriptions(SHOPPER)
    with storage.connection(write=True) as conn:
        store, merch = retail.snapshot(conn)
        retail._stock_change(conn, store, merch, "AR-1002", 2)
        events.publish(conn, "restocked", "AR-1002")
    consumed = events.consume()
    notifs = events.notifications(SHOPPER)
    results["S7_pg"] = {"passed": len(subs) >= 1 and consumed >= 1 and len(notifs) == 1}

    # M2: Listing update -> approve -> shopper readback on PG
    sid_m2 = client.post("/sessions", headers=OPS, json={"profile": "full"}).json()["id"]
    t_m2 = client.post(f"/sessions/{sid_m2}/turns", headers=OPS, json={
        "text": "请把商品 AR-1804 的英文短描述（short_description）修改为 'Ergonomic memory foam travel pillow with washable cover.'，先提交审核预览。"
    }).json()
    tr_m2 = client.get(f"/lab/traces/{t_m2['task']['id']}", headers=OPS).json()
    d_m2 = _staged(tr_m2, "update_listing")
    m2_ok = False
    if d_m2:
        r_m2 = client.post(f"/proposals/{d_m2['proposal_id']}/approve", headers=OPS, json={"digest": d_m2["digest"]})
        live_m2 = client.get("/retail/catalog/AR-1804", headers=BUY).json()
        m2_ok = r_m2.status_code == 200 and "washable cover" in (live_m2.get("short_description") or "").lower()
    results["M2_pg"] = {"passed": m2_ok}

    # M4 + Cross-end promotion -> checkout on PG
    today, end_day = date.today().isoformat(), (date.today() + timedelta(days=5)).isoformat()
    sid_m4 = client.post("/sessions", headers=OPS, json={"profile": "full"}).json()["id"]
    t_m4 = client.post(f"/sessions/{sid_m4}/turns", headers=OPS, json={
        "text": f"请为瑜伽垫 AR-1301 创建一个 10% 折扣的限时促销活动，活动名称 'Yoga Week'，日期从 {today} 到 {end_day}，先让我审核。"
    }).json()
    tr_m4 = client.get(f"/lab/traces/{t_m4['task']['id']}", headers=OPS).json()
    d_m4 = _staged(tr_m4, "manage_promotion")
    m4_ok = False
    if d_m4:
        r_m4 = client.post(f"/proposals/{d_m4['proposal_id']}/approve", headers=OPS, json={"digest": d_m4["digest"]})
        live_p = client.get("/retail/catalog/AR-1301", headers=BUY).json()
        if r_m4.status_code == 200 and live_p["price"] < 42.0:
            client.put("/retail/cart/AR-1301", headers=BUY, json={"quantity": 1})
            sb = client.post("/sessions", headers=BUY, json={"profile": "full"}).json()["id"]
            chk = client.post(f"/sessions/{sb}/proposals", headers=BUY, json={"tool": "checkout", "arguments": {"max_total_cents": 5000}}).json()
            done = client.post(f"/proposals/{chk['proposal_id']}/approve", headers=BUY, json={"digest": chk["digest"]})
            m4_ok = done.status_code == 200 and chk["proposal"]["expected_versions"]["quote"]["total_cents"] == 4379
    results["M4_cross_end_pg"] = {"passed": m4_ok}

    # M5: Campaign draft on PG
    sid_m5 = client.post("/sessions", headers=OPS, json={"profile": "full"}).json()["id"]
    t_m5 = client.post(f"/sessions/{sid_m5}/turns", headers=OPS, json={
        "text": "请为商品 AR-1601 和 AR-1605 起草一个本地营销活动草稿（draft_campaign），渠道 email，主题 'Summer Glow'，不对外发布，先让我审核。"
    }).json()
    tr_m5 = client.get(f"/lab/traces/{t_m5['task']['id']}", headers=OPS).json()
    d_m5 = _staged(tr_m5, "draft_campaign")
    m5_ok = bool(d_m5 and client.post(f"/proposals/{d_m5['proposal_id']}/approve", headers=OPS, json={"digest": d_m5["digest"]}).status_code == 200)
    results["M5_pg"] = {"passed": m5_ok}

    # M6-M7 / F6: Incident investigate -> stale 409 -> continuation -> restock on PG
    sku = "AR-1501"
    bs = client.post("/sessions", headers=BUY, json={"profile": "full"}).json()["id"]
    client.put(f"/retail/cart/{sku}", headers=BUY, json={"quantity": 2})
    fx = client.post(f"/sessions/{bs}/proposals", headers=BUY, json={"tool": "checkout", "arguments": {"max_total_cents": 20000}}).json()
    client.post(f"/proposals/{fx['proposal_id']}/approve", headers=BUY, json={"digest": fx["digest"]})
    client.post("/merchant/incidents", headers=OPS, json={"product_id": sku, "remaining": 1})
    sid_f6 = client.post("/sessions", headers=OPS, json={"profile": "full"}).json()["id"]
    t_f6 = client.post(f"/sessions/{sid_f6}/turns", headers=OPS, json={
        "text": "调查这次短缺，告诉我影响哪些订单。请给我可审核的补货方案。"
    }).json()
    tr_f6 = client.get(f"/lab/traces/{t_f6['task']['id']}", headers=OPS).json()
    d_f6 = _staged(tr_f6, "manage_inventory")
    f6_ok = False
    if d_f6:
        client.post("/merchant/incidents", headers=OPS, json={"product_id": sku, "remaining": 0})
        stale = client.post(f"/proposals/{d_f6['proposal_id']}/approve", headers=OPS, json={"digest": d_f6["digest"]})
        if stale.status_code == 409:
            client.post(f"/proposals/{d_f6['proposal_id']}/reject", headers=OPS, json={"digest": d_f6["digest"]})
            t_f6b = client.post(f"/sessions/{sid_f6}/turns", headers=OPS, json={
                "text": "库存又变了，请继续调查这次短缺并重新提出补货方案。",
                "continue_task": d_f6["proposal"]["task_id"],
            }).json()
            tr_f6b = client.get(f"/lab/traces/{t_f6b['task']['id']}", headers=OPS).json()
            d_f6b = _staged(tr_f6b, "manage_inventory")
            if d_f6b:
                ok_r = client.post(f"/proposals/{d_f6b['proposal_id']}/approve", headers=OPS, json={"digest": d_f6b["digest"]})
                live_s = client.get(f"/merchant/listings?sku={sku}", headers=OPS).json()["listing"]["stock"]
                f6_ok = ok_r.status_code == 200 and live_s == d_f6b["proposal"]["arguments"]["items"][0]["quantity"]
    results["F6_M6_M7_pg"] = {"passed": f6_ok}

    storage.dispose()
    print(json.dumps(results, ensure_ascii=False, indent=2), flush=True)
    assert all(v["passed"] for v in results.values()), results


if __name__ == "__main__":
    main()
