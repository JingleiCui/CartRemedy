"""Browser NL cross-end write journeys with strict pre-approval guards and independent PG readback."""

from __future__ import annotations

from datetime import UTC, datetime
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

import httpx
from playwright.sync_api import expect, sync_playwright

from browser import sign_in, web

# --- user-editable config ---
OUT = Path(sys.argv[1] if len(sys.argv) > 1 else ".cache/cartremedy/evidence/T28/browser-nl-write")
API = os.environ.get("CARTREMEDY_PROBE_API", "http://127.0.0.1:20830")
SKU = os.environ.get("CARTREMEDY_BROWSER_SKU", "AR-1108")
SHOP_MAX_TOTAL_CENTS = int(os.environ.get("CARTREMEDY_BROWSER_MAX_TOTAL_CENTS", "7000"))
SHOP_QUERY = (
    f"Add 1 unit of {SKU} to my cart, then stage checkout with a maximum total of "
    f"{SHOP_MAX_TOTAL_CENTS // 100} dollars. Ask for my approval before placing the order."
)
MERCH_QUERY = f"Stage a restock of 1 unit for listing {SKU} and wait for my approval. Do not apply it yourself."
SHOP_CONTINUE = (
    f"The cart update is approved. Continue staging checkout with a maximum total of "
    f"{SHOP_MAX_TOTAL_CENTS // 100} dollars and ask for my approval before placing the order."
)
SHOP_ONLY = os.environ.get("CARTREMEDY_BROWSER_WRITE_SHOP_ONLY") == "1"
USE_EXISTING_UI = os.environ.get("CARTREMEDY_USE_EXISTING_UI") == "1"
VIEWPORT = {
    "width": int(os.environ.get("CARTREMEDY_BROWSER_WIDTH", "1440")),
    "height": int(os.environ.get("CARTREMEDY_BROWSER_HEIGHT", "900")),
}
PRESSURE_KEY = "kern.memorystatus_vm_pressure_level"
# --- end config ---


def _parse_expiry(value: str | None) -> datetime | None:
    if not value:
        return None
    parsed = datetime.fromisoformat(value)
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed


def proposal_approval_blockers(
    item: dict,
    *,
    expected_actor: str,
    expected_tenant: str,
    expected_role: str,
    allowed_tools: set[str],
    expected_sku: str | None = None,
    expected_quantity: int | None = None,
    expected_delta: int | None = None,
    max_total_cents: int | None = None,
    expected_task_ids: set[str] | None = None,
    now: datetime | None = None,
) -> list[str]:
    """Fail-closed pre-approval guard: rejects any proposal outside the declared scope."""
    now = now or datetime.now(UTC)
    body = item.get("proposal") or {}
    args = body.get("arguments") or {}
    quote = (body.get("expected_versions") or {}).get("quote") or {}
    principal = body.get("principal") or {}
    tool = body.get("tool")
    blockers: list[str] = []

    if not item.get("digest"):
        blockers.append("missing_digest")
    if item.get("status") not in {None, "pending"}:
        blockers.append("not_pending")
    if (
        principal.get("actor_id") != expected_actor
        or principal.get("tenant_id") != expected_tenant
        or principal.get("role") != expected_role
    ):
        blockers.append("wrong_principal")
    if expected_task_ids is not None:
        tid = item.get("task_id") or body.get("task_id")
        if tid not in expected_task_ids:
            blockers.append("wrong_task")
    if tool not in allowed_tools:
        blockers.append("wrong_tool")
    expiry = _parse_expiry(body.get("expires_at"))
    if expiry is None or now >= expiry:
        blockers.append("expired")

    if tool == "set_cart_quantity":
        if expected_sku and args.get("product_id") != expected_sku:
            blockers.append("wrong_sku")
        if expected_quantity is not None and args.get("quantity") != expected_quantity:
            blockers.append("wrong_quantity")
    elif tool == "checkout":
        req_max = args.get("max_total_cents")
        quote_total = quote.get("total_cents")
        if max_total_cents is not None:
            if req_max is not None and int(req_max) > max_total_cents:
                blockers.append("max_total_exceeded")
            if quote_total is not None and int(quote_total) > max_total_cents:
                blockers.append("quote_total_exceeded")
        if expected_sku and quote.get("items"):
            skus = {line.get("product_id") for line in quote["items"]}
            if skus != {expected_sku}:
                blockers.append("wrong_checkout_items")
    elif tool == "manage_inventory":
        items = args.get("items") or []
        if not isinstance(items, list) or len(items) != 1:
            blockers.append("wrong_inventory_items")
        else:
            row = items[0] if isinstance(items[0], dict) else {}
            if row.get("action") != "restock":
                blockers.append("wrong_action")
            if expected_sku and row.get("listing_id") != expected_sku:
                blockers.append("wrong_sku")
            if expected_delta is not None and row.get("quantity") != expected_delta:
                blockers.append("wrong_delta")

    return blockers


