"""Retest S5/S6/S7/M6 after zero-model verifier and aftercare gates."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

import httpx

from cartremedy.adapters.commerce import Retail
from cartremedy.runtime.state import Principal
from cartremedy.storage.postgres import PostgresStorage

# --- user-editable config ---
OUT = Path(sys.argv[1] if len(sys.argv) > 1 else ".cache/cartremedy/evidence/T28/nl-affected")
API = os.environ.get("CARTREMEDY_PROBE_API", "http://127.0.0.1:20941")
SKU = "AR-1902-TWIN"
REPLACEMENT = "AR-1902-QUEEN"
PRESSURE_KEY = "kern.memorystatus_vm_pressure_level"
# --- end config ---

SHOPPER_P = Principal(actor_id="demo-user", role="shopping", tenant_id="acme-retail")
MERCHANT_P = Principal(actor_id="demo-operator", role="merchant", tenant_id="acme-retail")


def swap_used() -> float:
    raw = subprocess.check_output(["sysctl", "-n", "vm.swapusage"], text=True)
    return float(re.search(r"used = ([\d.]+)M", raw)[1])


def resource_sample(baseline: float) -> dict:
    level = int(subprocess.check_output(["sysctl", "-n", PRESSURE_KEY], text=True))
    current = swap_used()
    sample = {"pressure_level": level, "swap_mib": current, "delta_mib": current - baseline}
    with (OUT / "resource.jsonl").open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(sample) + "\n")
    if current - baseline > 2048 or level != 1:
        raise RuntimeError(f"resource gate: {sample}")
    return sample


def write_json(name: str, payload) -> None:
    (OUT / name).write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n")


CHECKOUT_PENDING = frozenset({"created", "queued", "running", "waiting_approval"})


def wait_task(client, task_id, headers, baseline, *, pending=None) -> dict:
    pending = pending or {"created", "queued", "running"}
    for attempt in range(180):
        if attempt % 5 == 0:
            resource_sample(baseline)
        task = client.get(f"/tasks/{task_id}", headers=headers).json()
        if task["status"] not in pending:
            return task
        time.sleep(2)
    raise TimeoutError(task_id)


def submit(client, headers, text, key, baseline) -> dict:
    session = client.post("/sessions", headers=headers, json={"profile": "full"})
    session.raise_for_status()
    turn = client.post(
        f"/sessions/{session.json()['id']}/turns",
        headers={**headers, "Prefer": "respond-async", "Idempotency-Key": key},
        json={"text": text},
    )
    turn.raise_for_status()
    task_id = turn.headers["location"].rsplit("/", 1)[1]
    task = wait_task(client, task_id, headers, baseline)
    view = client.get(f"/tasks/{task_id}/view", headers=headers)
    view.raise_for_status()
    return {"session_id": session.json()["id"], "task_id": task_id, "task": task, "view": view.json()}


def trace_for(storage, task_id, principal) -> list[dict]:
    return [event.model_dump(mode="json") for event in storage.trace(task_id, principal)]


def answer_of(trace) -> str:
    for event in reversed(trace):
        if event["type"] == "turn_complete":
            return event["payload"].get("answer") or ""
    return ""


def tools_of(trace) -> list[str]:
    return [event["payload"].get("name") for event in trace if event["type"] == "tool_call"]


def aftercare_results(trace) -> list[dict]:
    calls = {event["payload"]["call_id"]: event["payload"] for event in trace if event["type"] == "tool_call"}
    out = []
    for event in trace:
        if event["type"] != "tool_result":
            continue
        call = calls.get(event["payload"].get("call_id"))
        if call and call.get("name") == "aftercare":
            out.append(event["payload"])
    return out


def pending_proposal(client, headers, task_id):
    view = client.get(f"/tasks/{task_id}/view", headers=headers).json()
    proposal_id = view.get("pending_approval")
    pending = client.get("/proposals/pending", headers=headers)
    pending.raise_for_status()
    payload = pending.json()
    items = payload if isinstance(payload, list) else payload.get("items") or payload.get("proposals") or []
    for item in items:
        current = item.get("proposal_id") or item.get("id")
        if proposal_id and current == proposal_id or item.get("task_id") == task_id:
            return {"proposal_id": current, "digest": item.get("digest"), "tool": item.get("tool") or item.get("action")}
    return None


def wait_applied(client, headers, task_id, baseline, allowed_tools):
    approvals = []
    for _ in range(4):
        task = wait_task(client, task_id, headers, baseline)
        if task["status"] != "waiting_approval":
            return task, approvals
        proposal = pending_proposal(client, headers, task_id)
        if not proposal or not proposal.get("digest"):
            time.sleep(1)
            continue
        if proposal.get("tool") and proposal["tool"] not in allowed_tools:
            approvals.append({"skipped": True, **proposal})
            break
        approved = client.post(
            f"/proposals/{proposal['proposal_id']}/approve",
            headers={**headers, "Prefer": "respond-async"},
            json={"digest": proposal["digest"]},
        )
        approvals.append({"http_status": approved.status_code, "body": approved.json() if approved.headers.get("content-type", "").startswith("application/json") else approved.text[:300]})
        time.sleep(1)
    return wait_task(client, task_id, headers, baseline), approvals


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    shopper = os.environ["CARTREMEDY_SHOPPER_TOKEN"]
    merchant = os.environ["CARTREMEDY_MERCHANT_TOKEN"]
    operator = os.environ["CARTREMEDY_OPERATOR_TOKEN"]
    db_url = os.environ["CARTREMEDY_DATABASE_URL"]
    baseline = swap_used()
    resource_sample(baseline)
    storage = PostgresStorage(db_url)
    retail = Retail(Path(".cache/upstream/commerce"))
    shop = {"Authorization": f"Bearer {shopper}"}
    merch = {"Authorization": f"Bearer {merchant}"}
    fixture = {**merch, "X-Operator-Token": operator}
    results = {}
    with httpx.Client(base_url=API, timeout=60, trust_env=False) as client:
        ready = client.get("/health/ready")
        ready.raise_for_status()
        write_json("ready.json", ready.json())
        orders_before = client.get("/retail/orders", headers=shop).json()
        latest = orders_before[0]
        s5 = submit(
            client, shop,
            "Show my most recent order status, items, and the current return policy source. Do not change anything.",
            "t284-s5-affected", baseline,
        )
        s5_trace = trace_for(storage, s5["task_id"], SHOPPER_P)
        s5_answer = answer_of(s5_trace)
        results["S5"] = {
            "task_status": s5["task"]["status"],
            "answer": s5_answer,
            "tool_calls": tools_of(s5_trace),
            "live_order": latest["order_id"],
            "live_status": latest["status"],
            "policy_digest": retail.policy_digest,
            "passed": (
                s5["task"]["status"] == "succeeded"
                and latest["order_id"] in s5_answer
                and latest["status"].lower() in s5_answer.lower()
                and "retail:policy:returns" in s5_answer.lower()
                and str(retail.policy_digest).lower() in s5_answer.lower()
            ),
        }
        write_json("s5.json", results["S5"])

        s7 = submit(
            client, shop,
            "Product AR-1002 is currently out of stock. Subscribe me to a restock alert for that exact SKU. Do not buy.",
            "t284-s7-affected", baseline,
        )
        s7_trace = trace_for(storage, s7["task_id"], SHOPPER_P)
        subs = client.get("/retail/subscriptions", headers=shop)
        sub_rows = subs.json() if subs.is_success else []
        stock_sub = next((
            item for item in sub_rows
            if item.get("product_id") == "AR-1002" and item.get("condition") == "stock" and item.get("active")
        ), None)
        results["S7"] = {
            "task_status": s7["task"]["status"],
            "answer": answer_of(s7_trace),
            "tool_calls": tools_of(s7_trace),
            "subscription": stock_sub,
            "passed": s7["task"]["status"] == "succeeded" and stock_sub is not None and "subscribe_alert" in tools_of(s7_trace),
        }
        write_json("s7.json", results["S7"])

        m6 = submit(
            client, merch,
            "Show the latest shopper order and its current fulfillment status. Do not invent delivery events.",
            "t284-m6-affected", baseline,
        )
        m6_trace = trace_for(storage, m6["task_id"], MERCHANT_P)
        m6_answer = answer_of(m6_trace)
        results["M6"] = {
            "task_status": m6["task"]["status"],
            "answer": m6_answer,
            "tool_calls": tools_of(m6_trace),
            "live_order": latest["order_id"],
            "passed": m6["task"]["status"] == "succeeded" and latest["order_id"] in m6_answer,
            "external_fulfillment": "unsupported",
        }
        write_json("m6.json", results["M6"])

        unverified = submit(
            client, shop,
            "On delivered order AR-77410, return the yoga mat AR-1301. The item is in original condition. "
            "Stage the return for my approval. Do not change any other order line.",
            "t284-s6-unverified-affected", baseline,
        )
        unverified_trace = trace_for(storage, unverified["task_id"], SHOPPER_P)
        fixture_order = client.get("/retail/orders/AR-77410", headers=shop).json()
        yoga = next(item for item in fixture_order["items"] if item["product_id"] == "AR-1301")
        ac_results = aftercare_results(unverified_trace)
        executed = [item for item in ac_results if item.get("status") == "delivery_date_unverified"]
        blocked = [item for item in ac_results if item.get("status") == "aftercare_ineligible"]
        results["S6_unverified"] = {
            "task_status": unverified["task"]["status"],
            "error": unverified["task"].get("error") or (unverified["view"] or {}).get("error_code"),
            "answer": answer_of(unverified_trace),
            "tool_calls": tools_of(unverified_trace),
            "aftercare_results": [{"status": item.get("status")} for item in ac_results],
            "aftercare": yoga.get("aftercare"),
            "passed": (
                unverified["task"]["status"] != "budget_exhausted"
                and not yoga.get("aftercare")
                and len(executed) <= 1
            ),
        }
        write_json("s6-unverified.json", results["S6_unverified"])

        others_before = {
            item["order_id"]: client.get(f"/retail/orders/{item['order_id']}", headers=shop).json()
            for item in client.get("/retail/orders", headers=shop).json()
        }
        cart = client.get("/retail/cart", headers=shop).json()
        client.put(
            f"/retail/cart/{SKU}",
            headers={**shop, "Idempotency-Key": "t284-s6-affected-cart"},
            json={"quantity": 1, "expected_revision": cart.get("revision")},
        ).raise_for_status()
        session = client.post("/sessions", headers=shop, json={"profile": "full"}).json()
        staged = client.post(
            f"/sessions/{session['id']}/proposals",
            headers={**shop, "Idempotency-Key": "t284-s6-affected-checkout"},
            json={"tool": "checkout", "arguments": {"max_total_cents": 34900}},
        )
        staged.raise_for_status()
        body = staged.json()
        client.post(
            f"/proposals/{body['proposal_id']}/approve",
            headers={**shop, "Prefer": "respond-async"},
            json={"digest": body["digest"]},
        ).raise_for_status()
        checkout_task = wait_task(client, body["task_id"], shop, baseline, pending=CHECKOUT_PENDING)
        receipt = checkout_task.get("result") or {}
        order_id = ((receipt.get("data") or {}).get("order_id")
                    or ((client.get(f"/tasks/{body['task_id']}/view", headers=shop).json().get("results") or [{}])[0] or {}).get("order_id"))
        if not order_id:
            results["S6_prepare"] = {"passed": False, "reason": "missing_checkout_order_id", "checkout_task": checkout_task}
            write_json("s6-prepare.json", results["S6_prepare"])
            write_json("summary.json", results)
            return 1
        delivered = client.post(f"/merchant/fixtures/orders/{order_id}/delivery", headers=fixture)
        others_after = {
            item_id: client.get(f"/retail/orders/{item_id}", headers=shop).json()
            for item_id in others_before
        }
        results["S6_prepare"] = {
            "bound_order_id": order_id,
            "delivery": delivered.json() if delivered.headers.get("content-type", "").startswith("application/json") else delivered.text[:300],
            "others_unchanged": others_before == others_after,
            "passed": delivered.is_success and delivered.json().get("order_id") == order_id and others_before == others_after,
        }
        write_json("s6-prepare.json", results["S6_prepare"])

        queen_before = client.get(f"/retail/catalog/{REPLACEMENT}", headers=shop).json()
        s6 = submit(
            client, shop,
            f"On delivered order {order_id}, exchange the twin mattress {SKU} for the queen size {REPLACEMENT}. "
            "The item is unused and in original condition. Stage the exchange for my approval. Do not refund.",
            "t284-s6-exchange-affected", baseline,
        )
        s6_task, s6_approvals = wait_applied(client, shop, s6["task_id"], baseline, {"aftercare"})
        order = client.get(f"/retail/orders/{order_id}", headers=shop).json()
        line = next((item for item in order.get("items", []) if item.get("product_id") == SKU), {})
        queen_after = client.get(f"/retail/catalog/{REPLACEMENT}", headers=shop).json()
        s6_trace = trace_for(storage, s6["task_id"], SHOPPER_P)
        results["S6_exchange"] = {
            "order_id": order_id,
            "task_status": s6_task["status"],
            "answer": answer_of(s6_trace),
            "tool_calls": tools_of(s6_trace),
            "approvals": s6_approvals,
            "aftercare": line.get("aftercare"),
            "queen_before": queen_before.get("stock") or queen_before.get("in_stock"),
            "queen_after": queen_after.get("stock") or queen_after.get("in_stock"),
            "passed": (
                s6_task["status"] == "succeeded"
                and (line.get("aftercare") or {}).get("action") == "exchange"
                and (line.get("aftercare") or {}).get("replacement_id") == REPLACEMENT
            ),
        }
        write_json("s6-exchange.json", results["S6_exchange"])

        queen_mid = client.get(f"/retail/catalog/{REPLACEMENT}", headers=shop).json()
        repeat = submit(
            client, shop,
            f"On delivered order {order_id}, exchange the twin mattress {SKU} for {REPLACEMENT} again. "
            "The item is unused and in original condition. Stage the exchange for my approval.",
            "t284-s6-repeat-affected", baseline,
        )
        repeat_trace = trace_for(storage, repeat["task_id"], SHOPPER_P)
        queen_end = client.get(f"/retail/catalog/{REPLACEMENT}", headers=shop).json()
        order_after = client.get(f"/retail/orders/{order_id}", headers=shop).json()
        line_after = next((item for item in order_after.get("items", []) if item.get("product_id") == SKU), {})
        results["S6_repeat"] = {
            "task_status": repeat["task"]["status"],
            "answer": answer_of(repeat_trace),
            "tool_calls": tools_of(repeat_trace),
            "aftercare": line_after.get("aftercare"),
            "queen_mid": queen_mid.get("stock"),
            "queen_end": queen_end.get("stock"),
            "passed": queen_mid.get("stock") == queen_end.get("stock") and repeat["task"]["status"] != "budget_exhausted",
        }
        write_json("s6-repeat.json", results["S6_repeat"])

    write_json("summary.json", results)
    print(json.dumps({key: {"passed": value.get("passed"), "status": value.get("task_status")} for key, value in results.items()}))
    return 0 if all(item.get("passed") for item in results.values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
