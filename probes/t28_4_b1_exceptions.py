"""T28.4/L-b B1 remaining same-DB host exceptions: M3/M7/M8/S6/last-unit."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import time

import httpx

# --- user-editable config ---
OUT = Path(sys.argv[1] if len(sys.argv) > 1 else ".cache/cartremedy/evidence/T28/leaf-b1-exceptions")
API = os.environ.get("CARTREMEDY_PROBE_API", "http://127.0.0.1:20830")
M3_A = "AR-2102"
M3_B = "AR-1304"
M7_SKU = "AR-1501"
LAST_SKU = "AR-1305"
S6_BUY = "AR-1606-STANDARD-IVORY"
S6_EXCHANGE = "AR-1606-STANDARD-SLATE"
S6_OOS_BUY = "AR-1606-KING-IVORY"
S6_OOS = "AR-1606-KING-BLUSH"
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


def listing_stock(client, headers, sku: str) -> int:
    response = client.get("/merchant/listings", headers=headers, params={"sku": sku})
    response.raise_for_status()
    body = response.json()
    if isinstance(body, dict) and isinstance(body.get("listing"), dict):
        rows = [body["listing"]]
    else:
        rows = body if isinstance(body, list) else body.get("listings") or body.get("items") or [body]
    for row in rows:
        if row.get("listing_id") == sku or row.get("product_id") == sku or row.get("sku") == sku:
            return int(row["stock"])
    raise RuntimeError(f"listing {sku} missing: {body}")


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
    if response.status_code >= 400:
        return {"http_status": response.status_code, "body": response.json() if response.headers.get("content-type", "").startswith("application/json") else response.text}
    return wait_application(client, proposal["proposal_id"], headers)


def fixture_headers(merchant: str, operator: str) -> dict:
    return {"Authorization": f"Bearer {merchant}", "X-Operator-Token": operator}


def set_remaining(client, merch, operator, sku: str, remaining: int) -> dict:
    current = listing_stock(client, {"Authorization": f"Bearer {merch}"}, sku)
    if current == remaining:
        record = {"id": None, "product_id": sku, "stock": current, "skipped": "already_at_remaining"}
        append_jsonl("journey.jsonl", {"stage": "shortage", "sku": sku, "remaining": remaining, "status": 200, "body": record})
        return record
    response = client.post(
        "/merchant/incidents",
        headers=fixture_headers(merch, operator),
        json={"product_id": sku, "remaining": remaining},
    )
    append_jsonl("journey.jsonl", {"stage": "shortage", "sku": sku, "remaining": remaining, "status": response.status_code, "body": response.json() if response.headers.get("content-type", "").startswith("application/json") else response.text})
    response.raise_for_status()
    return response.json()


def clear_and_add(client, headers, sku: str, qty: int, prefix: str) -> dict:
    cart = client.get("/retail/cart", headers=headers)
    cart.raise_for_status()
    revision = cart.json().get("revision")
    for line in cart.json().get("items") or []:
        cleared = client.put(
            f"/retail/cart/{line['product_id']}",
            headers={**headers, "Idempotency-Key": f"{prefix}-clear-{line['product_id']}-{revision}"},
            json={"quantity": 0, "expected_revision": revision},
        )
        cleared.raise_for_status()
        revision = cleared.json().get("revision")
    updated = client.put(
        f"/retail/cart/{sku}",
        headers={**headers, "Idempotency-Key": f"{prefix}-add-{sku}-{revision}"},
        json={"quantity": qty, "expected_revision": revision},
    )
    append_jsonl("journey.jsonl", {"stage": "cart", "sku": sku, "qty": qty, "status": updated.status_code, "body": updated.json() if updated.headers.get("content-type", "").startswith("application/json") else updated.text})
    updated.raise_for_status()
    return updated.json()


def checkout(client, session_id, headers, prefix: str) -> dict:
    cart = client.get("/retail/cart", headers=headers)
    cart.raise_for_status()
    subtotal = int(cart.json()["subtotal_cents"])
    total = subtotal + (0 if subtotal > 4900 else 599)
    quoted = stage(client, session_id, headers, "checkout", {"max_total_cents": total}, f"{prefix}-quote")
    quoted.raise_for_status()
    applied = approve(client, quoted.json(), headers)
    append_jsonl("journey.jsonl", {"stage": "checkout", "prefix": prefix, "quote": quoted.json(), "application": applied})
    return applied


def deliver(client, merchant, operator, order_id: str) -> dict:
    response = client.post(
        f"/merchant/fixtures/orders/{order_id}/delivery",
        headers=fixture_headers(merchant, operator),
    )
    append_jsonl("journey.jsonl", {"stage": "deliver", "order_id": order_id, "status": response.status_code, "body": response.json() if response.headers.get("content-type", "").startswith("application/json") else response.text})
    response.raise_for_status()
    return response.json()


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    shopper = os.environ["CARTREMEDY_SHOPPER_TOKEN"]
    shopper2 = os.environ["CARTREMEDY_SECOND_SHOPPER_TOKEN"]
    merchant = os.environ["CARTREMEDY_MERCHANT_TOKEN"]
    operator = os.environ["CARTREMEDY_OPERATOR_TOKEN"]
    shop = {"Authorization": f"Bearer {shopper}"}
    shop_b = {"Authorization": f"Bearer {shopper2}"}
    merch = {"Authorization": f"Bearer {merchant}"}
    with httpx.Client(base_url=API, timeout=30) as client:
        write_json("ready.json", wait_ready(client))
        shop_session = client.post("/sessions", headers=shop, json={"profile": "full"}).json()["id"]
        shop_b_session = client.post("/sessions", headers=shop_b, json={"profile": "full"}).json()["id"]
        merch_session = client.post("/sessions", headers=merch, json={"profile": "full"}).json()["id"]

        shopper_fixture = client.post("/merchant/incidents", headers=shop, json={"product_id": M7_SKU, "remaining": 0})
        merchant_no_operator = client.post("/merchant/incidents", headers=merch, json={"product_id": M7_SKU, "remaining": 0})
        append_jsonl("journey.jsonl", {
            "stage": "fixture_denied",
            "shopper": shopper_fixture.status_code,
            "merchant_without_operator": merchant_no_operator.status_code,
        })

        set_remaining(client, merchant, operator, M3_A, 3)
        set_remaining(client, merchant, operator, M3_B, 7)
        before_a = listing_stock(client, merch, M3_A)
        before_b = listing_stock(client, merch, M3_B)
        mixed = stage(client, merch_session, merch, "manage_inventory", {"items": [
            {"listing_id": M3_A, "action": "restock", "quantity": 2},
            {"listing_id": "AR-9999", "action": "restock", "quantity": 1},
        ]}, "m3-mixed")
        append_jsonl("journey.jsonl", {"stage": "m3_mixed", "status": mixed.status_code, "body": mixed.json() if mixed.headers.get("content-type", "").startswith("application/json") else mixed.text})
        restock = stage(client, merch_session, merch, "manage_inventory", {"items": [
            {"listing_id": M3_A, "action": "restock", "quantity": 2},
            {"listing_id": M3_B, "action": "restock", "quantity": 4},
        ]}, "m3-restock")
        restock.raise_for_status()
        restock_applied = approve(client, restock.json(), merch)
        after_a = listing_stock(client, merch, M3_A)
        after_b = listing_stock(client, merch, M3_B)
        consumer_a = catalog(client, shop, M3_A)
        consumer_b = catalog(client, shop, M3_B)
        stale = stage(client, merch_session, merch, "manage_inventory", {"items": [
            {"listing_id": M3_A, "action": "restock", "quantity": 1},
            {"listing_id": M3_B, "action": "restock", "quantity": 1},
        ]}, "m3-stale")
        stale.raise_for_status()
        bump = stage(client, merch_session, merch, "manage_inventory", {"items": [
            {"listing_id": M3_A, "action": "restock", "quantity": 1},
        ]}, "m3-bump")
        bump.raise_for_status()
        bump_applied = approve(client, bump.json(), merch)
        stale_applied = approve(client, stale.json(), merch)
        stale_a = listing_stock(client, merch, M3_A)
        stale_b = listing_stock(client, merch, M3_B)
        append_jsonl("journey.jsonl", {
            "stage": "m3_result",
            "before": [before_a, before_b],
            "after": [after_a, after_b],
            "restock": restock_applied,
            "stale": stale_applied,
            "after_stale": [stale_a, stale_b],
            "bump": bump_applied,
        })

        incident = set_remaining(client, merchant, operator, M7_SKU, 0)
        investigated = client.get(f"/merchant/incidents/{incident['id']}", headers=merch)
        investigated.raise_for_status()
        view = investigated.json()
        qty = int(view.get("recommended_restock") or 0)
        m7_applied = None
        if qty > 0:
            staged = stage(client, merch_session, merch, "manage_inventory", {"items": [
                {"listing_id": M7_SKU, "action": "restock", "quantity": qty},
            ]}, "m7-restock")
            staged.raise_for_status()
            m7_applied = approve(client, staged.json(), merch)
        recheck = client.get(f"/merchant/incidents/{incident['id']}", headers=merch)
        recheck.raise_for_status()
        replay = client.get(f"/merchant/incidents/{incident['id']}", headers=merch)
        replay.raise_for_status()
        append_jsonl("journey.jsonl", {
            "stage": "m7_result",
            "incident": incident,
            "investigated": view,
            "restock": m7_applied,
            "recheck": recheck.json(),
            "replay": replay.json(),
        })

        pending_a = stage(client, merch_session, merch, "manage_pricing", {"items": [
            {"listing_id": "AR-1306", "new_price_cents": 1600},
        ]}, "m8-pending-a")
        pending_b = stage(client, merch_session, merch, "manage_pricing", {"items": [
            {"listing_id": "AR-2002", "new_price_cents": 910},
        ]}, "m8-pending-b")
        pending_a.raise_for_status()
        pending_b.raise_for_status()
        pending = client.get("/proposals/pending", headers=merch)
        pending.raise_for_status()
        rejected = client.post(
            f"/proposals/{pending_a.json()['proposal_id']}/reject",
            headers=merch,
            json={"digest": pending_a.json()["digest"]},
        )
        approved_b = approve(client, pending_b.json(), merch)
        stale_digest = client.post(
            f"/proposals/{pending_b.json()['proposal_id']}/approve",
            headers={**merch, "Prefer": "respond-async"},
            json={"digest": "0" * 64},
        )
        history = client.get("/proposals/pending", headers=merch)
        append_jsonl("journey.jsonl", {
            "stage": "m8_result",
            "pending_count": len(pending.json() if isinstance(pending.json(), list) else pending.json().get("proposals") or []),
            "reject_status": rejected.status_code,
            "approved_b": approved_b,
            "stale_digest_status": stale_digest.status_code,
            "pending_after": history.json() if history.is_success else history.text,
        })

        clear_and_add(client, shop, S6_BUY, 1, "s6-buy")
        s6_checkout = checkout(client, shop_session, shop, "s6-buy")
        s6_order = (s6_checkout.get("data") or {}).get("order_id")
        deliver(client, merchant, operator, s6_order)
        options = client.get(f"/retail/orders/{s6_order}/aftercare-options", headers=shop, params={"product_id": S6_BUY})
        options.raise_for_status()
        exchange = stage(client, shop_session, shop, "aftercare", {
            "order_id": s6_order, "product_id": S6_BUY, "action": "exchange",
            "replacement_id": S6_EXCHANGE, "original_condition": True,
        }, "s6-exchange")
        exchange_applied = approve(client, exchange.json(), shop) if exchange.is_success else {"http_status": exchange.status_code, "body": exchange.json() if exchange.headers.get("content-type", "").startswith("application/json") else exchange.text}
        s6_after = client.get(f"/retail/orders/{s6_order}", headers=shop)
        stock_exchange = catalog(client, shop, S6_EXCHANGE)
        append_jsonl("journey.jsonl", {
            "stage": "s6_exchange",
            "order_id": s6_order,
            "options": options.json(),
            "stage_status": exchange.status_code,
            "application": exchange_applied,
            "order": s6_after.json() if s6_after.is_success else s6_after.text,
            "replacement_in_stock": stock_exchange.get("in_stock"),
        })

        clear_and_add(client, shop, S6_OOS_BUY, 1, "s6-oos-buy")
        oos_checkout = checkout(client, shop_session, shop, "s6-oos-buy")
        oos_order = (oos_checkout.get("data") or {}).get("order_id")
        deliver(client, merchant, operator, oos_order)
        no_fallback = stage(client, shop_session, shop, "aftercare", {
            "order_id": oos_order, "product_id": S6_OOS_BUY, "action": "exchange",
            "replacement_id": S6_OOS, "original_condition": True, "refund_if_unavailable": False,
        }, "s6-oos-nofallback")
        fallback = stage(client, shop_session, shop, "aftercare", {
            "order_id": oos_order, "product_id": S6_OOS_BUY, "action": "exchange",
            "replacement_id": S6_OOS, "original_condition": True, "refund_if_unavailable": True,
        }, "s6-oos-fallback")
        fallback_applied = approve(client, fallback.json(), shop) if fallback.is_success else None
        oos_after = client.get(f"/retail/orders/{oos_order}", headers=shop)
        append_jsonl("journey.jsonl", {
            "stage": "s6_oos",
            "order_id": oos_order,
            "no_fallback_status": no_fallback.status_code,
            "no_fallback_body": no_fallback.json() if no_fallback.headers.get("content-type", "").startswith("application/json") else no_fallback.text,
            "fallback_status": fallback.status_code,
            "fallback_application": fallback_applied,
            "order": oos_after.json() if oos_after.is_success else oos_after.text,
        })

        set_remaining(client, merchant, operator, LAST_SKU, 1)
        clear_and_add(client, shop, LAST_SKU, 1, "last-a")
        clear_and_add(client, shop_b, LAST_SKU, 1, "last-b")
        quote_a = stage(client, shop_session, shop, "checkout", {"max_total_cents": 2999}, "last-a-quote")
        quote_b = stage(client, shop_b_session, shop_b, "checkout", {"max_total_cents": 2999}, "last-b-quote")
        applied_a = approve(client, quote_a.json(), shop) if quote_a.is_success else {"http_status": quote_a.status_code}
        applied_b = approve(client, quote_b.json(), shop_b) if quote_b.is_success else {"http_status": quote_b.status_code}
        last_stock = listing_stock(client, merch, LAST_SKU)
        append_jsonl("journey.jsonl", {
            "stage": "last_unit",
            "quote_a": quote_a.status_code,
            "quote_b": quote_b.status_code,
            "applied_a": applied_a,
            "applied_b": applied_b,
            "stock": last_stock,
        })

        m3_pass = (
            before_a == 3 and before_b == 7
            and mixed.status_code in {404, 409, 422}
            and after_a == 5 and after_b == 11
            and restock_applied.get("status") == "applied"
            and consumer_a.get("in_stock") is True and consumer_b.get("in_stock") is True
            and (stale_applied.get("status") in {"failed", "rejected"} or stale_applied.get("http_status", 0) >= 400)
            and stale_a == 6 and stale_b == 11
        )
        m7_pass = (
            view.get("id") == incident.get("id")
            and view.get("stock") == 0
            and qty == int(view.get("recommended_restock") or 0)
            and (m7_applied or {}).get("status") == "applied"
            and recheck.json().get("recommended_restock") == 0
            and replay.json().get("stock") == recheck.json().get("stock")
            and shopper_fixture.status_code in {401, 403}
            and merchant_no_operator.status_code in {401, 403}
        )
        m8_pass = (
            rejected.status_code in {200, 202}
            and approved_b.get("status") == "applied"
            and stale_digest.status_code >= 400
        )
        s6_pass = (
            exchange.is_success
            and (exchange_applied or {}).get("status") == "applied"
            and no_fallback.status_code >= 400
            and fallback.is_success
            and (fallback_applied or {}).get("status") == "applied"
        )
        winners = [item for item in (applied_a, applied_b) if item.get("status") == "applied"]
        losers = [item for item in (applied_a, applied_b) if item.get("status") in {"failed", "rejected"} or item.get("http_status", 0) >= 400]
        last_pass = last_stock == 0 and len(winners) == 1 and len(losers) == 1
        oracle = {
            "database": os.environ.get("CARTREMEDY_DATABASE_URL", "").rsplit("/", 1)[-1],
            "m3": {"before": [before_a, before_b], "after": [after_a, after_b], "after_stale": [stale_a, stale_b], "mixed_status": mixed.status_code, "pass": m3_pass},
            "m7": {"incident_id": incident.get("id"), "investigated": view, "recheck": recheck.json(), "pass": m7_pass},
            "m8": {"reject_status": rejected.status_code, "approved_b": approved_b, "stale_digest_status": stale_digest.status_code, "pass": m8_pass},
            "s6": {"exchange_order": s6_order, "oos_order": oos_order, "exchange": exchange_applied, "fallback": fallback_applied, "no_fallback_status": no_fallback.status_code, "pass": s6_pass},
            "last_unit": {"applied_a": applied_a, "applied_b": applied_b, "stock": last_stock, "pass": last_pass},
            "natural_language": "not_run",
            "host_pass": bool(m3_pass and m7_pass and m8_pass and s6_pass and last_pass),
        }
        write_json("oracle.json", oracle)
        print(json.dumps({k: oracle[k]["pass"] if isinstance(oracle[k], dict) and "pass" in oracle[k] else oracle[k] for k in ("m3", "m7", "m8", "s6", "last_unit", "host_pass")}, ensure_ascii=False))
        return 0 if oracle["host_pass"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
