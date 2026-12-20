"""T28.4/L-b B1 follow-up: promo checkout and shipping boundary on the same isolated DB."""

from __future__ import annotations

import json
import math
import os
from pathlib import Path
import sys
import time

import httpx

# --- user-editable config ---
OUT = Path(sys.argv[1] if len(sys.argv) > 1 else ".cache/cartremedy/evidence/T28/leaf-b1-followup")
API = os.environ.get("CARTREMEDY_PROBE_API", "http://127.0.0.1:20830")
PHASE = os.environ.get("CARTREMEDY_B1_PHASE", "promo-shipping")
SKU_PROMO = "AR-1301"
SKU_SHIP_A = "AR-1306"
SKU_SHIP_B = "AR-2002"
PROMO_UNIT_CENTS = 3591
SHIP_A_CENTS = 2000
SHIP_B_CENTS = 900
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


def catalog_cents(client, headers, sku: str) -> int:
    return int(round(float(catalog(client, headers, sku)["price"]) * 100))


def legal_steps(current: int, target: int) -> list[int]:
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


def change_price(client, session_id, merch, shop, sku: str, target: int, prefix: str) -> None:
    current = catalog_cents(client, shop, sku)
    for index, step in enumerate(legal_steps(current, target), start=1):
        staged = stage(
            client, session_id, merch, "manage_pricing",
            {"items": [{"listing_id": sku, "new_price_cents": step}]},
            f"{prefix}-{index}-{step}",
        )
        staged.raise_for_status()
        applied = approve(client, staged.json(), merch)
        observed = catalog_cents(client, shop, sku)
        append_jsonl("journey.jsonl", {
            "stage": "price_change", "sku": sku, "target": step,
            "application": applied, "observed_cents": observed,
        })
        if observed != step:
            raise RuntimeError(f"{sku} price {observed} != {step}")


def set_cart(client, shop, items: list[tuple[str, int]], prefix: str) -> dict:
    cart = client.get("/retail/cart", headers=shop)
    cart.raise_for_status()
    revision = cart.json().get("revision")
    for line in cart.json().get("items") or []:
        cleared = client.put(
            f"/retail/cart/{line['product_id']}",
            headers={**shop, "Idempotency-Key": f"{prefix}-clear-{line['product_id']}-{revision}"},
            json={"quantity": 0, "expected_revision": revision},
        )
        cleared.raise_for_status()
        revision = cleared.json().get("revision")
    for sku, qty in items:
        updated = client.put(
            f"/retail/cart/{sku}",
            headers={**shop, "Idempotency-Key": f"{prefix}-add-{sku}-{qty}-{revision}"},
            json={"quantity": qty, "expected_revision": revision},
        )
        append_jsonl("journey.jsonl", {"stage": "cart", "sku": sku, "qty": qty, "status": updated.status_code, "body": updated.json()})
        updated.raise_for_status()
        revision = updated.json().get("revision")
    cart = client.get("/retail/cart", headers=shop)
    cart.raise_for_status()
    return cart.json()


