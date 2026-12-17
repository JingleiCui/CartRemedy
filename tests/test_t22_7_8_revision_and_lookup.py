"""T22.7 (intent revision & stale checkout approval) and T22.8 (complete target-set catalog name lookup C05) tests."""

import asyncio
from pathlib import Path

from fastapi.testclient import TestClient

from cartremedy.adapters.commerce import Retail
from cartremedy.api import create_app
from cartremedy.runtime.provider import ModelResponse, ProposedCall
from cartremedy.runtime.state import Goal, PlanStep, Principal, TaskState
from cartremedy.storage import Storage
from cartremedy.verification import verify_catalog_name_lookup

ROOT = Path(__file__).resolve().parents[1] / ".cache" / "upstream" / "commerce"
SHOPPER = Principal(actor_id="buyer-t22-7", role="shopping", tenant_id="acme-retail")
MERCHANT = Principal(actor_id="ops-t22-8", role="merchant", tenant_id="acme-retail")


class _ScriptProvider:
    def __init__(self, responses):
        self._responses = list(responses)

    async def complete(self, request):
        return self._responses.pop(0)


def test_t22_7_n04_n11_lowering_cap_supersedes_old_checkout_proposal_and_preserves_cart_receipts(tmp_path):
    """T22.7 / AC-22.7a / AC-22.7b / N04 / N11: Lowering cap while checkout is pending invalidates old proposal (409, zero orders) and preserves completed cart receipts."""
    retail = Retail(ROOT)
    storage = Storage(tmp_path / "t22-7.db")

    # Script: Turn 1 stages checkout for AR-1301 ($42) + AR-1304 ($29) = $71 with cap $100 -> waiting_approval
    # Turn 2 (user lowers cap to $50): old proposal MUST return 409, zero orders created, completed cart receipt preserved!
    contract_t1 = {
        "base_intent_revision": 1, "operation": "new",
        "goals": [
            {"id": "g1", "kind": "checkout_bundle", "objective": "Buy 1 AR-1301", "source": "AR-1301", "resource": "AR-1301", "quantity": 1, "max_total_cents": 10000},
            {"id": "g2", "kind": "checkout_bundle", "objective": "Buy 1 AR-1304", "source": "AR-1304", "resource": "AR-1304", "quantity": 1, "max_total_cents": 10000},
        ],
        "steps": [
            {"id": "s1", "goal_id": "g1", "action": "get_product", "resource": "AR-1301"},
            {"id": "s2", "goal_id": "g2", "action": "get_product", "resource": "AR-1304"},
            {"id": "s3", "goal_id": "g1", "action": "set_cart_quantity", "resource": "AR-1301", "depends_on": ["s1"], "quantity": 1},
            {"id": "s4", "goal_id": "g2", "action": "set_cart_quantity", "resource": "AR-1304", "depends_on": ["s2"], "quantity": 1},
            {"id": "s5", "goal_id": "g1", "action": "get_cart", "depends_on": ["s3", "s4"]},
            {"id": "s6", "goal_id": "g1", "action": "checkout", "depends_on": ["s5"], "max_total_cents": 10000},
        ],
    }
    provider = _ScriptProvider([
        # Turn 1: propose contract -> get_product x2 -> set_cart_quantity AR-1301 (waiting_approval)
        ModelResponse(content="", calls=[ProposedCall(name="propose_task_contract", arguments=contract_t1)]),
        ModelResponse(content="", calls=[
            ProposedCall(name="get_product", arguments={"product_id": "AR-1301"}),
            ProposedCall(name="get_product", arguments={"product_id": "AR-1304"}),
        ]),
        ModelResponse(content="", calls=[ProposedCall(name="set_cart_quantity", arguments={"product_id": "AR-1301", "quantity": 1})]),
        # Turn 2 (continue): set_cart_quantity AR-1304 -> waiting_approval
        ModelResponse(content="", calls=[ProposedCall(name="set_cart_quantity", arguments={"product_id": "AR-1304", "quantity": 1})]),
        # Turn 3 (continue): get_cart -> checkout(10000) -> waiting_approval (P_old)
        ModelResponse(content="", calls=[ProposedCall(name="get_cart", arguments={})]),
        ModelResponse(content="", calls=[ProposedCall(name="checkout", arguments={"max_total_cents": 10000})]),
        # Turn 4 (user lowers cap to $50 while P_old is pending): agent checks cart, sees $71 > $50, reports infeasible
        ModelResponse(content="", calls=[ProposedCall(name="get_cart", arguments={})]),
        ModelResponse(content="Your cart total is $71.00 which exceeds the new $50.00 budget cap; cannot place order."),
    ])
    app = create_app(storage, {"shop": SHOPPER}, provider=provider, retail=retail)
    client = TestClient(app)
    hdr = {"Authorization": "Bearer shop"}
    sid = client.post("/sessions", headers=hdr, json={"profile": "full"}).json()["id"]

    def _approve(tid, pid):
        evs = client.get(f"/sessions/{sid}/events", headers=hdr).json()
        dg = next(e["payload"]["digest"] for e in reversed(evs) if e["task_id"] == tid and e["payload"].get("proposal_id") == pid and e["payload"].get("digest"))
        return client.post(f"/proposals/{pid}/approve", headers=hdr, json={"digest": dg})

    # Turn 1 -> approve AR-1301
    r1 = client.post(f"/sessions/{sid}/turns", headers=hdr, json={"text": "Buy 1 of AR-1301 and 1 of AR-1304, max budget $100 including shipping."}).json()
    assert r1["task"]["status"] == "waiting_approval"
    assert _approve(r1["task"]["id"], r1["task"]["pending_approval"]).status_code == 200

    # Turn 2 -> approve AR-1304
    r2 = client.post(f"/sessions/{sid}/turns", headers=hdr, json={"text": "Continue next step.", "continue_task": r1["task"]["id"]}).json()
    assert r2["task"]["status"] == "waiting_approval"
    assert _approve(r2["task"]["id"], r2["task"]["pending_approval"]).status_code == 200

    # Turn 3 -> stages checkout proposal P_old (DO NOT approve yet!)
    r3 = client.post(f"/sessions/{sid}/turns", headers=hdr, json={"text": "Continue to checkout.", "continue_task": r2["task"]["id"]}).json()
    assert r3["task"]["status"] == "waiting_approval"
    old_tid = r3["task"]["id"]
    old_pid = r3["task"]["pending_approval"]
    evs = client.get(f"/sessions/{sid}/events", headers=hdr).json()
    old_dg = next(e["payload"]["digest"] for e in reversed(evs) if e["task_id"] == old_tid and e["payload"].get("proposal_id") == old_pid and e["payload"].get("digest"))

    # Turn 4 -> user lowers budget cap to $50 while P_old is waiting_approval!
    r4_resp = client.post(f"/sessions/{sid}/turns", headers=hdr, json={"text": "Wait, lower my budget cap to $50.", "continue_task": old_tid})
    assert r4_resp.status_code in (200, 201), r4_resp.text
    r4 = r4_resp.json()
    # Completed cart receipts from r1 & r2 MUST be preserved on r4.plan!
    completed_cart_steps = [s for s in r4["task"]["plan"] if s["action_type"] == "set_cart_quantity" and s["status"] == "completed" and s["receipt_id"]]
    assert len(completed_cart_steps) == 2

    # Attempting to approve old checkout proposal P_old MUST return 409 and place ZERO orders!
    stale_res = client.post(f"/proposals/{old_pid}/approve", headers=hdr, json={"digest": old_dg})
    assert stale_res.status_code == 409
    with storage.connection() as conn:
        orders = conn.execute("SELECT id FROM retail_state WHERE kind='order' AND owner=?", (SHOPPER.actor_id,)).fetchall()
        assert len(orders) == 0


