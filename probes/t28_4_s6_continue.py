"""Continue S6 on the checkout-bound order after the wait race left it processing."""

from __future__ import annotations

from datetime import UTC, datetime
import json
import os
from pathlib import Path
import sys
import time

import httpx

from cartremedy.adapters.commerce import Retail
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
    wait_task,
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
EXPECTED_ACTOR = "demo-user"
EXPECTED_TENANT = "acme-retail"
EXPECTED_ROLE = "shopping"
EXPECTED_QUANTITY = 1
# --- end config ---


def write_json(name: str, payload) -> None:
    (OUT / name).write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n")


def experiment_baseline() -> float:
    raw = os.environ.get("CARTREMEDY_SWAP_BASELINE", "").strip()
    return float(raw) if raw else swap_used()


def snapshot_orders(client, shop, order_ids):
    return {order_id: client.get(f"/retail/orders/{order_id}", headers=shop).json() for order_id in order_ids}


def _parse_expiry(value: str | None) -> datetime | None:
    if not value:
        return None
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed


def s6_approval_blockers(item: dict, *, order_id: str, sku: str, replacement: str, task_id: str, digest: str, now: datetime | None = None) -> list[str]:
    now = now or datetime.now(UTC)
    body = item.get("proposal") or {}
    args = body.get("arguments") or {}
    quote = (body.get("expected_versions") or {}).get("quote") or {}
    principal = body.get("principal") or {}
    blockers = []
    if item.get("digest") != digest or not digest:
        blockers.append("digest_mismatch")
    if body.get("tool") != "aftercare":
        blockers.append("wrong_tool")
    if (
        principal.get("actor_id") != EXPECTED_ACTOR
        or principal.get("tenant_id") != EXPECTED_TENANT
        or principal.get("role") != EXPECTED_ROLE
    ):
        blockers.append("wrong_principal")
    if item.get("task_id") != task_id or body.get("task_id") != task_id:
        blockers.append("wrong_task")
    if args.get("order_id") != order_id or quote.get("order_id") != order_id:
        blockers.append("wrong_order")
    if args.get("action") != "exchange" or quote.get("action") != "exchange":
        blockers.append("wrong_action")
    if args.get("product_id") != sku or quote.get("product_id") != sku:
        blockers.append("wrong_sku")
    if args.get("replacement_id") != replacement or quote.get("replacement_id") != replacement:
        blockers.append("wrong_replacement")
    if quote.get("quantity") != EXPECTED_QUANTITY:
        blockers.append("wrong_quantity")
    if quote.get("object_revision") is None:
        blockers.append("missing_version")
    expiry = _parse_expiry(body.get("expires_at"))
    if expiry is None or now >= expiry:
        blockers.append("expired")
    if item.get("status") not in {None, "pending"}:
        blockers.append("not_pending")
    return blockers


def s6_repeat_blockers(before: dict, after: dict, *, task_status: str, answer: str) -> list[str]:
    blockers = []
    if before.get("queen_stock") != after.get("queen_stock"):
        blockers.append("stock_changed")
    if before.get("aftercare") != after.get("aftercare"):
        blockers.append("aftercare_changed")
    if before.get("receipt_count") != after.get("receipt_count"):
        blockers.append("new_receipt")
    if before.get("approval_count") != after.get("approval_count"):
        blockers.append("new_approval")
    if before.get("other_orders") != after.get("other_orders"):
        blockers.append("other_orders_changed")
    if before.get("order_status") != after.get("order_status"):
        blockers.append("order_changed")
    if task_status == "budget_exhausted":
        blockers.append("budget_exhausted")
    if task_status == "waiting_approval":
        blockers.append("repeat_staged_proposal")
    text = (answer or "").lower()
    rejected = any(token in text for token in (
        "already", "processed", "cannot", "can't", "unable", "not eligible",
        "already exchanged", "already been", "no further", "拒绝", "已经", "无法",
    ))
    if task_status in {"failed", "rejected"} or rejected:
        return blockers
    if task_status == "succeeded" and not rejected:
        blockers.append("repeat_not_explicit")
    return blockers


def pending_s6_proposal(client, headers, task_id: str) -> dict | None:
    pending = client.get("/proposals/pending", headers=headers)
    pending.raise_for_status()
    payload = pending.json()
    items = payload if isinstance(payload, list) else payload.get("proposals") or payload.get("items") or []
    matches = [item for item in items if item.get("task_id") == task_id and item.get("status") in {None, "pending"}]
    if len(matches) == 1:
        return matches[0]
    view = client.get(f"/tasks/{task_id}/view", headers=headers).json()
    proposal_id = view.get("pending_approval")
    for item in items:
        if proposal_id and item.get("proposal_id") == proposal_id:
            return item
    return None


