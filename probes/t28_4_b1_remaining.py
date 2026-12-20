"""T28.4/L-b B1 remaining same-DB host gaps: S5/S6/M4/M8."""

from __future__ import annotations

from datetime import date, timedelta
import json
import os
from pathlib import Path
import sys
import time
from uuid import uuid4

import httpx

# --- user-editable config ---
OUT = Path(sys.argv[1] if len(sys.argv) > 1 else ".cache/cartremedy/evidence/T28/leaf-b1-remaining")
API = os.environ.get("CARTREMEDY_PROBE_API", "http://127.0.0.1:20830")
DB_URL = os.environ.get("CARTREMEDY_DATABASE_URL", "")
S4_ORDER = "CR-8CF771845A5A"
S6_PROCESSED_ORDER = "CR-017995AD0D74"
S6_PROCESSED_SKU = "AR-1606-STANDARD-IVORY"
LINE_A = "AR-1304"
LINE_B = "AR-2002"
EXPIRED_SKU = "AR-1606-KING-IVORY"
PROMO_SKU = "AR-2002"
HISTORY_SEED = 60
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
        return {
            "http_status": response.status_code,
            "body": response.json() if response.headers.get("content-type", "").startswith("application/json") else response.text,
        }
    return wait_application(client, proposal["proposal_id"], headers)


def fixture_headers(merchant: str, operator: str) -> dict:
    return {"Authorization": f"Bearer {merchant}", "X-Operator-Token": operator}


def catalog(client, headers, sku: str) -> dict:
    response = client.get(f"/retail/catalog/{sku}", headers=headers)
    response.raise_for_status()
    return response.json()


def clear_and_add(client, headers, items: list[tuple[str, int]], prefix: str) -> dict:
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
    for sku, qty in items:
        updated = client.put(
            f"/retail/cart/{sku}",
            headers={**headers, "Idempotency-Key": f"{prefix}-add-{sku}-{qty}-{revision}"},
            json={"quantity": qty, "expected_revision": revision},
        )
        append_jsonl("journey.jsonl", {
            "stage": "cart", "sku": sku, "qty": qty, "status": updated.status_code,
            "body": updated.json() if updated.headers.get("content-type", "").startswith("application/json") else updated.text,
        })
        updated.raise_for_status()
        revision = updated.json().get("revision")
    cart = client.get("/retail/cart", headers=headers)
    cart.raise_for_status()
    return cart.json()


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
    append_jsonl("journey.jsonl", {
        "stage": "deliver", "order_id": order_id, "status": response.status_code,
        "body": response.json() if response.headers.get("content-type", "").startswith("application/json") else response.text,
    })
    response.raise_for_status()
    return response.json()


def isolated_storage():
    from cartremedy.storage.postgres import PostgresStorage

    storage = PostgresStorage(DB_URL)
    with storage.connection() as conn:
        name = conn.execute("SELECT current_database() AS name").fetchone()["name"]
    if not str(name).startswith("cartremedy_t284_b1_"):
        raise RuntimeError(f"refusing fixture mutation on {name}")
    return storage


def backdate_delivery(order_id: str, days: int) -> str:
    storage = isolated_storage()
    delivered_at = (date.today() - timedelta(days=days)).isoformat()
    with storage.connection(write=True) as conn:
        changed = conn.execute(
            "UPDATE retail_state SET body=? WHERE kind='fulfillment' AND id=?",
            (json.dumps({"delivered_at": delivered_at}), order_id),
        )
        if changed.rowcount != 1:
            raise RuntimeError(f"fulfillment row missing for {order_id}")
    return delivered_at


def delete_fulfillment(order_id: str) -> None:
    storage = isolated_storage()
    with storage.connection(write=True) as conn:
        changed = conn.execute(
            "DELETE FROM retail_state WHERE kind='fulfillment' AND id=?",
            (order_id,),
        )
        if changed.rowcount != 1:
            raise RuntimeError(f"fulfillment row missing for {order_id}")


def hide_policy_source(order_id: str, sku: str) -> str:
    storage = isolated_storage()
    key = f"{order_id}:{sku}"
    fake = "0" * 64
    with storage.connection(write=True) as conn:
        row = conn.execute(
            "SELECT body FROM retail_state WHERE kind='aftercare' AND id=?",
            (key,),
        ).fetchone()
        if row is None:
            raise RuntimeError(f"aftercare row missing for {key}")
        body = json.loads(row["body"])
        body["policy_version"] = fake
        conn.execute(
            "UPDATE retail_state SET body=? WHERE kind='aftercare' AND id=?",
            (json.dumps(body), key),
        )
    return fake


