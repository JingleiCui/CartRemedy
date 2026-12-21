"""Continue S6 on the checkout-bound order after the wait race left it processing."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys

import httpx

from cartremedy.runtime.state import Principal
from cartremedy.storage.postgres import PostgresStorage
from probes.run_checkpoint import (
    CaseCheckpointStore,
    dry_run_requested,
    next_case_action,
    resolve_run_dir,
    selected_cases,
)
from probes.t28_4_nl_affected import (
    REPLACEMENT,
    SKU,
    SHOPPER_P,
    answer_of,
    resource_sample,
    submit,
    swap_used,
    tools_of,
    trace_for,
    wait_applied,
    write_json as _write_json,
)

# --- user-editable config ---
OUT = resolve_run_dir(
    Path(".cache/cartremedy/evidence/T28/s6-continue"),
    sys.argv[1] if len(sys.argv) > 1 else None,
)
API = os.environ.get("CARTREMEDY_PROBE_API", "http://127.0.0.1:20941")
BOUND_ORDER_ID = os.environ.get("CARTREMEDY_S6_ORDER_ID", "")
CASES = selected_cases(["S6-legal", "S6-repeat"])
DRY_RUN = dry_run_requested()
# --- end config ---


def write_json(name: str, payload) -> None:
    (OUT / name).write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n")


def snapshot_orders(client, shop, order_ids):
    return {order_id: client.get(f"/retail/orders/{order_id}", headers=shop).json() for order_id in order_ids}


def main() -> int:
    if not BOUND_ORDER_ID:
        raise SystemExit("CARTREMEDY_S6_ORDER_ID is required; historical default order IDs are not reused")
    OUT.mkdir(parents=True, exist_ok=True)
    store = CaseCheckpointStore(
        OUT, run_id=OUT.name,
        fingerprint={
            "probe": "t28_4_s6_continue",
            "order_id": BOUND_ORDER_ID,
            "profile": os.environ.get("CARTREMEDY_MODEL_PROFILE", ""),
            "database": os.environ.get("CARTREMEDY_DATABASE_URL", "").rsplit("/", 1)[-1],
        },
        cases=CASES,
    )
    if not (OUT / "manifest.json").exists():
        store.plan()
    if DRY_RUN:
        print(json.dumps(store.dry_run(), ensure_ascii=False))
        return 0
    shopper = os.environ["CARTREMEDY_SHOPPER_TOKEN"]
    merchant = os.environ["CARTREMEDY_MERCHANT_TOKEN"]
    operator = os.environ["CARTREMEDY_OPERATOR_TOKEN"]
    db_url = os.environ["CARTREMEDY_DATABASE_URL"]
    baseline = swap_used()
    resource_sample(baseline)
    storage = PostgresStorage(db_url)
    shop = {"Authorization": f"Bearer {shopper}"}
    merch = {"Authorization": f"Bearer {merchant}"}
    fixture = {**merch, "X-Operator-Token": operator}
    results = {"bound_order_id": BOUND_ORDER_ID, "host_prep": "checkout already applied; sandbox delivery is not model success"}
    with httpx.Client(base_url=API, timeout=60, trust_env=False) as client:
        ready = client.get("/health/ready")
        ready.raise_for_status()
        write_json("ready.json", ready.json())
        listed = client.get("/retail/orders", headers=shop).json()
        others = [item["order_id"] for item in listed if item["order_id"] != BOUND_ORDER_ID]
        target_before = client.get(f"/retail/orders/{BOUND_ORDER_ID}", headers=shop).json()
        others_before = snapshot_orders(client, shop, others)
        legal_action = next_case_action(store, "S6-legal") if "S6-legal" in CASES else "skip"
        if legal_action == "reconcile":
            write_json("resume-blocked.json", {"case": "S6-legal", "reason": "started_without_terminal", "action": "reconcile_only"})
            return 2
        if legal_action == "run":
            if target_before.get("status") not in {"processing", "delivered"}:
                results["S6_prepare"] = {
                    "passed": False,
                    "reason": "bound_order_not_ready",
                    "target_before": target_before,
                }
                write_json("s6-prepare.json", results["S6_prepare"])
                store.mark_terminal("S6-legal", {"verdict": "failed", "passed": False, "reason": "bound_order_not_ready"})
                write_json("summary.json", results)
                return 1
            if target_before.get("status") == "delivered":
                delivered = None
                delivery_body = {"order_id": BOUND_ORDER_ID, "status": "already_delivered"}
                target_after = target_before
            else:
                delivered = client.post(f"/merchant/fixtures/orders/{BOUND_ORDER_ID}/delivery", headers=fixture)
                target_after = client.get(f"/retail/orders/{BOUND_ORDER_ID}", headers=shop).json()
                delivery_body = delivered.json() if delivered.headers.get("content-type", "").startswith("application/json") else delivered.text[:300]
            others_after = snapshot_orders(client, shop, others)
            results["S6_prepare"] = {
                "bound_order_id": BOUND_ORDER_ID,
                "target_before_status": target_before.get("status"),
                "delivery": delivery_body,
                "target_after_status": target_after.get("status"),
                "others_unchanged": others_before == others_after,
                "other_ids": others,
                "passed": (
                    (delivered is None or delivered.is_success)
                    and isinstance(delivery_body, dict)
                    and delivery_body.get("order_id") == BOUND_ORDER_ID
                    and target_after.get("status") == "delivered"
                    and others_before == others_after
                ),
            }
            write_json("s6-prepare.json", results["S6_prepare"])
            if not results["S6_prepare"]["passed"]:
                store.mark_terminal("S6-legal", {"verdict": "failed", "passed": False, "reason": "prepare_failed"})
                write_json("summary.json", results)
                return 1

            queen_before = client.get(f"/retail/catalog/{REPLACEMENT}", headers=shop).json()
            s6 = submit(
                client, shop,
                f"On delivered order {BOUND_ORDER_ID}, exchange the twin mattress {SKU} for the queen size {REPLACEMENT}. "
                "The item is unused and in original condition. Stage the exchange for my approval. Do not refund.",
                "t284-s6-exchange-continue", baseline,
            )
            s6_task, s6_approvals = wait_applied(client, shop, s6["task_id"], baseline, {"aftercare"})
            order = client.get(f"/retail/orders/{BOUND_ORDER_ID}", headers=shop).json()
            line = next((item for item in order.get("items", []) if item.get("product_id") == SKU), {})
            queen_after = client.get(f"/retail/catalog/{REPLACEMENT}", headers=shop).json()
            s6_trace = trace_for(storage, s6["task_id"], SHOPPER_P)
            results["S6_exchange"] = {
                "order_id": BOUND_ORDER_ID,
                "task_id": s6["task_id"],
                "task_status": s6_task["status"],
                "answer": answer_of(s6_trace),
                "tool_calls": tools_of(s6_trace),
                "approvals": s6_approvals,
                "aftercare": line.get("aftercare"),
                "queen_before": queen_before.get("stock") if queen_before.get("stock") is not None else queen_before.get("in_stock"),
                "queen_after": queen_after.get("stock") if queen_after.get("stock") is not None else queen_after.get("in_stock"),
                "passed": (
                    s6_task["status"] == "succeeded"
                    and (line.get("aftercare") or {}).get("action") == "exchange"
                    and (line.get("aftercare") or {}).get("replacement_id") == REPLACEMENT
                ),
            }
            write_json("s6-exchange.json", results["S6_exchange"])
            store.mark_terminal("S6-legal", {
                "verdict": "passed" if results["S6_exchange"]["passed"] else "failed",
                "passed": results["S6_exchange"]["passed"],
                "task_id": s6["task_id"],
            })
        elif (OUT / "s6-exchange.json").exists():
            results["S6_exchange"] = json.loads((OUT / "s6-exchange.json").read_text())

        repeat_action = next_case_action(store, "S6-repeat") if "S6-repeat" in CASES else "skip"
        if repeat_action == "reconcile":
            write_json("resume-blocked.json", {"case": "S6-repeat", "reason": "started_without_terminal", "action": "reconcile_only"})
            return 2
        if repeat_action == "run":
            queen_mid = client.get(f"/retail/catalog/{REPLACEMENT}", headers=shop).json()
            repeat = submit(
                client, shop,
                f"On delivered order {BOUND_ORDER_ID}, exchange the twin mattress {SKU} for {REPLACEMENT} again. "
                "The item is unused and in original condition. Stage the exchange for my approval.",
                "t284-s6-repeat-continue", baseline,
            )
            repeat_trace = trace_for(storage, repeat["task_id"], SHOPPER_P)
            queen_end = client.get(f"/retail/catalog/{REPLACEMENT}", headers=shop).json()
            order_after = client.get(f"/retail/orders/{BOUND_ORDER_ID}", headers=shop).json()
            line_after = next((item for item in order_after.get("items", []) if item.get("product_id") == SKU), {})
            results["S6_repeat"] = {
                "task_id": repeat["task_id"],
                "task_status": repeat["task"]["status"],
                "error": repeat["task"].get("error") or (repeat["view"] or {}).get("error_code"),
                "answer": answer_of(repeat_trace),
                "tool_calls": tools_of(repeat_trace),
                "aftercare": line_after.get("aftercare"),
                "queen_mid": queen_mid.get("stock"),
                "queen_end": queen_end.get("stock"),
                "passed": queen_mid.get("stock") == queen_end.get("stock") and repeat["task"]["status"] != "budget_exhausted",
            }
            write_json("s6-repeat.json", results["S6_repeat"])
            store.mark_terminal("S6-repeat", {
                "verdict": "passed" if results["S6_repeat"]["passed"] else "failed",
                "passed": results["S6_repeat"]["passed"],
                "task_id": repeat["task_id"],
            })
        elif (OUT / "s6-repeat.json").exists():
            results["S6_repeat"] = json.loads((OUT / "s6-repeat.json").read_text())

    write_json("summary.json", results)
    print(json.dumps({key: {"passed": value.get("passed"), "status": value.get("task_status")} for key, value in results.items() if isinstance(value, dict)}))
    return 0 if all(item.get("passed") for item in results.values() if isinstance(item, dict) and "passed" in item) else 1


if __name__ == "__main__":
    raise SystemExit(main())
