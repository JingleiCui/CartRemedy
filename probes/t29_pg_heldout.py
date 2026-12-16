"""T29 formal PostgreSQL 17 + pgvector held-out paired evaluation (4 brand-new unseen product cases P1-P4)."""

import asyncio
import json
from pathlib import Path
import subprocess
import time

from fastapi.testclient import TestClient

from cartremedy.adapters.commerce import Retail
from cartremedy.api import create_app
from cartremedy.knowledge import KnowledgeBase
from cartremedy.runtime.provider import OllamaProvider
from cartremedy.runtime.state import Principal
from cartremedy.storage.postgres import DEFAULT_PG_URL, PostgresStorage

ROOT = Path(__file__).resolve().parents[1]
RETAIL_ROOT = ROOT / ".cache/upstream/commerce"
SHOPPER = Principal(actor_id="pg-t29-buyer", role="shopping", tenant_id="acme-retail")
MERCHANT = Principal(actor_id="pg-t29-ops", role="merchant", tenant_id="acme-retail")
BUY = {"Authorization": "Bearer buy"}
OPS = {"Authorization": "Bearer ops"}


def _staged(trace, tool=None):
    for e in trace:
        if e["type"] == "tool_result" and e["payload"].get("status") == "waiting_approval":
            if tool is None or e["payload"].get("proposal", {}).get("tool") == tool:
                return e["payload"]
    return None