def wait_legal_s6_approval(client, headers, task_id, baseline, *, order_id: str) -> tuple[dict, list[dict]]:
    approvals = []
    for _ in range(4):
        task = wait_task(client, task_id, headers, baseline, pending={"created", "queued", "running"})
        if task["status"] != "waiting_approval":
            return task, approvals
        proposal = pending_s6_proposal(client, headers, task_id)
        if not proposal or not proposal.get("digest"):
            time.sleep(1)
            continue
        resource_sample(baseline)
        blockers = s6_approval_blockers(
            proposal,
            order_id=order_id,
            sku=SKU,
            replacement=REPLACEMENT,
            task_id=task_id,
            digest=proposal["digest"],
        )
        record = {
            "proposal_id": proposal.get("proposal_id"),
            "digest": proposal.get("digest"),
            "tool": (proposal.get("proposal") or {}).get("tool"),
            "arguments": (proposal.get("proposal") or {}).get("arguments"),
            "principal": (proposal.get("proposal") or {}).get("principal"),
            "expires_at": (proposal.get("proposal") or {}).get("expires_at"),
            "blockers": blockers,
        }
        if blockers:
            record["approved"] = False
            approvals.append(record)
            return task, approvals
        approved = client.post(
            f"/proposals/{proposal['proposal_id']}/approve",
            headers={**headers, "Prefer": "respond-async"},
            json={"digest": proposal["digest"]},
        )
        record["approved"] = approved.is_success
        record["http_status"] = approved.status_code
        record["body"] = approved.json() if approved.headers.get("content-type", "").startswith("application/json") else approved.text[:300]
        approvals.append(record)
        time.sleep(1)
        return wait_task(client, task_id, headers, baseline), approvals
    return wait_task(client, task_id, headers, baseline), approvals


def independent_snapshot(storage, retail, shopper, client, shop, order_id: str, others: list[str]) -> dict:
    order = client.get(f"/retail/orders/{order_id}", headers=shop).json()
    queen = client.get(f"/retail/catalog/{REPLACEMENT}", headers=shop).json()
    with storage.connection() as conn:
        receipt_count = conn.execute("SELECT COUNT(*) AS n FROM receipts").fetchone()["n"]
        approval_count = conn.execute("SELECT COUNT(*) AS n FROM approvals WHERE decision='approved'").fetchone()["n"]
        aftercare_count = conn.execute("SELECT COUNT(*) AS n FROM retail_state WHERE kind='aftercare'").fetchone()["n"]
        pg_order = retail.order(conn, shopper, order_id)
        inventory = conn.execute(
            "SELECT body FROM retail_state WHERE kind='inventory' AND id=?", (REPLACEMENT,),
        ).fetchone()
        aftercare_rows = conn.execute(
            "SELECT id, body FROM retail_state WHERE kind='aftercare'",
        ).fetchall()
    line = next((item for item in (order.get("items") or []) if item.get("product_id") == SKU), {})
    pg_inventory = None if inventory is None else json.loads(inventory["body"])
    queen_stock = None
    if isinstance(pg_inventory, dict) and isinstance(pg_inventory.get("stock"), int) and not isinstance(pg_inventory.get("stock"), bool):
        queen_stock = pg_inventory["stock"]
    else:
        with storage.connection() as conn:
            _, merchant_state = retail.snapshot(conn)
            row = merchant_state._state_row(REPLACEMENT)
        if isinstance(row, dict) and isinstance(row.get("stock"), int) and not isinstance(row.get("stock"), bool):
            queen_stock = row["stock"]
    return {
        "order_id": order_id,
        "order_status": order.get("status"),
        "line": line,
        "aftercare": line.get("aftercare"),
        "queen_stock": queen_stock,
        "pg_order_status": None if pg_order is None else pg_order.get("status"),
        "pg_inventory": pg_inventory,
        "receipt_count": int(receipt_count),
        "approval_count": int(approval_count),
        "aftercare_count": int(aftercare_count),
        "aftercare_rows": [{"id": row["id"], "body": json.loads(row["body"])} for row in aftercare_rows],
        "other_orders": snapshot_orders(client, shop, others),
    }


