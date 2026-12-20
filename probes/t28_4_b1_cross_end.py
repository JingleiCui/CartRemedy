"""T28.4/L-b B1: same isolated DB cross-end price, quote, order, receipt journey."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import time

import httpx

# --- user-editable config ---
OUT = Path(sys.argv[1] if len(sys.argv) > 1 else ".cache/cartremedy/evidence/T28/leaf-b1-cross-end")
API = os.environ.get("CARTREMEDY_PROBE_API", "http://127.0.0.1:20830")
SKU_A = "AR-1301"
SKU_B = "AR-1304"
PROMO_START = "2026-12-01"
PROMO_END = "2026-12-31"
PROMO_DISCOUNT_PCT = 10
MAX_PRICE_DELTA_PCT = 19
# --- end config ---


def write_json(name: str, payload) -> None:
    with (OUT / name).open("x", encoding="utf-8") as handle:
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


def wait_application(client, proposal_id, headers) -> dict:
    for _ in range(50):
        response = client.get(f"/proposals/{proposal_id}/application", headers=headers)
        if response.is_success:
            body = response.json()
            if body.get("status") in {"applied", "failed", "rejected", "expired"} or body.get("receipt_id"):
                return body
        time.sleep(0.4)
    raise TimeoutError(proposal_id)


def catalog(client, headers, sku: str) -> dict:
    response = client.get(f"/retail/catalog/{sku}", headers=headers)
    response.raise_for_status()
    return response.json()


def stage(client, session_id, headers, tool, arguments, key) -> httpx.Response:
    return client.post(
        f"/sessions/{session_id}/proposals",
        headers={**headers, "Idempotency-Key": key},
        json={"tool": tool, "arguments": arguments},
    )


def approve(client, proposal, headers) -> dict:
    response = client.post(
        f"/proposals/{proposal['proposal_id']}/approve",
        headers={**headers, "Prefer": "respond-async"},
        json={"digest": proposal["digest"]},
    )
    response.raise_for_status()
    return wait_application(client, proposal["proposal_id"], headers)


def step_price(current: int, target: int) -> int:
    if current == target:
        return current
    limit = max(1, int(current * MAX_PRICE_DELTA_PCT / 100))
    if target < current:
        return max(target, current - limit)
    return min(target, current + limit)


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    shopper = os.environ["CARTREMEDY_SHOPPER_TOKEN"]
    merchant = os.environ["CARTREMEDY_MERCHANT_TOKEN"]
    shop = {"Authorization": f"Bearer {shopper}"}
    merch = {"Authorization": f"Bearer {merchant}"}
    with httpx.Client(base_url=API, timeout=30) as client:
        write_json("ready.json", wait_ready(client))
        shop_session = client.post("/sessions", headers=shop, json={"profile": "full"})
        shop_session.raise_for_status()
        shop_session_id = shop_session.json()["id"]
        merch_session = client.post("/sessions", headers=merch, json={"profile": "full"})
        merch_session.raise_for_status()
        merch_session_id = merch_session.json()["id"]

        before_a = catalog(client, shop, SKU_A)
        before_b = catalog(client, shop, SKU_B)
        append_jsonl("journey.jsonl", {"stage": "catalog_before", "a": before_a, "b": before_b})

        # Keep frozen S4 quantities. Use live SKUs; record mapped prices independently.
        cart = client.get("/retail/cart", headers=shop)
        cart.raise_for_status()
        revision = cart.json().get("revision")
        for sku, qty, key in ((SKU_A, 2, "b1-cart-a"), (SKU_B, 1, "b1-cart-b")):
            updated = client.put(
                f"/retail/cart/{sku}",
                headers={**shop, "Idempotency-Key": key},
                json={"quantity": qty, "expected_revision": revision},
            )
            append_jsonl("journey.jsonl", {"stage": "cart", "sku": sku, "status": updated.status_code, "body": updated.json()})
            updated.raise_for_status()
            revision = updated.json().get("revision")

        live_a = int(round(float(catalog(client, shop, SKU_A)["price"]) * 100))
        live_b = int(round(float(catalog(client, shop, SKU_B)["price"]) * 100))
        subtotal = live_a * 2 + live_b
        shipping = 0 if subtotal > 4900 else 599
        total = subtotal + shipping
        quote = stage(client, shop_session_id, shop, "checkout", {"max_total_cents": total}, "b1-quote-1")
        append_jsonl("journey.jsonl", {"stage": "quote_1", "status": quote.status_code, "body": quote.json(),
                                       "expected_total_cents": total, "subtotal_cents": subtotal, "shipping_cents": shipping})
        quote.raise_for_status()
        quote_body = quote.json()

        # Merchant price change invalidates the old quote.
        new_a = step_price(live_a, max(1, live_a - max(1, int(live_a * 0.05))))
        price_change = stage(
            client, merch_session_id, merch, "manage_pricing",
            {"items": [{"listing_id": SKU_A, "new_price_cents": new_a}]},
            "b1-price-a",
        )
        append_jsonl("journey.jsonl", {"stage": "price_change", "status": price_change.status_code, "body": price_change.json()})
        price_change.raise_for_status()
        price_applied = approve(client, price_change.json(), merch)
        after_price = catalog(client, shop, SKU_A)
        append_jsonl("journey.jsonl", {"stage": "price_applied", "application": price_applied, "catalog": after_price})

        stale = client.post(
            f"/proposals/{quote_body['proposal_id']}/approve",
            headers={**shop, "Prefer": "respond-async"},
            json={"digest": quote_body["digest"]},
        )
        stale_app = None
        if stale.status_code in {200, 202}:
            stale_app = wait_application(client, quote_body["proposal_id"], shop)
        append_jsonl("journey.jsonl", {
            "stage": "stale_quote",
            "status": stale.status_code,
            "body": stale.json() if stale.headers.get("content-type", "").startswith("application/json") else stale.text,
            "application": stale_app,
        })

        live_a2 = int(round(float(catalog(client, shop, SKU_A)["price"]) * 100))
        live_b2 = int(round(float(catalog(client, shop, SKU_B)["price"]) * 100))
        subtotal2 = live_a2 * 2 + live_b2
        shipping2 = 0 if subtotal2 > 4900 else 599
        total2 = subtotal2 + shipping2
        quote2 = stage(client, shop_session_id, shop, "checkout", {"max_total_cents": total2}, "b1-quote-2")
        append_jsonl("journey.jsonl", {"stage": "quote_2", "status": quote2.status_code, "body": quote2.json(),
                                       "expected_total_cents": total2})
        quote2.raise_for_status()
        applied = approve(client, quote2.json(), shop)
        append_jsonl("journey.jsonl", {"stage": "checkout_applied", "application": applied})

        orders = client.get("/retail/orders", headers=shop)
        orders.raise_for_status()
        order_list = orders.json() if isinstance(orders.json(), list) else orders.json().get("orders") or orders.json()
        order_id = None
        if isinstance(order_list, list) and order_list:
            order_id = order_list[0].get("order_id") or order_list[0].get("id")
        elif isinstance(order_list, dict):
            order_id = order_list.get("order_id")
        consumer_order = client.get(f"/retail/orders/{order_id}", headers=shop) if order_id else None
        merchant_order = client.get(f"/merchant/orders/{order_id}", headers=merch) if order_id else None
        other_owner = client.get(f"/retail/orders/{order_id}", headers=merch) if order_id else None
        aftercare = client.get(
            f"/retail/orders/{order_id}/aftercare-options",
            headers=shop, params={"product_id": SKU_A},
        ) if order_id else None
        replay = client.post(
            f"/proposals/{quote2.json()['proposal_id']}/approve",
            headers={**shop, "Prefer": "respond-async"},
            json={"digest": quote2.json()["digest"]},
        )
        orders_after = client.get("/retail/orders", headers=shop)
        cart_after = client.get("/retail/cart", headers=shop)

        # Promotion on the same SKU after the order, then overlap reject.
        promo = stage(
            client, merch_session_id, merch, "manage_promotion",
            {"items": [{
                "name": "B1 sandbox 10pct",
                "listing_ids": [SKU_A],
                "discount_pct": PROMO_DISCOUNT_PCT,
                "starts": PROMO_START,
                "ends": PROMO_END,
            }]},
            "b1-promo",
        )
        promo_applied = approve(client, promo.json(), merch) if promo.is_success else None
        overlap = stage(
            client, merch_session_id, merch, "manage_promotion",
            {"items": [{
                "name": "B1 overlap",
                "listing_ids": [SKU_A],
                "discount_pct": PROMO_DISCOUNT_PCT,
                "starts": PROMO_START,
                "ends": PROMO_END,
            }]},
            "b1-promo-overlap",
        )
        catalog_after_promo = catalog(client, shop, SKU_A)

        receipt_id = (applied or {}).get("receipt_id")
        consumer_body = consumer_order.json() if consumer_order is not None and consumer_order.is_success else None
        merchant_body = merchant_order.json() if merchant_order is not None and merchant_order.is_success else None
        stale_failed = (
            stale.status_code >= 400
            or (stale_app or {}).get("status") in {"failed", "rejected"}
            or (stale_app or {}).get("error")
        )
        same_order = bool(order_id) and consumer_order is not None and consumer_order.is_success and merchant_order is not None and merchant_order.is_success
        oracle = {
            "case_ids": ["S4", "S5", "M4", "M6"],
            "database": os.environ.get("CARTREMEDY_DATABASE_URL", "").rsplit("/", 1)[-1],
            "sku_a": SKU_A,
            "sku_b": SKU_B,
            "mapped_live_prices": True,
            "order_id": order_id,
            "receipt_id": receipt_id,
            "stale_quote_blocked": bool(stale_failed),
            "same_order_across_roles": same_order,
            "other_owner_status": None if other_owner is None else other_owner.status_code,
            "replay_status": replay.status_code,
            "orders_after_replay": orders_after.json(),
            "cart_after": cart_after.json(),
            "promotion_applied": promo_applied,
            "overlap_status": overlap.status_code,
            "catalog_after_promo": catalog_after_promo,
            "consumer_order": consumer_body,
            "merchant_order": merchant_body,
            "aftercare": None if aftercare is None else {"status": aftercare.status_code, "body": aftercare.json() if aftercare.headers.get("content-type", "").startswith("application/json") else aftercare.text},
            "external_fulfillment": "unsupported",
            "natural_language": "not_run",
            "host_pass": bool(
                same_order
                and receipt_id
                and stale_failed
                and other_owner is not None
                and other_owner.status_code in {403, 404}
                and cart_after.json().get("items") == []
            ),
        }
        write_json("oracle.json", oracle)
        print(json.dumps({"order_id": order_id, "host_pass": oracle["host_pass"], "receipt_id": receipt_id}, ensure_ascii=False))
        return 0 if oracle["host_pass"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