def swap_used() -> float:
    raw = subprocess.check_output(["sysctl", "-n", "vm.swapusage"], text=True)
    return float(re.search(r"used = ([\d.]+)M", raw)[1])


def resource_sample(baseline: float) -> dict:
    level = int(subprocess.check_output(["sysctl", "-n", PRESSURE_KEY], text=True))
    current = swap_used()
    sample = {"pressure_level": level, "swap_mib": current, "delta_mib": round(current - baseline, 2)}
    with (OUT / "resource.jsonl").open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(sample) + "\n")
    if current - baseline > 2048 or level != 1:
        raise RuntimeError(f"resource gate: {sample}")
    return sample


def write_json(name: str, payload) -> None:
    (OUT / name).write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n")


def new_conversation(page) -> None:
    button = page.get_by_role("button", name="New conversation")
    if button.count():
        before_options = page.get_by_label("Conversation").locator("option").count()
        button.click()
        expect(page.get_by_label("Conversation").locator("option")).to_have_count(before_options + 1, timeout=15000)
        expect(button).to_be_enabled(timeout=15000)


def fetch_pending_proposals(client: httpx.Client, headers: dict) -> list[dict]:
    resp = client.get("/proposals/pending", headers=headers)
    resp.raise_for_status()
    payload = resp.json()
    return payload if isinstance(payload, list) else (payload.get("proposals") or payload.get("items") or [])


def verify_before_browser_approve(client: httpx.Client, headers: dict, **guard_kwargs) -> dict:
    items = [p for p in fetch_pending_proposals(client, headers) if p.get("status") in {None, "pending"}]
    if not items:
        raise RuntimeError("no_pending_proposal_for_browser_approve")
    target = items[0]
    blockers = proposal_approval_blockers(target, **guard_kwargs)
    if blockers:
        raise RuntimeError(f"proposal_guard_rejected:{blockers}:{target.get('proposal_id')}")
    return {
        "proposal_id": target.get("proposal_id"),
        "digest": target.get("digest"),
        "tool": (target.get("proposal") or {}).get("tool"),
        "arguments": (target.get("proposal") or {}).get("arguments"),
        "task_id": target.get("task_id"),
        "blockers": [],
    }


def _pg_counts(db_url: str | None) -> dict | None:
    if not db_url:
        return None
    from cartremedy.storage.postgres import PostgresStorage

    storage = PostgresStorage(db_url)
    with storage.connection() as conn:
        receipts = conn.execute("SELECT COUNT(*) AS n FROM receipts").fetchone()["n"]
        approvals = conn.execute("SELECT COUNT(*) AS n FROM approvals WHERE decision='approved'").fetchone()["n"]
    return {"receipt_count": int(receipts), "approved_count": int(approvals)}