def seed_m8(merchant_token_unused: str) -> dict:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))
    from test_t23_6_projections_safety_sse import _seed_proposal
    from cartremedy.runtime.state import Principal

    storage = isolated_storage()
    actor = Principal(actor_id="demo-operator", tenant_id="acme-retail", role="merchant")
    session = storage.create_session(actor, "full")
    cases = {
        "expired": _seed_proposal(storage, session.id, actor, mode="expired")["proposal_id"],
        "unknown": _seed_proposal(storage, session.id, actor, mode="unknown_approved")["proposal_id"],
        "partial": _seed_proposal(storage, session.id, actor, mode="partial")["proposal_id"],
        "history": [
            _seed_proposal(storage, session.id, actor, mode="rejected", idx=idx)["proposal_id"]
            for idx in range(HISTORY_SEED)
        ],
    }
    return {"session_id": session.id, **cases}


def collect_history(client, headers) -> list[dict]:
    rows = []
    cursor = None
    pages = []
    while True:
        params = {"status": "history", "limit": 30}
        if cursor:
            params["cursor"] = cursor
        response = client.get("/proposals/pending", headers=headers, params=params)
        response.raise_for_status()
        body = response.json()
        page = body.get("proposals") or []
        pages.append(len(page))
        rows.extend(page)
        cursor = body.get("next_cursor")
        if not cursor:
            break
    return rows, pages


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
        merch_session = client.post("/sessions", headers=merch, json={"profile": "full"}).json()["id"]

        other_owner = client.get(f"/retail/orders/{S4_ORDER}", headers=shop_b)
        s4_order = client.get(f"/retail/orders/{S4_ORDER}", headers=shop)
        s4_options = client.get(
            f"/retail/orders/{S4_ORDER}/aftercare-options",
            headers=shop, params={"product_id": "AR-1301"},
        )
        append_jsonl("journey.jsonl", {
            "stage": "s5_s4_order",
            "other_owner": other_owner.status_code,
            "order": s4_order.json() if s4_order.is_success else s4_order.text,
            "options": s4_options.json() if s4_options.is_success else s4_options.text,
        })

        processed = client.get(
            f"/retail/orders/{S6_PROCESSED_ORDER}/aftercare-options",
            headers=shop, params={"product_id": S6_PROCESSED_SKU},
        )
        processed.raise_for_status()
        processed_body = processed.json()
        restage = stage(client, shop_session, shop, "aftercare", {
            "order_id": S6_PROCESSED_ORDER, "product_id": S6_PROCESSED_SKU,
            "action": "refund", "original_condition": True,
        }, "s6-already-processed")
        append_jsonl("journey.jsonl", {
            "stage": "s6_already_processed",
            "options": processed_body,
            "restage_status": restage.status_code,
            "restage_body": restage.json() if restage.headers.get("content-type", "").startswith("application/json") else restage.text,
        })

        clear_and_add(client, shop, [(LINE_A, 1), (LINE_B, 1)], "s6-multiline")
        multi_checkout = checkout(client, shop_session, shop, "s6-multiline")
        multi_order = (multi_checkout.get("data") or {}).get("order_id")
        deliver(client, merchant, operator, multi_order)
        before_a = catalog(client, shop, LINE_A)
        refund_a = stage(client, shop_session, shop, "aftercare", {
            "order_id": multi_order, "product_id": LINE_A, "action": "refund", "original_condition": True,
        }, "s6-line-a-refund")
        refund_a_applied = approve(client, refund_a.json(), shop) if refund_a.is_success else {
            "http_status": refund_a.status_code,
            "body": refund_a.json() if refund_a.headers.get("content-type", "").startswith("application/json") else refund_a.text,
        }
        options_a = client.get(
            f"/retail/orders/{multi_order}/aftercare-options",
            headers=shop, params={"product_id": LINE_A},
        ).json()
        options_b = client.get(
            f"/retail/orders/{multi_order}/aftercare-options",
            headers=shop, params={"product_id": LINE_B},
        ).json()
        after_order = client.get(f"/retail/orders/{multi_order}", headers=shop).json()
        append_jsonl("journey.jsonl", {
            "stage": "s6_other_line",
            "order_id": multi_order,
            "refund": refund_a_applied,
            "options_a": options_a,
            "options_b": options_b,
            "order": after_order,
            "line_a_stock_before": before_a.get("in_stock"),
        })

        clear_and_add(client, shop, [(EXPIRED_SKU, 1)], "s6-expired")
        expired_checkout = checkout(client, shop_session, shop, "s6-expired")
        expired_order = (expired_checkout.get("data") or {}).get("order_id")
        deliver(client, merchant, operator, expired_order)
        delivered_at = backdate_delivery(expired_order, 31)
        expired_options = client.get(
            f"/retail/orders/{expired_order}/aftercare-options",
            headers=shop, params={"product_id": EXPIRED_SKU},
        ).json()
        expired_stage = stage(client, shop_session, shop, "aftercare", {
            "order_id": expired_order, "product_id": EXPIRED_SKU, "action": "refund", "original_condition": True,
        }, "s6-expired-refund")
        expired_after = client.get(f"/retail/orders/{expired_order}", headers=shop).json()
        append_jsonl("journey.jsonl", {
            "stage": "s6_expired",
            "order_id": expired_order,
            "delivered_at": delivered_at,
            "options": expired_options,
            "stage_status": expired_stage.status_code,
            "stage_body": expired_stage.json() if expired_stage.headers.get("content-type", "").startswith("application/json") else expired_stage.text,
            "order": expired_after,
        })

        delete_fulfillment(expired_order)
        unverified = client.get(
            f"/retail/orders/{expired_order}/aftercare-options",
            headers=shop, params={"product_id": EXPIRED_SKU},
        ).json()
        fake_version = hide_policy_source(S6_PROCESSED_ORDER, S6_PROCESSED_SKU)
        missing_policy = client.get(
            f"/retail/orders/{S6_PROCESSED_ORDER}/aftercare-options",
            headers=shop, params={"product_id": S6_PROCESSED_SKU},
        ).json()
        append_jsonl("journey.jsonl", {
            "stage": "s5_unknown",
            "unverified_delivery": unverified,
            "missing_policy": missing_policy,
            "fake_version": fake_version,
        })

        promo_before = catalog(client, shop, PROMO_SKU)
        past_start = (date.today() - timedelta(days=3)).isoformat()
        past_end = (date.today() - timedelta(days=1)).isoformat()
        promo = stage(client, merch_session, merch, "manage_promotion", {"items": [{
            "name": "Expired window offer",
            "listing_ids": [PROMO_SKU],
            "discount_pct": 10,
            "starts": past_start,
            "ends": past_end,
        }]}, "m4-expired-window")
        promo_applied = None
        if promo.is_success:
            promo_applied = approve(client, promo.json(), merch)
        promo_after = catalog(client, shop, PROMO_SKU)
        reverse = stage(client, merch_session, merch, "manage_promotion", {"items": [{
            "name": "Reverse dates",
            "listing_ids": [PROMO_SKU],
            "discount_pct": 10,
            "starts": date.today().isoformat(),
            "ends": (date.today() - timedelta(days=1)).isoformat(),
        }]}, "m4-reverse-dates")
        append_jsonl("journey.jsonl", {
            "stage": "m4_expiry",
            "before": promo_before,
            "stage_status": promo.status_code,
            "stage_body": promo.json() if promo.headers.get("content-type", "").startswith("application/json") else promo.text,
            "applied": promo_applied,
            "after": promo_after,
            "reverse_status": reverse.status_code,
            "reverse_body": reverse.json() if reverse.headers.get("content-type", "").startswith("application/json") else reverse.text,
        })

        seeded = seed_m8(merchant)
        history_rows, history_pages = collect_history(client, merch)
        history_ids = [row["proposal_id"] for row in history_rows]
        attention = client.get("/proposals/pending", headers=merch, params={"status": "attention", "limit": 100})
        attention.raise_for_status()
        attention_rows = attention.json().get("proposals") or []
        expired_approve = client.post(
            f"/proposals/{seeded['expired']}/approve",
            headers={**merch, "Prefer": "respond-async"},
            json={"digest": "d" * 64},
        )
        unknown_approve = client.post(
            f"/proposals/{seeded['unknown']}/approve",
            headers={**merch, "Prefer": "respond-async"},
            json={"digest": "d" * 64},
        )
        live_pending = stage(client, merch_session, merch, "manage_inventory", {"items": [
            {"listing_id": "AR-1306", "action": "restock", "quantity": 1},
        ]}, f"m8-live-pending-{uuid4().hex[:8]}")
        actionable = client.get("/proposals/pending", headers=merch, params={"status": "actionable", "limit": 20})
        append_jsonl("journey.jsonl", {
            "stage": "m8_pages",
            "seeded": {k: seeded[k] for k in ("expired", "unknown", "partial")},
            "history_pages": history_pages,
            "history_count": len(history_rows),
            "history_unique": len(set(history_ids)),
            "seeded_history_present": all(pid in history_ids for pid in seeded["history"]),
            "expired_in_history": seeded["expired"] in history_ids,
            "partial_row": next((row for row in history_rows if row["proposal_id"] == seeded["partial"]), None),
            "unknown_attention": next((row for row in attention_rows if row["proposal_id"] == seeded["unknown"]), None),
            "expired_approve_status": expired_approve.status_code,
            "unknown_approve_status": unknown_approve.status_code,
            "live_pending_status": live_pending.status_code,
            "actionable": actionable.json() if actionable.is_success else actionable.text,
        })
        if live_pending.is_success:
            client.post(
                f"/proposals/{live_pending.json()['proposal_id']}/reject",
                headers=merch,
                json={"digest": live_pending.json()["digest"]},
            )

        processed_ok = (
            processed_body.get("existing_aftercare", {}).get("action") == "exchange"
            and all(not action["available"] and action["reason"] == "already_processed" for action in processed_body.get("actions") or [])
            and restage.status_code >= 400
        )
        other_line_ok = (
            (refund_a_applied or {}).get("status") == "applied"
            and all(not action["available"] and action["reason"] == "already_processed" for action in options_a.get("actions") or [])
            and any(action["action"] == "refund" and action["available"] for action in options_b.get("actions") or [])
            and after_order.get("status") == "delivered"
        )
        expired_actions = [action for action in expired_options.get("actions") or [] if action["action"] != "cancel"]
        expired_ok = (
            len(expired_actions) == 3
            and all(not action["available"] and action["reason"] == "outside_policy" for action in expired_actions)
            and expired_stage.status_code >= 400
            and expired_after.get("items", [{}])[0].get("aftercare") is None
        )
        s5_ok = (
            other_owner.status_code in {403, 404}
            and s4_order.is_success
            and (s4_options.json().get("policy_source") or {}).get("source") == "retail:policy:returns"
            and all(action.get("reason") == "delivery_date_unverified" for action in unverified.get("actions") or [] if action["action"] != "cancel")
            and missing_policy.get("policy_source") is None
            and missing_policy.get("policy_version") == fake_version
        )
        m4_ok = (
            promo_after.get("price") == promo_before.get("price")
            and promo_after.get("base_price") == promo_before.get("base_price")
            and reverse.status_code >= 400
        )
        m8_ok = (
            len(history_pages) >= 2
            and len(history_rows) == len(set(history_ids))
            and all(pid in history_ids for pid in seeded["history"])
            and seeded["expired"] in history_ids
            and next((row for row in history_rows if row["proposal_id"] == seeded["partial"]), {}).get("status") == "partial"
            and next((row for row in attention_rows if row["proposal_id"] == seeded["unknown"]), {}).get("status") == "effect_unknown"
            and expired_approve.status_code >= 400
            and unknown_approve.status_code == 409
            and live_pending.is_success
        )
        oracle = {
            "database": DB_URL.rsplit("/", 1)[-1],
            "s5": {
                "other_owner": other_owner.status_code,
                "s4_policy_source": (s4_options.json() or {}).get("policy_source") if s4_options.is_success else None,
                "unverified_delivery": unverified,
                "missing_policy": missing_policy,
                "pass": s5_ok,
            },
            "s6": {
                "already_processed": processed_ok,
                "other_line_order": multi_order,
                "other_line": other_line_ok,
                "expired_order": expired_order,
                "expired": expired_ok,
                "pass": processed_ok and other_line_ok and expired_ok,
            },
            "m4": {
                "before": {"price": promo_before.get("price"), "base_price": promo_before.get("base_price")},
                "after": {"price": promo_after.get("price"), "base_price": promo_after.get("base_price")},
                "promo_stage_status": promo.status_code,
                "promo_applied": promo_applied,
                "reverse_status": reverse.status_code,
                "pass": m4_ok,
            },
            "m8": {
                "history_pages": history_pages,
                "history_count": len(history_rows),
                "expired_approve_status": expired_approve.status_code,
                "unknown_approve_status": unknown_approve.status_code,
                "pass": m8_ok,
            },
            "natural_language": "not_run",
            "host_pass": bool(s5_ok and processed_ok and other_line_ok and expired_ok and m4_ok and m8_ok),
        }
        write_json("oracle.json", oracle)
        print(json.dumps({
            "s5": s5_ok, "s6": oracle["s6"]["pass"], "m4": m4_ok, "m8": m8_ok, "host_pass": oracle["host_pass"],
        }, ensure_ascii=False))
        return 0 if oracle["host_pass"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
