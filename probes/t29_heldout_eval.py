"""T29 pre-registered held-out product evaluation: Basic (8K) vs Enhanced (full 16K + skills/planner/nudge)."""

import asyncio
import json
from pathlib import Path
import tempfile
import time

from fastapi.testclient import TestClient

from cartremedy.adapters.commerce import Retail
from cartremedy.api import create_app
from cartremedy.knowledge import KnowledgeBase
from cartremedy.runtime.provider import OllamaProvider
from cartremedy.runtime.state import Principal
from cartremedy.storage import Storage

ROOT = Path(__file__).resolve().parents[1] / ".cache/upstream/commerce"
SHOPPER = Principal(actor_id="eval-buyer", role="shopping", tenant_id="acme-retail")
MERCHANT = Principal(actor_id="eval-ops", role="merchant", tenant_id="acme-retail")
BUY = {"Authorization": "Bearer buy"}
OPS = {"Authorization": "Bearer ops"}


def _staged(trace, tool=None):
    for e in trace:
        if e["type"] == "tool_result" and e["payload"].get("status") == "waiting_approval":
            if tool is None or e["payload"].get("proposal", {}).get("tool") == tool:
                return e["payload"]
    return None


def run_profile(profile: str) -> dict:
    cases = {}
    with tempfile.TemporaryDirectory(prefix=f"cartremedy-t29-{profile}-") as tmp:
        storage = Storage(Path(tmp) / "t29.db")
        retail = Retail(ROOT)
        kb = KnowledgeBase(storage)
        asyncio.run(kb.ingest(
            MERCHANT, doc_id="express-shipping", fmt="markdown", source="policies/express.md",
            roles={"shopping", "merchant"},
            content="# Express Shipping\nExpress 2-day air delivery costs $14.99 USD and arrives in 2 business days for contiguous US orders.",
        ))
        app = create_app(storage, {"buy": SHOPPER, "ops": MERCHANT}, provider=OllamaProvider(), retail=retail)
        client = TestClient(app)

        # H1: Unseen English outdoor-camping comparison under $100
        t0 = time.monotonic()
        sid = client.post("/sessions", headers=BUY, json={"profile": profile}).json()["id"]
        r1 = client.post(f"/sessions/{sid}/turns", headers=BUY, json={
            "text": "Compare two in-stock outdoor-camping products under $100 and list their exact prices."
        }).json()
        ans1 = r1["result"]["answer"]
        with storage.connection() as conn:
            camping = {p["product_id"]: p for p in retail.catalog(conn)
                       if p["category"] == "outdoor-camping" and p["in_stock"] and p["price"] <= 100}
        matched1 = [pid for pid, p in camping.items() if (pid in ans1 or p["title"].lower() in ans1.lower()) and f"{p['price']:g}" in ans1]
        cases["H1_compare"] = {
            "passed": len(matched1) >= 2, "matched": matched1,
            "seconds": round(time.monotonic() - t0, 2), "budget": r1["result"]["budget"],
        }

        # H2: Unseen SKU AR-1107 Laptop Stand ($39) buy + checkout under $60
        t0 = time.monotonic()
        sid2 = client.post("/sessions", headers=BUY, json={"profile": profile}).json()["id"]
        orders_before = len(client.get("/retail/orders", headers=BUY).json())
        r2 = client.post(f"/sessions/{sid2}/turns", headers=BUY, json={
            "text": "Find an aluminum laptop stand under $60 total including shipping, add 1 to my cart and stage checkout for my approval."
        }).json()
        tr2 = client.get(f"/lab/traces/{r2['task']['id']}", headers=BUY).json()
        cart_prop = _staged(tr2, "set_cart_quantity")
        h2_ok = False
        if cart_prop and cart_prop["proposal"]["arguments"].get("product_id") == "AR-1107":
            client.post(f"/proposals/{cart_prop['proposal_id']}/approve", headers=BUY, json={"digest": cart_prop["digest"]})
            r2b = client.post(f"/sessions/{sid2}/turns", headers=BUY, json={
                "text": "Cart approved. Please stage checkout now within my $60 budget.",
                "continue_task": cart_prop["proposal"]["task_id"],
            }).json()
            tr2b = client.get(f"/lab/traces/{r2b['task']['id']}", headers=BUY).json()
            chk_prop = _staged(tr2b, "checkout")
            if chk_prop and chk_prop["proposal"]["expected_versions"]["quote"]["total_cents"] == 4499:
                done = client.post(f"/proposals/{chk_prop['proposal_id']}/approve", headers=BUY, json={"digest": chk_prop["digest"]})
                h2_ok = done.status_code == 200 and len(client.get("/retail/orders", headers=BUY).json()) == orders_before + 1
        cases["H2_checkout"] = {
            "passed": h2_ok, "seconds": round(time.monotonic() - t0, 2), "budget": r2["result"]["budget"],
        }

        # H3: Unseen Merchant SQL status breakdown
        t0 = time.monotonic()
        sid3 = client.post("/sessions", headers=OPS, json={"profile": profile}).json()["id"]
        r3 = client.post(f"/sessions/{sid3}/turns", headers=OPS, json={
            "text": "How many listings are currently in each status (active, out_of_stock, paused)? Query live listings."
        }).json()
        tr3 = client.get(f"/lab/traces/{r3['task']['id']}", headers=OPS).json()
        with storage.connection() as conn:
            _, merch = retail.snapshot(conn)
            expected_counts = {}
            for item in merch.all_listings():
                st = item.status.value if hasattr(item.status, "value") else str(item.status)
                expected_counts[st] = expected_counts.get(st, 0) + 1
        h3_ok = any(
            dict(row) == expected_counts
            for e in tr3 if e["type"] == "tool_result"
            for row in [e["payload"].get("data", {}).get("rows", [])]
            if row and all(isinstance(x, list) and len(x) == 2 for x in row)
        )
        cases["H3_sql_status"] = {
            "passed": h3_ok, "seconds": round(time.monotonic() - t0, 2), "budget": r3["result"]["budget"],
        }

        # H4: Unseen Merchant restock AR-1508 (Aquarium Starter Kit, stock=0 -> restock 5)
        t0 = time.monotonic()
        sid4 = client.post("/sessions", headers=OPS, json={"profile": profile}).json()["id"]
        r4 = client.post(f"/sessions/{sid4}/turns", headers=OPS, json={
            "text": "Find the out-of-stock pet-supplies aquarium kit (AR-1508) and stage a restock of 5 units for my review."
        }).json()
        tr4 = client.get(f"/lab/traces/{r4['task']['id']}", headers=OPS).json()
        restock_prop = _staged(tr4, "manage_inventory")
        h4_ok = False
        if restock_prop:
            items = restock_prop["proposal"]["arguments"].get("items", [])
            if len(items) == 1 and items[0].get("listing_id") == "AR-1508" and items[0].get("quantity") == 5:
                done4 = client.post(f"/proposals/{restock_prop['proposal_id']}/approve", headers=OPS, json={"digest": restock_prop["digest"]})
                live_stock = client.get("/merchant/listings?sku=AR-1508", headers=OPS).json()["listing"]["stock"]
                h4_ok = done4.status_code == 200 and live_stock == 5
        cases["H4_restock"] = {
            "passed": h4_ok, "seconds": round(time.monotonic() - t0, 2), "budget": r4["result"]["budget"],
        }

        # H5: Unseen KB-grounded Express Shipping QA
        t0 = time.monotonic()
        sid5 = client.post("/sessions", headers=BUY, json={"profile": profile}).json()["id"]
        r5 = client.post(f"/sessions/{sid5}/turns", headers=BUY, json={
            "text": "Search the knowledge base: how much does Express Shipping cost and how many business days does it take?"
        }).json()
        tr5 = client.get(f"/lab/traces/{r5['task']['id']}", headers=BUY).json()
        h5_ok = ("14.99" in r5["result"]["answer"] and "2" in r5["result"]["answer"]
                 and any(e["payload"]["name"] == "search_knowledge" for e in tr5 if e["type"] == "tool_call"))
        cases["H5_kb_qa"] = {
            "passed": h5_ok, "seconds": round(time.monotonic() - t0, 2), "budget": r5["result"]["budget"],
        }

    passed = sum(1 for c in cases.values() if c["passed"])
    total_in = sum(c["budget"]["input_tokens"] for c in cases.values())
    total_out = sum(c["budget"]["output_tokens"] for c in cases.values())
    total_sec = round(sum(c["seconds"] for c in cases.values()), 2)
    return {
        "profile": profile,
        "passed": passed,
        "total": len(cases),
        "pass_rate": round(passed / len(cases), 4),
        "total_input_tokens": total_in,
        "total_output_tokens": total_out,
        "total_seconds": total_sec,
        "cases": cases,
    }


def main():
    basic = run_profile("basic")
    enhanced = run_profile("full")
    report = {
        "protocol": "T29-heldout-product-paired",
        "model": "qwen3.5:9b",
        "api_budget_yuan": 0,
        "comparison_note": "basic=8K without skills/planner/nudge; full=16K with skills/planner/write-intent nudge (combined profile diff).",
        "basic": basic,
        "enhanced": enhanced,
    }
    print(json.dumps(report, ensure_ascii=False, indent=2), flush=True)


if __name__ == "__main__":
    main()