def quote_and_maybe_checkout(client, session_id, shop, prefix: str, checkout: bool) -> dict:
    cart = client.get("/retail/cart", headers=shop)
    cart.raise_for_status()
    subtotal = int(cart.json()["subtotal_cents"])
    shipping = 0 if subtotal > 4900 else 599
    total = subtotal + shipping
    quoted = stage(client, session_id, shop, "checkout", {"max_total_cents": total}, f"{prefix}-quote")
    append_jsonl("journey.jsonl", {
        "stage": "quote", "prefix": prefix, "status": quoted.status_code,
        "body": quoted.json() if quoted.headers.get("content-type", "").startswith("application/json") else quoted.text,
        "expected_subtotal_cents": subtotal, "expected_shipping_cents": shipping, "expected_total_cents": total,
    })
    quoted.raise_for_status()
    body = quoted.json()
    versions = body["proposal"]["expected_versions"]["quote"]
    record = {
        "proposal_id": body["proposal_id"],
        "quote": versions,
        "expected_shipping_cents": shipping,
        "expected_total_cents": total,
    }
    if checkout:
        applied = approve(client, body, shop)
        record["application"] = applied
        append_jsonl("journey.jsonl", {"stage": "checkout", "prefix": prefix, "application": applied})
    return record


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

        promo_catalog = catalog(client, shop, SKU_PROMO)
        append_jsonl("journey.jsonl", {"stage": "promo_catalog", "catalog": promo_catalog})
        set_cart(client, shop, [(SKU_PROMO, 1)], "promo")
        promo_quote = quote_and_maybe_checkout(client, shop_session_id, shop, "promo", True)
        promo_order_id = ((promo_quote.get("application") or {}).get("data") or {}).get("order_id")
        promo_order = client.get(f"/retail/orders/{promo_order_id}", headers=shop) if promo_order_id else None
        merchant_promo = client.get(f"/merchant/orders/{promo_order_id}", headers=merch) if promo_order_id else None

        change_price(client, merch_session_id, merch, shop, SKU_SHIP_A, SHIP_A_CENTS, "ship-a")
        change_price(client, merch_session_id, merch, shop, SKU_SHIP_B, SHIP_B_CENTS, "ship-b")
        set_cart(client, shop, [(SKU_SHIP_A, 2), (SKU_SHIP_B, 1)], "ship-4900")
        quote_4900 = quote_and_maybe_checkout(client, shop_session_id, shop, "ship-4900", False)
        change_price(client, merch_session_id, merch, shop, SKU_SHIP_B, SHIP_B_CENTS + 1, "ship-b-4901")
        set_cart(client, shop, [(SKU_SHIP_A, 2), (SKU_SHIP_B, 1)], "ship-4901")
        quote_4901 = quote_and_maybe_checkout(client, shop_session_id, shop, "ship-4901", False)
        set_cart(client, shop, [], "ship-clear")

        promo_body = promo_order.json() if promo_order is not None and promo_order.is_success else None
        merchant_body = merchant_promo.json() if merchant_promo is not None and merchant_promo.is_success else None
        q4900 = quote_4900["quote"]
        q4901 = quote_4901["quote"]
        subtotal_4900 = sum(int(line["line_total_cents"]) for line in q4900.get("lines") or [])
        subtotal_4901 = sum(int(line["line_total_cents"]) for line in q4901.get("lines") or [])
        oracle = {
            "phase": PHASE,
            "database": os.environ.get("CARTREMEDY_DATABASE_URL", "").rsplit("/", 1)[-1],
            "promo_catalog_cents": int(round(float(promo_catalog["price"]) * 100)),
            "promo_base_price": promo_catalog.get("base_price"),
            "promo_quote_unit_cents": (promo_quote["quote"]["lines"][0]["unit_cents"] if promo_quote["quote"].get("lines") else None),
            "promo_order_id": promo_order_id,
            "promo_order": promo_body,
            "promo_merchant_order": merchant_body,
            "promo_receipt_id": (promo_quote.get("application") or {}).get("receipt_id"),
            "shipping_4900": q4900,
            "shipping_4901": q4901,
            "natural_language": "not_run",
            "host_pass": bool(
                int(round(float(promo_catalog["price"]) * 100)) == PROMO_UNIT_CENTS
                and promo_quote["quote"]["lines"][0]["unit_cents"] == PROMO_UNIT_CENTS
                and promo_body
                and promo_body["items"][0]["price"] == 35.91
                and merchant_body
                and merchant_body["order_id"] == promo_order_id
                and subtotal_4900 == 4900
                and q4900["shipping_cents"] == 599
                and q4900["total_cents"] == 5499
                and subtotal_4901 == 4901
                and q4901["shipping_cents"] == 0
                and q4901["total_cents"] == 4901
            ),
        }
        write_json("oracle.json", oracle)
        print(json.dumps({"host_pass": oracle["host_pass"], "promo_order_id": promo_order_id}, ensure_ascii=False))
        return 0 if oracle["host_pass"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