def test_t22_8_c05_catalog_name_lookup_requires_complete_target_set(tmp_path):
    """T22.8 / C05 / AC-22.8a / AC-22.8b: Requesting 2 product names and returning only 1 MUST NOT pass verify_catalog_name_lookup; returning both with live match passes."""
    retail = Retail(ROOT)
    storage = Storage(tmp_path / "t22-8.db")
    with storage.connection() as conn:
        _, merchant = retail.snapshot(conn)
        s_esp = merchant._state_row("AR-1002")["stock"]
        s_kni = merchant._state_row("AR-1003")["stock"]

    req_text = "Review the full catalog and report the exact stock counts for signature espresso machine and chef's knife; do not change inventory."
    verifier = verify_catalog_name_lookup(storage, retail, MERCHANT, request_text=req_text)

    # C05 counterexample: model only looked up and reported ONE of the two requested names -> MUST FAIL!
    partial_history = [
        {
            "role": "tool", "tool_name": "read_tool_page",
            "content": f'{{"status": "ok", "data": {{"lookup": {{"status": "matched", "listing_id": "AR-1002", "title": "ACME Signature 15-Bar Espresso Machine with Steam Wand", "stock": {s_esp}}}}}}}',
        },
        {"role": "assistant", "content": f"AR-1002: {s_esp}"},
    ]
    assert asyncio.run(verifier(partial_history)) is False

    # Stale stock in archive (off by 1) -> MUST FAIL!
    stale_history = [
        {
            "role": "tool", "tool_name": "read_tool_page",
            "content": f'{{"status": "ok", "data": {{"lookup": {{"status": "matched", "listing_id": "AR-1002", "stock": {s_esp + 1}}}}}}}',
        },
        {
            "role": "tool", "tool_name": "read_tool_page",
            "content": f'{{"status": "ok", "data": {{"lookup": {{"status": "matched", "listing_id": "AR-1003", "stock": {s_kni}}}}}}}',
        },
        {"role": "assistant", "content": f"AR-1002: {s_esp + 1}\nAR-1003: {s_kni}"},
    ]
    assert asyncio.run(verifier(stale_history)) is False

    # Complete target set via authorized archive lookup + exact live match -> MUST PASS (no redundant get_listings required!)
    complete_history = [
        {
            "role": "tool", "tool_name": "read_tool_page",
            "content": f'{{"status": "ok", "data": {{"lookup": {{"status": "matched", "listing_id": "AR-1002", "stock": {s_esp}}}}}}}',
        },
        {
            "role": "tool", "tool_name": "read_tool_page",
            "content": f'{{"status": "ok", "data": {{"lookup": {{"status": "matched", "listing_id": "AR-1003", "stock": {s_kni}}}}}}}',
        },
        {"role": "assistant", "content": f"AR-1002: {s_esp}\nAR-1003: {s_kni}"},
    ]
    assert asyncio.run(verifier(complete_history)) is True
