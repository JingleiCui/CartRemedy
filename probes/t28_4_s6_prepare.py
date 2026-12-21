"""Host-prepare a verified delivered order for S6 without touching other orders."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import time

import httpx

# --- user-editable config ---
OUT = Path(sys.argv[1] if len(sys.argv) > 1 else ".cache/cartremedy/evidence/T28/s6-prepare")
API = os.environ.get("CARTREMEDY_PROBE_API", "http://127.0.0.1:20941")
SKU = os.environ.get("CARTREMEDY_S6_SKU", "AR-1902-TWIN")
REPLACEMENT = os.environ.get("CARTREMEDY_S6_REPLACEMENT", "AR-1902-QUEEN")
MAX_TOTAL_CENTS = int(os.environ.get("CARTREMEDY_S6_MAX_TOTAL_CENTS", "34900"))
WAIT_SECONDS = 90
# --- end config ---

CHECKOUT_PENDING = frozenset({"created", "queued", "running", "waiting_approval"})


def write_json(name: str, payload) -> None:
    (OUT / name).write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n")


def wait_checkout_applied(client, task_id: str, headers, *, timeout_s: int = WAIT_SECONDS) -> dict:
    deadline = time.monotonic() + timeout_s
    last = None
    while time.monotonic() < deadline:
        last = client.get(f"/tasks/{task_id}", headers=headers).json()
        status = last.get("status")
        if status not in CHECKOUT_PENDING:
            return last
        time.sleep(1)
    raise TimeoutError(f"checkout task {task_id} still {None if last is None else last.get('status')}")


def bind_checkout_target(storage, retail, shopper, *, order_id, owner, task_id, checkout_status, proposal_id):
    if checkout_status != "applied":
        raise ValueError("checkout_not_applied")
    if not order_id or not str(order_id).startswith("CR-"):
        raise ValueError("missing_order_id")
    with storage.connection() as conn:
        order = retail.order(conn, shopper, order_id)
        revision_row = conn.execute(
            "SELECT revision FROM retail_state WHERE kind='order' AND id=?", (order_id,),
        ).fetchone()
    if order is None:
        raise ValueError("order_not_found")
    if owner != shopper.actor_id:
        raise ValueError("owner_mismatch")
    if order["status"] != "processing":
        raise ValueError("not_processing")
    return {
        "order_id": order_id,
        "owner": owner,
        "task_id": task_id,
        "proposal_id": proposal_id,
        "revision": None if revision_row is None else revision_row["revision"],
        "status": order["status"],
        "items": order.get("items") or [],
    }


def deliver_bound_order(storage, retail, merchant, target: dict) -> dict:
    with storage.connection() as conn:
        current = conn.execute(
            "SELECT revision, body FROM retail_state WHERE kind='order' AND id=?",
            (target["order_id"],),
        ).fetchone()
    if current is None:
        raise ValueError("order_not_found")
    body = json.loads(current["body"])
    if body.get("status") != "processing":
        raise ValueError("not_processing")
    if target.get("revision") is not None and current["revision"] != target["revision"]:
        raise ValueError("revision_changed")
    with storage.connection(write=True) as conn:
        return retail.deliver_fixture(conn, merchant, target["order_id"])


def _related_snapshot(client, shop_headers, merchant_headers, order_id: str) -> dict:
    order = client.get(f"/retail/orders/{order_id}", headers=shop_headers)
    merchant = client.get(f"/merchant/orders/{order_id}", headers=merchant_headers)
    return {
        "shopper_http": order.status_code,
        "shopper": order.json() if order.headers.get("content-type", "").startswith("application/json") else order.text[:300],
        "merchant_http": merchant.status_code,
        "merchant": merchant.json() if merchant.headers.get("content-type", "").startswith("application/json") else merchant.text[:300],
    }


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    shopper = os.environ["CARTREMEDY_SHOPPER_TOKEN"]
    merchant = os.environ["CARTREMEDY_MERCHANT_TOKEN"]
    operator = os.environ["CARTREMEDY_OPERATOR_TOKEN"]
    shop = {"Authorization": f"Bearer {shopper}"}
    merch = {"Authorization": f"Bearer {merchant}", "X-Operator-Token": operator}
    with httpx.Client(base_url=API, timeout=60, trust_env=False) as client:
        client.get("/health/ready").raise_for_status()
        before_orders = client.get("/retail/orders", headers=shop).json()
        cart = client.get("/retail/cart", headers=shop).json()
        updated = client.put(
            f"/retail/cart/{SKU}",
            headers={**shop, "Idempotency-Key": f"t284-s6-prep-cart-{SKU}"},
            json={"quantity": 1, "expected_revision": cart.get("revision")},
        )
        updated.raise_for_status()
        session = client.post("/sessions", headers=shop, json={"profile": "full"})
        session.raise_for_status()
        staged = client.post(
            f"/sessions/{session.json()['id']}/proposals",
            headers={**shop, "Idempotency-Key": f"t284-s6-prep-checkout-{SKU}"},
            json={"tool": "checkout", "arguments": {"max_total_cents": MAX_TOTAL_CENTS}},
        )
        staged.raise_for_status()
        body = staged.json()
        approved = client.post(
            f"/proposals/{body['proposal_id']}/approve",
            headers={**shop, "Prefer": "respond-async"},
            json={"digest": body["digest"]},
        )
        approved.raise_for_status()
        task = wait_checkout_applied(client, body["task_id"], shop)
        if task.get("status") not in {"succeeded", "partial"}:
            write_json("prepare.json", {"checkout_task": task, "error": "checkout_not_applied"})
            return 1
        receipt = task.get("result") or {}
        order_id = ((receipt.get("data") or {}).get("order_id")
                    or (approved.json().get("data") or {}).get("order_id"))
        if not order_id:
            view = client.get(f"/tasks/{body['task_id']}/view", headers=shop).json()
            order_id = ((view.get("results") or [{}])[0] or {}).get("order_id")
        if not order_id:
            write_json("prepare.json", {"checkout_task": task, "error": "missing_checkout_order_id"})
            return 1
        target_before = _related_snapshot(client, shop, merch, order_id)
        others_before = {
            item["order_id"]: _related_snapshot(client, shop, merch, item["order_id"])
            for item in before_orders if item["order_id"] != order_id
        }
        delivered = client.post(f"/merchant/fixtures/orders/{order_id}/delivery", headers=merch)
        target_after = _related_snapshot(client, shop, merch, order_id)
        others_after = {
            item_id: _related_snapshot(client, shop, merch, item_id) for item_id in others_before
        }
        options = client.get(
            f"/retail/orders/{order_id}/aftercare-options",
            headers=shop, params={"product_id": SKU},
        )
        result = {
            "sku": SKU,
            "replacement": REPLACEMENT,
            "checkout_task_id": body["task_id"],
            "checkout_task": task.get("status"),
            "bound_order_id": order_id,
            "target_before": target_before,
            "delivery_http": delivered.status_code,
            "delivery": delivered.json() if delivered.headers.get("content-type", "").startswith("application/json") else delivered.text[:300],
            "target_after": target_after,
            "others_unchanged": others_before == others_after,
            "aftercare_options_http": options.status_code,
            "aftercare_options": options.json() if options.headers.get("content-type", "").startswith("application/json") else options.text[:400],
        }
        write_json("prepare.json", result)
        print(json.dumps({
            "order_id": order_id,
            "checkout_task": task.get("status"),
            "delivery_http": delivered.status_code,
            "others_unchanged": result["others_unchanged"],
        }))
        delivered_id = result["delivery"].get("order_id") if isinstance(result["delivery"], dict) else None
        return 0 if delivered.is_success and delivered_id == order_id and result["others_unchanged"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
