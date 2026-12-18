"""Exercise checkout, refund and cross-role pricing in Chrome against isolated PG."""

import json
import os
import sys
import time
from contextlib import ExitStack
from pathlib import Path

import httpx
from playwright.sync_api import expect, sync_playwright
from browser import web, sign_in, checkout, compare_products, shopper_aftercare

logs = Path(sys.argv[1])
logs.mkdir(parents=True, exist_ok=True)
(logs / "journey.jsonl").touch(exist_ok=False)
buyer = os.environ["CARTREMEDY_SHOPPER_TOKEN"]
merchant = os.environ["CARTREMEDY_MERCHANT_TOKEN"]
root = os.environ.get("CARTREMEDY_PROBE_API", "http://127.0.0.1:20938")

def record(stage, **data):
    with (logs / "journey.jsonl").open("a") as file:
        file.write(json.dumps({"stage": stage, **data}) + "\n")
    print(stage, flush=True)

with ExitStack() as stack:
    api = stack.enter_context(httpx.Client(base_url=root))
    shopper_url = stack.enter_context(web("storefront", 20831, logs))
    merchant_url = stack.enter_context(web("merchant", 20832, logs))
    pw = stack.enter_context(sync_playwright())
    chromium = pw.chromium.launch(channel="chrome", headless=True)
    stack.callback(chromium.close)
    errors = []
    compact = "--compact" in sys.argv[2:]
    viewport = {"width": 1280, "height": 800} if compact else {"width": 1440, "height": 900}
    pages = [chromium.new_page(viewport=viewport) for _ in range(2)]
    for page in pages:
        page.on("pageerror", lambda err: errors.append(str(err)))
        def save_response(response):
            path = response.url.removeprefix(root)
            if response.url.startswith(root) and response.request.method == "POST" and "/proposals" in path:
                record("approval_http", url=path, status=response.status)
        page.on("response", save_response)
    shop, ops = pages
    sign_in(shop, shopper_url, buyer)
    expect(shop.get_by_role("button", name="Agent Lab")).to_have_count(0)
    compare_products(shop)
    shop.get_by_role("button", name="Preferences", exact=True).click()
    shop.get_by_label("Preference name").fill("colors")
    shop.get_by_label("Preference value").fill("navy")
    shop.get_by_role("button", name="Save preference").click()
    expect(shop.get_by_text("colors: navy", exact=True)).to_be_visible()
    shop.get_by_role("button", name="Delete", exact=True).click()
    expect(shop.get_by_text("colors: navy", exact=True)).to_have_count(0)
    record("comparison_and_preference_removal")
    shop.get_by_role("button", name="Catalog", exact=True).click()
    checkout(shop)
    shopper_aftercare(shop, api, buyer, merchant)
    orders = api.get("/retail/orders", headers={"Authorization":"Bearer " + buyer}).raise_for_status().json()
    refunded = next(order for order in orders if order["order_id"].startswith("CR-") and order["status"] == "refunded")
    record("consumer_checkout_and_refund", order=refunded["order_id"], status=refunded["status"])
    shop.screenshot(path=logs / "consumer.png")

    sign_in(ops, merchant_url, merchant)
    ops.get_by_role("button", name="Operations", exact=True).click()
    ops.get_by_label("Operation", exact=True).select_option("manage_pricing")
    ops.get_by_label("Select product").select_option("AR-1301")
    ops.get_by_label("New price (USD)").fill("43.00")
    ops.get_by_role("button", name="Review change").click()
    ops.get_by_role("button", name="Approve proposal").press("Enter")
    expect(ops.get_by_text("Applied · Receipt")).to_be_visible()
    price = api.get("/retail/catalog/AR-1301", headers={"Authorization":"Bearer " + buyer}).raise_for_status().json()["price"]
    assert price == 43, price
    shop.reload()
    sign_in(shop, shopper_url, buyer)
    shop.get_by_label("Find by name or SKU").fill("AR-1301")
    expect(shop.locator(".cr-product").filter(has_text="AR-1301")).to_contain_text("$43.00")
    record("merchant_price_consumer_readback", price=price)
    ops.get_by_role("button", name="Operations", exact=True).click()
    ops.get_by_label("Operation", exact=True).select_option("update_listing")
    ops.get_by_label("Select product").select_option("AR-1301")
    ops.get_by_label("Copy").fill("Text for the isolated browser acceptance.")
    ops.get_by_role("button", name="Review change").click()
    ops.get_by_role("button", name="Approve proposal").click()
    expect(ops.get_by_text("Applied · Receipt")).to_be_visible()
    product = api.get("/retail/catalog/AR-1301", headers={"Authorization": f"Bearer {buyer}"}).raise_for_status().json()
    assert product["short_description"] == "Text for the isolated browser acceptance."
    record("listing_edit_readback", product_id=product["product_id"])
    ops.get_by_label("Operation", exact=True).select_option("draft_campaign")
    ops.get_by_label("Name", exact=True).fill("Sandbox draft")
    ops.get_by_label("Products for the draft").select_option(["AR-1301", "AR-1304"])
    ops.get_by_label("Copy").fill("A fictional draft, never sent.")
    ops.get_by_role("button", name="Review change").click()
    ops.get_by_role("button", name="Approve proposal").click()
    expect(ops.get_by_text("Applied · Receipt")).to_be_visible()
    drafts = api.get("/merchant/campaign-drafts", headers={"Authorization": f"Bearer {merchant}"}).raise_for_status().json()
    assert drafts[0]["status"] == "draft" and len(drafts[0]["draft"]["products"]) == 2
    record("campaign_draft_readback", status=drafts[0]["status"])
    ops.screenshot(path=logs / "merchant.png")

    shop.get_by_role("button", name="Notifications", exact=True).click()
    shop.get_by_label("Product", exact=True).select_option("AR-1301")
    shop.get_by_label("Alert condition").select_option("price")
    shop.get_by_label("Price threshold (USD)").fill("42.50")
    shop.get_by_role("button", name="Create alert").click()
    expect(shop.get_by_role("button", name="Cancel alert")).to_be_visible()
    subscriptions = api.get("/retail/subscriptions", headers={"Authorization": f"Bearer {buyer}"}).raise_for_status().json()
    assert any(item["product_id"] == "AR-1301" and item["active"] for item in subscriptions)
    ops.get_by_label("Operation", exact=True).select_option("manage_pricing")
    ops.get_by_label("Select product").select_option("AR-1301")
    ops.get_by_label("New price (USD)").fill("42.00")
    ops.get_by_role("button", name="Review change").click()
    ops.get_by_role("button", name="Approve proposal").click()
    expect(ops.get_by_text("Applied · Receipt")).to_be_visible()
    for _ in range(20):
        notices = api.get("/retail/notifications", headers={"Authorization": f"Bearer {buyer}"}).raise_for_status().json()
        if notices:
            break
        time.sleep(0.25)
    assert len(notices) == 1 and notices[0]["product_id"] == "AR-1301"
    shop.reload()
    sign_in(shop, shopper_url, buyer)
    shop.get_by_role("button", name="Notifications", exact=True).click()
    expect(shop.get_by_text("AR-1301 met your alert condition.", exact=True)).to_be_visible()
    shop.get_by_role("button", name="Cancel alert").click()
    expect(shop.get_by_role("button", name="Cancel alert")).to_have_count(0)
    subscriptions = api.get("/retail/subscriptions", headers={"Authorization": f"Bearer {buyer}"}).raise_for_status().json()
    assert not any(item["product_id"] == "AR-1301" and item["active"] for item in subscriptions)
    record("price_alert_created_triggered_and_cancelled", notification_id=notices[0]["id"])
    ops.get_by_label("Operation", exact=True).select_option("manage_inventory")
    items = ("AR-1301", "AR-1304")
    def stocks():
        return {
            sku: api.get("/merchant/listings", params={"sku": sku},
                         headers={"Authorization": f"Bearer {merchant}"}).raise_for_status().json()["listing"]["stock"]
            for sku in items
        }
    before = stocks()
    ops.get_by_label("Inventory products", exact=True).select_option(list(items))
    ops.get_by_label("Units to add per product").fill("1")
    ops.get_by_role("button", name="Review change").click()
    expect(ops.get_by_role("button", name="Approve proposal")).to_be_visible()
    assert stocks() == before
    ops.get_by_role("button", name="Approve proposal").click()
    expect(ops.get_by_text("Applied · Receipt")).to_be_visible()
    after = stocks()
    assert after == {sku: quantity + 1 for sku, quantity in before.items()}
    proposals = api.get("/proposals/pending", headers={"Authorization": f"Bearer {merchant}"}).raise_for_status().json()["proposals"]
    applied = next(item for item in proposals if item["proposal"]["tool"] == "manage_inventory")
    application = f"/proposals/{applied['proposal_id']}/application"
    assert api.get(application, headers={"Authorization": f"Bearer {buyer}"}).status_code == 404
    repeated = api.post(
        f"/proposals/{applied['proposal_id']}/approve",
        json={"digest": applied["digest"]}, headers={"Authorization": f"Bearer {merchant}", "Prefer": "respond-async"},
    ).raise_for_status().json()
    assert repeated["receipt_id"] == applied["receipt"]["receipt_id"] and stocks() == after
    record("batch_restock_and_approval_replay", before=before, after=after, receipt_id=repeated["receipt_id"])

    ops.get_by_role("button", name="Incidents", exact=True).click()
    ops.get_by_text("Local Sandbox Demo Fixture (Non-Production)", exact=True).click()
    ops.get_by_label("Fixture SKU").fill("AR-1501")
    ops.get_by_role("button", name="Simulate stock shortage").click()
    expect(ops.get_by_text("0 in stock · 1 affected orders")).to_be_visible()
    ops.get_by_role("button", name="Review restock").click()
    ops.get_by_role("button", name="Approve proposal").click()
    expect(ops.get_by_text("Applied · Receipt")).to_be_visible()
    ops.get_by_role("button", name="Recheck latest stock").click()
    expect(ops.get_by_text("1 in stock · 0 affected orders")).to_be_visible()
    record("fixture_incident_and_restock")

    ops.get_by_role("button", name="Agent Lab", exact=True).click()
    expect(ops.get_by_role("complementary", name="Agent Lab Navigation")).to_be_visible()
    record("merchant_lab", errors=errors)
    assert not errors
    for page in pages:
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), viewport
    record("viewport", **viewport)
    if compact:
        shop.context.set_offline(True)
        try:
            assert shop.evaluate("(url) => fetch(url).then(() => false, () => true)", root + "/health/live")
        finally:
            shop.context.set_offline(False)
        shop.reload()
        sign_in(shop, shopper_url, buyer)
        shop.get_by_role("button", name="Orders", exact=True).click()
        expect(shop.get_by_role("button", name=refunded["order_id"], exact=True)).to_be_visible()
        record("offline_then_reload_order_recovered", order=refunded["order_id"])

    if "--model" in sys.argv[2:]:
        prompt = "What is the current price of AR-1301? Just look up the price. Do not change my cart."
        with shop.expect_response(
            lambda response: response.request.method == "POST" and response.url.endswith("/turns"),
        ) as submitted:
            shop.get_by_label("What would you like to do?").fill(prompt)
            shop.get_by_role("button", name="Send to assistant").click()
        response = submitted.value
        assert response.status == 202
        task_id = response.json()["task"]["id"]
        record("model_queued", task_id=task_id, status=response.status)
        expect(shop.locator(".cr-answer")).to_be_visible(timeout=120_000)
        headers = {"Authorization": f"Bearer {buyer}"}
        task = api.get(f"/tasks/{task_id}", headers=headers).raise_for_status().json()
        trace = api.get(f"/lab/traces/{task_id}", headers=headers).raise_for_status().json()
        model_events = [event["payload"] for event in trace if event["type"] == "model_response"]
        record("model_result", task_id=task_id, status=task["status"],
               answer=shop.locator(".cr-answer").inner_text(), model_events=model_events)
        shop.reload()
        sign_in(shop, shopper_url, buyer)
        expect(shop.get_by_text(prompt[:48], exact=True)).to_be_visible()
        record("model_session_recovered", task_id=task_id)
        assert model_events and task["status"] == "succeeded", task["status"]
        assert "$42" in next(event["payload"]["answer"] for event in reversed(trace) if event["type"] == "turn_complete")