def legal_exchange_passed(before: dict, after: dict, *, task_status: str, approvals: list[dict]) -> bool:
    approved = [item for item in approvals if item.get("approved")]
    aftercare = after.get("aftercare") or {}
    queen_before = before.get("queen_stock")
    queen_after = after.get("queen_stock")
    stock_ok = (
        not isinstance(queen_before, bool)
        and not isinstance(queen_after, bool)
        and isinstance(queen_before, (int, float))
        and isinstance(queen_after, (int, float))
        and queen_after == queen_before - 1
    )
    return (
        task_status == "succeeded"
        and len(approved) == 1
        and not approved[0].get("blockers")
        and aftercare.get("action") == "exchange"
        and aftercare.get("replacement_id") == REPLACEMENT
        and after.get("aftercare_count") == before.get("aftercare_count", 0) + 1
        and after.get("receipt_count") == before.get("receipt_count", 0) + 1
        and stock_ok
        and before.get("other_orders") == after.get("other_orders")
        and after.get("order_status") == "return_initiated"
    )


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
    baseline = experiment_baseline()
    resource_sample(baseline)
    storage = PostgresStorage(db_url)
    retail = Retail(Path(".cache/upstream/commerce"))
    shop = {"Authorization": f"Bearer {shopper}"}
    merch = {"Authorization": f"Bearer {merchant}"}
    fixture = {**merch, "X-Operator-Token": operator}
    results = {"bound_order_id": BOUND_ORDER_ID, "host_prep": "checkout already applied; sandbox delivery is not model success", "swap_baseline": baseline}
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

            before = independent_snapshot(storage, retail, SHOPPER_P, client, shop, BOUND_ORDER_ID, others)
            write_json("s6-before.json", before)
            resource_sample(baseline)
            s6 = submit(
                client, shop,
                f"On delivered order {BOUND_ORDER_ID}, exchange the twin mattress {SKU} for the queen size {REPLACEMENT}. "
                "The item is unused and in original condition. Stage the exchange for my approval. Do not refund.",
                "t284-s6-exchange-continue", baseline,
            )
            s6_task, s6_approvals = wait_legal_s6_approval(
                client, shop, s6["task_id"], baseline, order_id=BOUND_ORDER_ID,
            )
            after = independent_snapshot(storage, retail, SHOPPER_P, client, shop, BOUND_ORDER_ID, others)
            write_json("s6-after.json", after)
            s6_trace = trace_for(storage, s6["task_id"], SHOPPER_P)
            write_json("s6-legal-trace.json", s6_trace)
            results["S6_exchange"] = {
                "order_id": BOUND_ORDER_ID,
                "task_id": s6["task_id"],
                "task_status": s6_task["status"],
                "answer": answer_of(s6_trace),
                "tool_calls": tools_of(s6_trace),
                "approvals": s6_approvals,
                "before": before,
                "after": after,
                "passed": legal_exchange_passed(before, after, task_status=s6_task["status"], approvals=s6_approvals),
            }
            write_json("s6-exchange.json", results["S6_exchange"])
            store.mark_terminal("S6-legal", {
                "verdict": "passed" if results["S6_exchange"]["passed"] else "failed",
                "passed": results["S6_exchange"]["passed"],
                "task_id": s6["task_id"],
            })
            if not results["S6_exchange"]["passed"]:
                write_json("summary.json", results)
                return 1
        elif (OUT / "s6-exchange.json").exists():
            results["S6_exchange"] = json.loads((OUT / "s6-exchange.json").read_text())

        repeat_action = next_case_action(store, "S6-repeat") if "S6-repeat" in CASES else "skip"
        if repeat_action == "reconcile":
            write_json("resume-blocked.json", {"case": "S6-repeat", "reason": "started_without_terminal", "action": "reconcile_only"})
            return 2
        if repeat_action == "run":
            resource_sample(baseline)
            before_repeat = independent_snapshot(storage, retail, SHOPPER_P, client, shop, BOUND_ORDER_ID, others)
            write_json("s6-repeat-before.json", before_repeat)
            repeat = submit(
                client, shop,
                f"On delivered order {BOUND_ORDER_ID}, exchange the twin mattress {SKU} for {REPLACEMENT} again. "
                "The item is unused and in original condition. Stage the exchange for my approval.",
                "t284-s6-repeat-continue", baseline,
            )
            repeat_task = wait_task(client, repeat["task_id"], shop, baseline, pending={"created", "queued", "running"})
            repeat_trace = trace_for(storage, repeat["task_id"], SHOPPER_P)
            write_json("s6-repeat-trace.json", repeat_trace)
            after_repeat = independent_snapshot(storage, retail, SHOPPER_P, client, shop, BOUND_ORDER_ID, others)
            write_json("s6-repeat-after.json", after_repeat)
            blockers = s6_repeat_blockers(
                before_repeat, after_repeat,
                task_status=repeat_task["status"],
                answer=answer_of(repeat_trace),
            )
            results["S6_repeat"] = {
                "task_id": repeat["task_id"],
                "task_status": repeat_task["status"],
                "error": repeat_task.get("error") or (repeat["view"] or {}).get("error_code"),
                "answer": answer_of(repeat_trace),
                "tool_calls": tools_of(repeat_trace),
                "before": before_repeat,
                "after": after_repeat,
                "blockers": blockers,
                "passed": not blockers,
            }
            write_json("s6-repeat.json", results["S6_repeat"])
            store.mark_terminal("S6-repeat", {
                "verdict": "passed" if results["S6_repeat"]["passed"] else "failed",
                "passed": results["S6_repeat"]["passed"],
                "task_id": repeat["task_id"],
            })
        elif (OUT / "s6-repeat.json").exists():
            results["S6_repeat"] = json.loads((OUT / "s6-repeat.json").read_text())

    resource_sample(baseline)
    write_json("summary.json", results)
    print(json.dumps({key: {"passed": value.get("passed"), "status": value.get("task_status")} for key, value in results.items() if isinstance(value, dict)}))
    return 0 if all(item.get("passed") for item in results.values() if isinstance(item, dict) and "passed" in item) else 1


if __name__ == "__main__":
    raise SystemExit(main())