def _run_with_surfaces(shop_url: str, merch_url: str, shopper: str, merchant: str, baseline: float) -> dict:
    shop_headers = {"Authorization": f"Bearer {shopper}"}
    merch_headers = {"Authorization": f"Bearer {merchant}"}
    db_url = os.environ.get("CARTREMEDY_DATABASE_URL")
    audited_approvals: list[dict] = []
    with httpx.Client(base_url=API, timeout=30, trust_env=False) as client:
        ready = client.get("/health/ready")
        ready.raise_for_status()
        write_json("ready.json", ready.json())
        orders_before = [item["order_id"] for item in client.get("/retail/orders", headers=shop_headers).json()]
        stock_before = (client.get("/merchant/listings", headers=merch_headers, params={"sku": SKU}).json().get("listing") or {}).get("stock")
        pg_before = _pg_counts(db_url)

        approvals = 0
        continues = 0
        stock_after_restock = stock_before
        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel="chrome", headless=True)
            try:
                # Step 1 (Merchant -> PG): Restock SKU +1 with strict pre-approval guard (single tab at a time)
                if not SHOP_ONLY:
                    merch = browser.new_page(viewport=VIEWPORT)
                    try:
                        sign_in(merch, merch_url, merchant)
                        new_conversation(merch)
                        expect(merch.get_by_text("No tasks in this conversation")).to_be_visible(timeout=15000)
                        merch.get_by_label("What would you like to do?").fill(MERCH_QUERY)
                        merch.get_by_role("button", name="Send to assistant").click()
                        expect(merch.get_by_text("Task status")).to_be_visible(timeout=30000)
                        deadline = time.monotonic() + 180
                        while time.monotonic() < deadline:
                            resource_sample(baseline)
                            approve = merch.get_by_role("button", name="Approve proposal")
                            if approve.count() and approve.first.is_visible():
                                audited = verify_before_browser_approve(
                                    client, merch_headers,
                                    expected_actor="demo-operator",
                                    expected_tenant="acme-retail",
                                    expected_role="merchant",
                                    allowed_tools={"manage_inventory"},
                                    expected_sku=SKU,
                                    expected_delta=1,
                                )
                                audited_approvals.append({"surface": "merchant", **audited})
                                approve.first.click()
                                break
                            time.sleep(1)
                        else:
                            raise RuntimeError("merchant_approve_timeout")
                        expect(merch.get_by_text("Applied · Receipt")).to_be_visible(timeout=120000)
                        resource_sample(baseline)
                        merch.locator(".cr-assistant").screenshot(path=str(OUT / "merchant-write.png"))
                        stock_after_restock = (
                            client.get("/merchant/listings", headers=merch_headers, params={"sku": SKU}).json().get("listing") or {}
                        ).get("stock")
                    finally:
                        merch.close()

                # Step 2 (Consumer -> same SKU -> PG): Add to cart & checkout with strict pre-approval guards
                shop = browser.new_page(viewport=VIEWPORT)
                try:
                    sign_in(shop, shop_url, shopper)
                    expect(shop.get_by_text(SKU)).to_be_visible(timeout=15000)
                    new_conversation(shop)
                    expect(shop.get_by_text("No tasks in this conversation")).to_be_visible(timeout=15000)
                    shop.get_by_label("What would you like to do?").fill(SHOP_QUERY)
                    shop.get_by_role("button", name="Send to assistant").click()
                    expect(shop.get_by_text("Task status")).to_be_visible(timeout=30000)
                    deadline = time.monotonic() + 360
                    while time.monotonic() < deadline and approvals < 4:
                        resource_sample(baseline)
                        approve = shop.get_by_role("button", name="Approve proposal")
                        if approve.count() and approve.first.is_visible():
                            audited = verify_before_browser_approve(
                                client, shop_headers,
                                expected_actor="demo-user",
                                expected_tenant="acme-retail",
                                expected_role="shopping",
                                allowed_tools={"set_cart_quantity", "checkout"},
                                expected_sku=SKU,
                                expected_quantity=1,
                                max_total_cents=SHOP_MAX_TOTAL_CENTS,
                            )
                            audited_approvals.append({"surface": "shopping", **audited})
                            approve.first.click()
                            approvals += 1
                            time.sleep(2)
                            continue
                        status = shop.get_by_text("Task status")
                        if status.count() and "succeeded" in (status.first.inner_text() or ""):
                            break
                        cont = shop.get_by_role("button", name="Continue task")
                        if cont.count() and cont.first.is_visible() and continues < 3:
                            cont.first.click()
                            expect(shop.locator("p[role=status]").filter(has_text="Continuing ·")).to_be_visible(timeout=10000)
                            shop.get_by_label("What would you like to do?").fill(SHOP_CONTINUE)
                            shop.get_by_role("button", name="Send to assistant").click()
                            continues += 1
                            time.sleep(2)
                            continue
                        time.sleep(1)
                    resource_sample(baseline)
                    shop.locator(".cr-assistant").screenshot(path=str(OUT / "shop-write.png"))
                finally:
                    shop.close()
            finally:
                browser.close()

        # Step 3: Independent cross-end readback + repeat-approval zero-effect check
        orders_after = client.get("/retail/orders", headers=shop_headers).json()
        new_orders = [item for item in orders_after if item["order_id"] not in orders_before]
        stock_after = (client.get("/merchant/listings", headers=merch_headers, params={"sku": SKU}).json().get("listing") or {}).get("stock")
        cart_after = client.get("/retail/cart", headers=shop_headers).json()
        pg_after = _pg_counts(db_url)

        merchant_order_view = None
        if len(new_orders) == 1:
            oid = new_orders[0]["order_id"]
            mv = client.get(f"/merchant/orders/{oid}", headers=merch_headers)
            if mv.is_success:
                merchant_order_view = mv.json()

        # Repeat approval on already-applied proposal must be rejected with zero extra effect
        repeat_approval_check = {"checked": False, "zero_effect": True}
        if audited_approvals:
            last = audited_approvals[-1]
            hdrs = shop_headers if last["surface"] == "shopping" else merch_headers
            rep = client.post(
                f"/proposals/{last['proposal_id']}/approve",
                headers={**hdrs, "Prefer": "respond-async"},
                json={"digest": last["digest"]},
            )
            pg_after_repeat = _pg_counts(db_url)
            stock_after_repeat = (
                client.get("/merchant/listings", headers=merch_headers, params={"sku": SKU}).json().get("listing") or {}
            ).get("stock")
            repeat_approval_check = {
                "checked": True,
                "http_status": rep.status_code,
                "rejected_or_idempotent": rep.status_code in {400, 404, 409, 422},
                "zero_effect": (stock_after_repeat == stock_after) and (pg_after_repeat == pg_after),
            }

    order_ok = (
        len(new_orders) == 1
        and any(item.get("product_id") == SKU and item.get("quantity") == 1 for item in (new_orders[0].get("items") or []))
        and float(new_orders[0].get("total") or 0) * 100 <= SHOP_MAX_TOTAL_CENTS
        and cart_after.get("item_count") == 0
    )
    cross_end_order_match = (
        merchant_order_view is not None
        and len(new_orders) == 1
        and merchant_order_view.get("order_id") == new_orders[0]["order_id"]
        and merchant_order_view.get("total") == new_orders[0].get("total")
    )
    stock_chain_ok = (
        stock_before is not None
        and (SHOP_ONLY or stock_after_restock == stock_before + 1)
        and stock_after == (stock_after_restock - 1)
    )
    pg_ok = (
        pg_before is None
        or (
            pg_after is not None
            and pg_after["receipt_count"] >= pg_before["receipt_count"] + len(audited_approvals)
            and pg_after["approved_count"] == pg_before["approved_count"] + len(audited_approvals)
        )
    )
    results = {
        "sku": SKU,
        "audited_approvals": audited_approvals,
        "shopping": {
            "approvals_clicked": approvals,
            "continues_clicked": continues,
            "new_orders": new_orders,
            "cart_after": cart_after,
            "passed": order_ok,
        },
        "merchant": {
            "sku": SKU,
            "stock_before": stock_before,
            "stock_after_restock": stock_after_restock,
            "stock_after_checkout": stock_after,
            "merchant_order_match": cross_end_order_match,
            "passed": stock_chain_ok and cross_end_order_match,
        },
        "pg_counts": {"before": pg_before, "after": pg_after, "ok": pg_ok},
        "repeat_approval": repeat_approval_check,
        "passed": bool(order_ok and stock_chain_ok and cross_end_order_match and pg_ok and repeat_approval_check["zero_effect"]),
    }
    return results


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    shopper = os.environ["CARTREMEDY_SHOPPER_TOKEN"]
    merchant = os.environ["CARTREMEDY_MERCHANT_TOKEN"]
    baseline = swap_used()
    resource_sample(baseline)
    if USE_EXISTING_UI:
        results = _run_with_surfaces("http://127.0.0.1:20831", "http://127.0.0.1:20832", shopper, merchant, baseline)
    else:
        with web("storefront", 20831, OUT) as shop_url, web("merchant", 20832, OUT) as merch_url:
            results = _run_with_surfaces(shop_url, merch_url, shopper, merchant, baseline)
    write_json("summary.json", results)
    print(json.dumps({
        "passed": results["passed"],
        "shopping": results["shopping"]["passed"],
        "merchant": results["merchant"]["passed"],
        "cross_end_order_match": results["merchant"]["merchant_order_match"],
        "repeat_zero_effect": results["repeat_approval"]["zero_effect"],
    }))
    return 0 if results["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
