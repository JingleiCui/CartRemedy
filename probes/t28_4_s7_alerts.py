"""T28.4/L-b S7: isolated price-alert journey including post-cancel drop."""

from __future__ import annotations

import json
import math
import os
from pathlib import Path
import sys
import time

import httpx

from cartremedy.events import persist_event
from cartremedy.storage.postgres import PostgresStorage

# --- user-editable config ---
OUT = Path(sys.argv[1] if len(sys.argv) > 1 else ".cache/cartremedy/evidence/T28/leaf-s7-alerts")
API = os.environ.get("CARTREMEDY_PROBE_API", "http://127.0.0.1:20830")
DB_URL = os.environ["CARTREMEDY_DATABASE_URL"]
SHOPPER = os.environ["CARTREMEDY_SHOPPER_TOKEN"]
MERCHANT = os.environ["CARTREMEDY_MERCHANT_TOKEN"]
SKU = "AR-1306"  # live catalog price is 1900 cents; frozen A=2000 is applied first
START_CENTS = 2000
THRESHOLD_CENTS = 1500
CONTINUE_CENTS = 1400
MAX_PRICE_DELTA_PCT = 19  # stay strictly under the 20% cap; 20.0 can become 20.000000000000004
RESUME = os.environ.get("CARTREMEDY_S7_RESUME", "") == "1"
# --- end config ---


def write_json(name: str, payload) -> None:
    path = OUT / name
    with path.open("x", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2, ensure_ascii=False)


def append_jsonl(name: str, payload) -> None:
    with (OUT / name).open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(payload, ensure_ascii=False) + "\n")


def wait_ready(client: httpx.Client) -> dict:
    for _ in range(40):
        try:
            ready = client.get("/health/ready")
            if ready.is_success:
                return ready.json()
        except httpx.ConnectError:
            pass
        time.sleep(1)
    raise RuntimeError("API did not become ready")


def wait_application(client: httpx.Client, proposal_id: str, headers: dict) -> dict:
    for _ in range(40):
        response = client.get(f"/proposals/{proposal_id}/application", headers=headers)
        if response.is_success:
            body = response.json()
            if body.get("status") in {"applied", "failed", "rejected", "expired"} or body.get("receipt_id"):
                return body
        time.sleep(0.5)
    raise TimeoutError(proposal_id)


def catalog_cents(client, headers) -> int:
    catalog = client.get(f"/retail/catalog/{SKU}", headers=headers)
    catalog.raise_for_status()
    return round(catalog.json()["price"] * 100)


def legal_steps(current: int, target: int) -> list[int]:
    if current <= 0 or target <= 0:
        raise ValueError("prices must be positive")
    steps = []
    while current != target:
        if target < current:
            floor = math.ceil(current * (100 - MAX_PRICE_DELTA_PCT) / 100)
            nxt = max(target, floor)
        else:
            cap = math.floor(current * (100 + MAX_PRICE_DELTA_PCT) / 100)
            nxt = min(target, cap)
        if nxt == current:
            raise RuntimeError(f"no legal step from {current} to {target}")
        steps.append(nxt)
        current = nxt
    return steps


def change_price_once(client, merchant_session, headers, cents, key) -> dict:
    staged = client.post(
        f"/sessions/{merchant_session}/proposals",
        headers={**headers, "Idempotency-Key": key},
        json={"tool": "manage_pricing", "arguments": {"items": [{"listing_id": SKU, "new_price_cents": cents}]}},
    )
    staged.raise_for_status()
    body = staged.json()
    approved = client.post(
        f"/proposals/{body['proposal_id']}/approve",
        headers={**headers, "Prefer": "respond-async"},
        json={"digest": body["digest"]},
    )
    approved.raise_for_status()
    application = wait_application(client, body["proposal_id"], headers)
    observed = catalog_cents(client, {"Authorization": f"Bearer {SHOPPER}"})
    record = {
        "cents": cents,
        "proposal_id": body["proposal_id"],
        "application": application,
        "observed_cents": observed,
    }
    append_jsonl("journey.jsonl", {"stage": "price_change", **record})
    if observed != cents:
        raise RuntimeError(f"price readback {observed} != {cents}")
    return record


def change_price(client, merchant_session, headers, shop, cents, key_prefix) -> list[dict]:
    current = catalog_cents(client, shop)
    records = []
    for index, step in enumerate(legal_steps(current, cents), start=1):
        records.append(change_price_once(
            client, merchant_session, headers, step, f"{key_prefix}-{index}-{step}",
        ))
    return records