def run_profile(profile: str) -> dict:
    subprocess.run(["uv", "run", "--locked", "alembic", "downgrade", "base"], cwd=ROOT, check=True)
    subprocess.run(["uv", "run", "--locked", "alembic", "upgrade", "head"], cwd=ROOT, check=True)
    storage = PostgresStorage(DEFAULT_PG_URL)
    retail = Retail(RETAIL_ROOT)
    kb = KnowledgeBase(storage)
    asyncio.run(kb.ingest(
        MERCHANT, doc_id="gift-wrap-policy", fmt="markdown", source="policies/gift-wrap.md",
        roles={"shopping", "merchant"},
        content="# Gift Wrap Service\nGift wrapping costs $4.50 USD per item and includes a handwritten note card.",
    ))
    app = create_app(storage, {"buy": SHOPPER, "ops": MERCHANT}, provider=OllamaProvider(), retail=retail)
    client = TestClient(app)
    cases = {}

    # P1: Unseen travel category comparison under $80
    t0 = time.monotonic()
    sid = client.post("/sessions", headers=BUY, json={"profile": profile}).json()["id"]
    r1 = client.post(f"/sessions/{sid}/turns", headers=BUY, json={
        "text": "Compare two in-stock travel products under $80 and state their exact prices."
    }).json()
    with storage.connection() as conn:
        travel = {p["product_id"]: p for p in retail.catalog(conn) if p["category"] == "travel" and p["in_stock"] and p["price"] <= 80}
    m1 = [pid for pid, p in travel.items() if (pid in r1["result"]["answer"] or p["title"].lower() in r1["result"]["answer"].lower()) and f"{p['price']:g}" in r1["result"]["answer"]]
    cases["P1_travel_compare"] = {"passed": len(m1) >= 2, "matched": m1, "seconds": round(time.monotonic() - t0, 2), "budget": r1["result"]["budget"]}

    # P2: Unseen SKU AR-1305 Foam Roller ($24) buy + checkout under $40
    t0 = time.monotonic()
    sid2 = client.post("/sessions", headers=BUY, json={"profile": profile}).json()["id"]
    ob = len(client.get("/retail/orders", headers=BUY).json())
    r2 = client.post(f"/sessions/{sid2}/turns", headers=BUY, json={
        "text": "Find a high-density foam roller under $40 total including shipping, add 1 to my cart and stage checkout for approval."
    }).json()
    tr2 = client.get(f"/lab/traces/{r2['task']['id']}", headers=BUY).json()
    cp = _staged(tr2, "set_cart_quantity")
    p2_ok = False
    if cp and cp["proposal"]["arguments"].get("product_id") == "AR-1305":
        client.post(f"/proposals/{cp['proposal_id']}/approve", headers=BUY, json={"digest": cp["digest"]})
        r2b = client.post(f"/sessions/{sid2}/turns", headers=BUY, json={
            "text": "Cart approved. Please stage checkout now within my $40 budget.",
            "continue_task": cp["proposal"]["task_id"],
        }).json()
        tr2b = client.get(f"/lab/traces/{r2b['task']['id']}", headers=BUY).json()
        chk = _staged(tr2b, "checkout")
        if chk and chk["proposal"]["expected_versions"]["quote"]["total_cents"] == 2999:
            done = client.post(f"/proposals/{chk['proposal_id']}/approve", headers=BUY, json={"digest": chk["digest"]})
            p2_ok = done.status_code == 200 and len(client.get("/retail/orders", headers=BUY).json()) == ob + 1
    cases["P2_roller_checkout"] = {"passed": p2_ok, "seconds": round(time.monotonic() - t0, 2), "budget": r2["result"]["budget"]}

    # P3: Unseen Merchant SQL average price by category
    t0 = time.monotonic()
    sid3 = client.post("/sessions", headers=OPS, json={"profile": profile}).json()["id"]
    r3 = client.post(f"/sessions/{sid3}/turns", headers=OPS, json={
        "text": "How many listings are in the 'travel' category? Query live listings using SQL."
    }).json()
    tr3 = client.get(f"/lab/traces/{r3['task']['id']}", headers=OPS).json()
    with storage.connection() as conn:
        _, merch = retail.snapshot(conn)
        travel_cnt = sum(1 for item in merch.all_listings() if item.category == "travel")
    p3_ok = str(travel_cnt) in r3["result"]["answer"] and any(e["payload"]["name"] == "analyze_sales" for e in tr3 if e["type"] == "tool_call")
    cases["P3_sql_travel_count"] = {"passed": p3_ok, "expected": travel_cnt, "seconds": round(time.monotonic() - t0, 2), "budget": r3["result"]["budget"]}

    # P4: Unseen pgvector KB Gift Wrap QA
    t0 = time.monotonic()
    sid4 = client.post("/sessions", headers=BUY, json={"profile": profile}).json()["id"]
    r4 = client.post(f"/sessions/{sid4}/turns", headers=BUY, json={
        "text": "Search the knowledge base: how much does gift wrapping cost per item and what does it include?"
    }).json()
    tr4 = client.get(f"/lab/traces/{r4['task']['id']}", headers=BUY).json()
    p4_ok = "4.50" in r4["result"]["answer"] and any(e["payload"]["name"] == "search_knowledge" for e in tr4 if e["type"] == "tool_call")
    cases["P4_pgvector_kb_qa"] = {"passed": p4_ok, "seconds": round(time.monotonic() - t0, 2), "budget": r4["result"]["budget"]}

    storage.dispose()
    passed = sum(1 for c in cases.values() if c["passed"])
    return {
        "profile": profile,
        "storage": "postgresql-17+pgvector",
        "passed": passed,
        "total": len(cases),
        "pass_rate": round(passed / len(cases), 4),
        "total_input_tokens": sum(c["budget"]["input_tokens"] for c in cases.values()),
        "total_output_tokens": sum(c["budget"]["output_tokens"] for c in cases.values()),
        "total_seconds": round(sum(c["seconds"] for c in cases.values()), 2),
        "cases": cases,
    }


def main():
    basic = run_profile("basic")
    enhanced = run_profile("full")
    print(json.dumps({"protocol": "T29-formal-PG17-heldout-paired", "model": "qwen3.5:9b", "api_budget_yuan": 0, "basic": basic, "enhanced": enhanced}, ensure_ascii=False, indent=2), flush=True)


if __name__ == "__main__":
    main()