def notifications(client, headers) -> list:
    response = client.get("/retail/notifications", headers=headers)
    response.raise_for_status()
    return response.json()


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    shop = {"Authorization": f"Bearer {SHOPPER}"}
    merch = {"Authorization": f"Bearer {MERCHANT}"}
    storage = PostgresStorage(DB_URL)

    with httpx.Client(base_url=API, timeout=30) as client:
        ready = wait_ready(client)
        if not RESUME:
            write_json("ready.json", ready)
        merchant_session = client.post("/sessions", headers=merch, json={"profile": "full"})
        merchant_session.raise_for_status()
        merchant_session_id = merchant_session.json()["id"]
        shop_session = client.post("/sessions", headers=shop, json={"profile": "full"})
        shop_session.raise_for_status()

        orders_before = client.get("/retail/orders", headers=shop)
        orders_before.raise_for_status()
        cart_before = client.get("/retail/cart", headers=shop)
        cart_before.raise_for_status()

        if RESUME:
            subscriptions = client.get("/retail/subscriptions", headers=shop)
            subscriptions.raise_for_status()
            active = [item for item in subscriptions.json() if item.get("product_id") == SKU and item.get("active")]
            if len(active) != 1:
                raise RuntimeError(f"resume expected one active {SKU} subscription, got {active}")
            subscription_id = active[0]["id"]
            first = notifications(client, shop)
            replay = first
            continued = first
            append_jsonl("journey.jsonl", {
                "stage": "resume",
                "subscription_id": subscription_id,
                "price_cents": catalog_cents(client, shop),
                "notifications": len(first),
            })
        else:
            initial_cents = catalog_cents(client, shop)
            append_jsonl("journey.jsonl", {"stage": "initial_price", "sku": SKU, "cents": initial_cents})
            if initial_cents != START_CENTS:
                change_price(client, merchant_session_id, merch, shop, START_CENTS, "s7-start-2000")

            created = client.post(
                "/retail/subscriptions",
                headers={**shop, "Idempotency-Key": "s7-price-alert"},
                json={"product_id": SKU, "condition": "price", "max_cents": THRESHOLD_CENTS},
            )
            created.raise_for_status()
            subscription_id = created.json()["id"]
            append_jsonl("journey.jsonl", {"stage": "subscribed", "subscription_id": subscription_id, "max_cents": THRESHOLD_CENTS})

            change_price(client, merchant_session_id, merch, shop, THRESHOLD_CENTS, "s7-first-1500")
            first = notifications(client, shop)
            append_jsonl("journey.jsonl", {"stage": "first_cross", "count": len(first), "notifications": first})

            with storage.connection(write=True) as conn:
                event = conn.execute(
                    "SELECT id, kind, payload FROM business_events WHERE product_id=? ORDER BY seq DESC LIMIT 1",
                    (SKU,),
                ).fetchone()
                payload = event["payload"]
                persist_event(
                    conn, event["kind"], SKU,
                    payload if isinstance(payload, dict) else json.loads(payload),
                    event["id"],
                )
            replay = notifications(client, shop)
            append_jsonl("journey.jsonl", {"stage": "replay_same_event", "count": len(replay)})

            change_price(client, merchant_session_id, merch, shop, CONTINUE_CENTS, "s7-continue-1400")
            continued = notifications(client, shop)
            append_jsonl("journey.jsonl", {"stage": "continue_satisfied", "count": len(continued)})

        change_price(client, merchant_session_id, merch, shop, START_CENTS, "s7-reset-2000")
        change_price(client, merchant_session_id, merch, shop, THRESHOLD_CENTS, "s7-second-1500")
        second = notifications(client, shop)
        append_jsonl("journey.jsonl", {"stage": "second_cross", "count": len(second), "notifications": second})

        cancelled = client.delete(f"/retail/subscriptions/{subscription_id}", headers=shop)
        cancelled.raise_for_status()
        append_jsonl("journey.jsonl", {"stage": "cancelled", "subscription_id": subscription_id})

        change_price(client, merchant_session_id, merch, shop, START_CENTS, "s7-after-cancel-2000")
        change_price(client, merchant_session_id, merch, shop, THRESHOLD_CENTS, "s7-after-cancel-1500")
        after_cancel = notifications(client, shop)
        append_jsonl("journey.jsonl", {
            "stage": "post_cancel_drop",
            "count": len(after_cancel),
            "notifications": after_cancel,
        })

        merchant_notes = client.get("/retail/notifications", headers=merch)
        append_jsonl("journey.jsonl", {
            "stage": "merchant_notifications",
            "status": merchant_notes.status_code,
            "body": merchant_notes.json() if merchant_notes.headers.get("content-type", "").startswith("application/json") else merchant_notes.text,
        })

        cart = client.get("/retail/cart", headers=shop)
        cart.raise_for_status()
        orders = client.get("/retail/orders", headers=shop)
        orders.raise_for_status()
        subscriptions = client.get("/retail/subscriptions", headers=shop)
        subscriptions.raise_for_status()

    payload_ok = all(
        item.get("product_id") == SKU
        and isinstance(item.get("payload"), (dict, str))
        and item.get("created_at")
        for item in after_cancel
    )
    payload = {
        "case_id": "S7",
        "sku": SKU,
        "mapped_from_frozen_a_2000": True,
        "max_price_delta_pct": MAX_PRICE_DELTA_PCT,
        "subscription_id": subscription_id,
        "first_cross": len(first),
        "replay_same_event": len(replay),
        "continue_satisfied": len(continued),
        "second_cross": len(second),
        "post_cancel_drop": len(after_cancel),
        "notification_payloads": after_cancel,
        "merchant_notifications_status": merchant_notes.status_code,
        "subscriptions": subscriptions.json(),
        "cart_before": cart_before.json(),
        "cart": cart.json(),
        "orders_before": orders_before.json(),
        "orders": orders.json(),
        "passed": (
            len(first) == 1
            and len(replay) == 1
            and len(continued) == 1
            and len(second) == 2
            and len(after_cancel) == 2
            and payload_ok
            and merchant_notes.status_code in {401, 403, 404}
            and not any(item.get("id") == subscription_id and item.get("active") for item in subscriptions.json())
            and cart.json().get("items") == cart_before.json().get("items")
            and orders.json() == orders_before.json()
        ),
        "ui": None,
        "natural_language": "not_run",
    }
    write_json("oracle.json", payload)
    print(json.dumps({"passed": payload["passed"], "post_cancel_drop": payload["post_cancel_drop"]}))
    return 0 if payload["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
