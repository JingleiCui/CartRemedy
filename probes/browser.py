"""Exercise both built Retail surfaces against the running local API."""

from contextlib import ExitStack, contextmanager
from datetime import date, timedelta
import json
import os
from pathlib import Path
import secrets
import subprocess
import tempfile
import time

import httpx
from playwright.sync_api import expect, sync_playwright

from acceptance import ROOT, host, require, token_headers


@contextmanager
def web(surface, port, directory):
    log_path = directory / f"{surface}.log"
    with log_path.open("w") as log:
        process = subprocess.Popen([ROOT / "apps/web.sh", f"start-{surface}"], cwd=ROOT,
                                   stdout=log, stderr=subprocess.STDOUT)
        try:
            address = f"http://127.0.0.1:{port}"
            with httpx.Client(trust_env=False, timeout=5) as check:
                deadline = time.monotonic() + 20
                while time.monotonic() < deadline:
                    if process.poll() is not None:
                        raise RuntimeError(f"Next.js exited before startup. See {log_path}")
                    try:
                        if check.get(address).status_code == 200:
                            break
                    except httpx.ConnectError:
                        time.sleep(0.2)
                else:
                    raise RuntimeError(f"{surface} did not answer")
            yield address
        finally:
            process.terminate()
            process.wait(timeout=10)


def sign_in(page, address, token):
    page.goto(address)
    page.get_by_label("Workspace token").fill(token)
    page.get_by_role("button", name="Open workspace").click()
    expect(page.get_by_role("navigation", name="Workspace")).to_be_visible()


def compare_products(page):
    search = page.get_by_label("Find by name or SKU")
    for sku in ("AR-1106", "AR-1108"):
        search.fill(sku)
        page.locator(".cr-product").get_by_role("button", name="Compare", exact=True).click()
    expect(page.get_by_role("button", name="Remove from comparison")).to_have_count(2)
    for _ in range(2):
        page.get_by_role("button", name="Remove from comparison").first.click()
    search.fill("")


def shopper_image_assistant(page, state):
    source = ROOT / ".cache/upstream/commerce/examples/retail/storefront-web/public/products/AR-1106.webp"
    path = state / "shopper-webcam.png"
    subprocess.run(["sips", "-Z", "480", "-s", "format", "png", str(source), "--out", str(path)],
                   check=True, stdout=subprocess.DEVNULL)
    page.get_by_role("navigation").get_by_role("button", name="Catalog", exact=True).click()
    page.get_by_label("Add product photo").set_input_files(path)
    page.get_by_label("What would you like to do?").fill(
        "Identify the product type in the photo, then use find_products to get an in-stock match under $100."
    )
    page.get_by_role("button", name="Send to assistant").click()
    expect(page.get_by_role("status").filter(has_text="webcam")).to_be_visible(timeout=120000)
    card = page.locator(".cr-product").filter(has_text="AR-1106")
    expect(card).to_contain_text("$69.00")
    expect(card).to_contain_text("In stock")


def checkout(page):
    page.get_by_label("Find by name or SKU").fill("AR-1301")
    page.get_by_role("button", name="Add to cart", exact=True).click()
    expect(page.get_by_text("Cart updated")).to_be_visible()
    page.get_by_role("navigation").get_by_role("button", name="Cart", exact=True).click()
    page.get_by_label("Maximum total", exact=False).fill("47.99")
    page.get_by_role("button", name="Review demo checkout").click()
    expect(page.get_by_text("Total $47.99")).to_be_visible()
    page.get_by_role("button", name="Approve proposal").click()
    expect(page.get_by_text("Applied · Receipt")).to_be_visible()
    expect(page.get_by_text("Your cart is empty.")).to_be_visible()


def merchant_restock(page):
    page.get_by_role("button", name="Operations").click()
    page.get_by_label("Listing SKU").fill("AR-1002")
    page.get_by_label("Units to add").fill("3")
    page.get_by_role("button", name="Review change").click()
    expect(page.get_by_text("Review proposed action")).to_be_visible()
    page.get_by_role("button", name="Approve proposal").click()
    expect(page.get_by_text("Applied · Receipt")).to_be_visible()
    page.get_by_role("button", name="Listings", exact=True).click()
    listing = page.get_by_role("row").filter(has_text="AR-1002")
    expect(listing.get_by_role("cell", name="3", exact=True)).to_be_visible()


def shopper_preferences_alert(page):
    nav = page.get_by_role("navigation", name="Workspace")
    nav.get_by_role("button", name="Preferences").click()
    page.get_by_label("Preference name").fill("colors")
    page.get_by_label("Preference value").fill("navy")
    page.get_by_role("button", name="Save preference").click()
    expect(page.get_by_text("colors: navy", exact=True)).to_be_visible()
    page.get_by_role("button", name="Delete", exact=True).click()
    expect(page.get_by_text("colors: navy", exact=True)).to_have_count(0)
    nav.get_by_role("button", name="Notifications").click()
    page.get_by_label("Product SKU").fill("AR-1002")
    page.get_by_role("button", name="Create alert").click()
    expect(page.get_by_role("button", name="Cancel alert")).to_be_visible()


def fixture_headers(api, merchant):
    headers = token_headers(merchant)
    if api.base_url.host in {"localhost", "127.0.0.1", "::1"} and os.getenv("CARTREMEDY_OPERATOR_TOKEN"):
        headers["X-Operator-Token"] = os.environ["CARTREMEDY_OPERATOR_TOKEN"]
    return headers


def shopper_aftercare(page, api, buyer, merchant):
    buyer_headers = token_headers(buyer)
    orders = require(api.get("/retail/orders", headers=buyer_headers))
    current = next(order["order_id"] for order in orders if order["order_id"].startswith("CR-"))
    require(api.post(f"/merchant/fixtures/orders/{current}/delivery", headers=fixture_headers(api, merchant)))
    page.get_by_role("navigation").get_by_role("button", name="Orders", exact=True).click()
    page.get_by_role("button", name=current).click()
    page.locator("select[name=action]").select_option("refund")
    page.get_by_label("Item is in original condition").check()
    page.get_by_role("button", name="Review after-sales action").click()
    expect(page.get_by_text("Amount $42.00")).to_be_visible()
    page.get_by_role("button", name="Approve proposal").click()
    expect(page.get_by_text("Applied · Receipt")).to_be_visible()
    assert require(api.get(f"/retail/orders/{current}", headers=buyer_headers))["status"] == "refunded"


def merchant_incident(page):
    nav = page.get_by_role("navigation")
    nav.get_by_role("button", name="Incidents").click()
    page.get_by_label("Fixture SKU").fill("AR-1501")
    page.get_by_role("button", name="Simulate stock shortage").click()
    expect(page.get_by_text("0 in stock · 1 affected orders")).to_be_visible()
    page.get_by_role("button", name="Review restock").click()
    page.get_by_role("button", name="Approve proposal").click()
    expect(page.get_by_text("Applied · Receipt")).to_be_visible()
    page.get_by_role("button", name="Recheck latest stock").click()
    expect(page.get_by_text("1 in stock · 0 affected orders")).to_be_visible()


def merchant_catalog_changes(page, api, buyer, merchant):
    page.get_by_role("navigation").get_by_role("button", name="Operations").click()
    selector = page.get_by_label("Operation", exact=True)
    selector.select_option("update_listing")
    page.get_by_label("Listing SKU").fill("AR-1301")
    page.get_by_label("Copy").fill("A cushioned yoga mat for regular practice.")
    page.get_by_role("button", name="Review change").click()
    page.get_by_role("button", name="Approve proposal").click()
    expect(page.get_by_text("Applied · Receipt")).to_be_visible()
    product = require(api.get("/retail/catalog/AR-1301", headers=token_headers(buyer)))
    assert product["short_description"] == "A cushioned yoga mat for regular practice."

    selector.select_option("manage_pricing")
    page.get_by_label("New price in cents").fill("4300")
    page.get_by_role("button", name="Review change").click()
    page.get_by_role("button", name="Approve proposal").click()
    expect(page.get_by_text("Applied · Receipt")).to_be_visible()
    assert require(api.get("/retail/catalog/AR-1301", headers=token_headers(buyer)))["price"] == 43

    selector.select_option("manage_promotion")
    page.get_by_label("Name", exact=True).fill("Studio week")
    page.get_by_label("Discount percentage").fill("5")
    page.get_by_label("Starts").fill(date.today().isoformat())
    page.get_by_label("Ends").fill((date.today() + timedelta(days=3)).isoformat())
    page.get_by_role("button", name="Review change").click()
    page.get_by_role("button", name="Approve proposal").click()
    expect(page.get_by_text("Applied · Receipt")).to_be_visible()
    assert require(api.get("/retail/catalog/AR-1301", headers=token_headers(buyer)))["price"] == 40.85

    selector.select_option("draft_campaign")
    page.get_by_label("Name", exact=True).fill("Studio starters")
    page.get_by_label("Product SKUs, separated by commas").fill("AR-1301, AR-1304")
    page.get_by_label("Copy").fill("A short fictional studio kit.")
    page.get_by_role("button", name="Review change").click()
    expect(page.get_by_text("Studio starters", exact=True)).to_be_visible()
    page.get_by_role("button", name="Approve proposal").click()
    expect(page.get_by_text("Applied · Receipt")).to_be_visible()
    drafts = require(api.get("/merchant/campaign-drafts", headers=token_headers(merchant)))
    assert drafts[0]["status"] == "draft" and len(drafts[0]["draft"]["products"]) == 2


def merchant_model_and_replay(page):
    page.get_by_role("navigation").get_by_role("button", name="Overview", exact=True).click()
    page.get_by_label("What would you like to do?").fill(
        "Use analyze_sales to run exactly SELECT SUM(stock) AS total FROM listings. Tell me the result."
    )
    page.get_by_role("button", name="Send to assistant").click()
    expect(page.get_by_text("Analysis results")).to_be_visible(timeout=120000)
    page.get_by_role("navigation").get_by_role("button", name="Agent Lab").click()
    page.get_by_role("button", name="Replay offline").click()
    expect(page.get_by_text("Replay completed", exact=False)).to_be_visible()


def main():
    buyer, merchant = secrets.token_urlsafe(), secrets.token_urlsafe()
    directory = Path(os.environ.get("CARTREMEDY_BROWSER_EVIDENCE", ROOT / ".cache/cartremedy/evidence/T12"))
    directory.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="cartremedy-browser-") as state, ExitStack() as stack:
        api = stack.enter_context(host(Path(state) / "test.db", 20830, buyer, merchant, directory / "host.log"))
        consumer_url = stack.enter_context(web("storefront", 20831, directory))
        merchant_url = stack.enter_context(web("merchant", 20832, directory))
        playwright = stack.enter_context(sync_playwright())
        chromium = os.environ.get("CARTREMEDY_CHROMIUM")
        browser = playwright.chromium.launch(executable_path=chromium)
        shopping_page = browser.new_page(viewport={"width": 1440, "height": 960})
        merchant_page = browser.new_page(viewport={"width": 1440, "height": 960})
        issues = []
        for page in shopping_page, merchant_page:
            page.on("pageerror", lambda error: issues.append(str(error)))
        sign_in(shopping_page, consumer_url, buyer)
        expect(shopping_page.get_by_role("heading", name="Catalog", exact=True)).to_be_visible()
        shopping_page.screenshot(path=directory / "shopping.png", full_page=False, animations="disabled")
        compare_products(shopping_page)
        checkout(shopping_page)
        shopper_aftercare(shopping_page, api, buyer, merchant)
        shopper_preferences_alert(shopping_page)
        sign_in(merchant_page, merchant_url, merchant)
        expect(merchant_page.get_by_role("heading", name="Overview", exact=True)).to_be_visible()
        expect(merchant_page.get_by_text("Store performance")).to_be_visible()
        merchant_page.screenshot(path=directory / "merchant.png", full_page=False, animations="disabled")
        merchant_restock(merchant_page)
        row = require(api.get("/retail/catalog/AR-1002", headers=token_headers(buyer)))
        assert row["in_stock"]
        nav = shopping_page.get_by_role("navigation")
        nav.get_by_role("button", name="Catalog", exact=True).click()
        nav.get_by_role("button", name="Notifications", exact=True).click()
        expect(shopping_page.get_by_text("AR-1002 met your alert condition.")).to_be_visible()
        shopping_page.get_by_role("button", name="Cancel alert").click()
        expect(shopping_page.get_by_role("button", name="Cancel alert")).to_have_count(0)
        merchant_catalog_changes(merchant_page, api, buyer, merchant)
        merchant_incident(merchant_page)
        merchant_page.get_by_role("button", name="Agent Lab").click()
        merchant_page.get_by_role("button", name="Load trace").click()
        expect(merchant_page.get_by_text("proposal applied", exact=False).first).to_be_visible()
        with_model = os.environ.get("CARTREMEDY_BROWSER_SKIP_MODEL") != "1"
        if with_model:
            merchant_model_and_replay(merchant_page)
            shopper_image_assistant(shopping_page, Path(state))
        merchant_page.screenshot(path=directory / "lab.png", full_page=False, animations="disabled")
        assert not issues, issues
        print(json.dumps({"browsers": ["shopping", "merchant", "lab"], "checkout": "confirmed",
                          "stock_visible_in_both_roles": True, "aftercare": "refunded", "preference_and_alert": "created_then_deleted",
                          "incident": "reviewed_and_resolved", "listing_price_promo_campaign": "passed",
                          "sql_vision_replay": "passed" if with_model else "not_run", "page_errors": issues}), flush=True)


if __name__ == "__main__":
    main()


def exchange_journey(shop, ops, api, buyer, merchant, record, *, expired_only=False, cancel_only=False):
    """New two-line purchase, actual exchange and an explicit shortage fallback."""
    headers = token_headers(buyer)
    operator = fixture_headers(api, merchant)
    sku, other = "AR-1008-12LB", "AR-1008-15LB"

    def stock():
        return require(api.get("/merchant/listings", params={"sku": other},
                               headers=token_headers(merchant)))["listing"]["stock"]

    def purchase(lines, *, deliver=True):
        for product in lines:
            revision = require(api.get("/retail/cart", headers=headers))["revision"]
            require(api.put("/retail/cart/" + product, headers=headers | {"Idempotency-Key": secrets.token_hex(16)},
                            json={"expected_revision": revision, "quantity": 1}))
        shop.reload()
        sign_in(shop, shop.url, buyer)
        shop.get_by_role("button", name="Cart", exact=True).click()
        shop.get_by_label("Maximum total", exact=False).fill("300.00")
        shop.get_by_role("button", name="Review demo checkout").click()
        shop.get_by_role("button", name="Approve proposal").click()
        expect(shop.get_by_text("Applied · Receipt")).to_be_visible(timeout=15000)
        order = next(row for row in require(api.get("/retail/orders", headers=headers))
                     if row["order_id"].startswith("CR-") and row["status"] == "processing")
        oid = order["order_id"]
        ops.get_by_role("button", name="Orders", exact=True).click()
        ops.get_by_label("Order status").select_option("processing")
        ops.get_by_role("button", name=oid, exact=True).click()
        expect(ops.get_by_label("Order facts")).to_contain_text(sku)
        ops.get_by_role("button", name="Overview", exact=True).click()
        if deliver:
            require(api.post(f"/merchant/fixtures/orders/{oid}/delivery", headers=operator))
        shop.get_by_role("button", name="Orders", exact=True).click()
        shop.get_by_role("button", name=oid, exact=True).click()
        shop.locator("select[name=item]").select_option(sku)
        return oid

    if cancel_only:
        merchant_headers = token_headers(merchant)

        def original_stock():
            return require(api.get("/merchant/listings", params={"sku": sku},
                                   headers=merchant_headers))["listing"]["stock"]

        before = original_stock()
        oid = purchase([sku], deliver=False)
        assert original_stock() == before - 1
        shop.locator("select[name=action]").select_option("cancel")
        with shop.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/proposals")) as staged:
            shop.get_by_role("button", name="Review after-sales action").click()
        assert staged.value.status == 201
        draft = staged.value.json()
        expect(shop.get_by_text("cancel · Order " + oid, exact=False)).to_be_visible()
        shop.get_by_role("button", name="Approve proposal").click()
        expect(shop.get_by_text("Applied · Receipt")).to_be_visible(timeout=15000)
        pid = draft["proposal_id"]
        effect = require(api.get(f"/proposals/{pid}/application", headers=headers))
        order = require(api.get("/retail/orders/" + oid, headers=headers))
        line = order["items"][0]
        assert order["status"] == "cancelled" and line["product_id"] == sku
        disposition = line["aftercare"]
        assert disposition["action"] == "cancel" and disposition["quantity"] == 1
        assert disposition["amount_cents"] == round(line["price"] * 100)
        assert disposition["replacement_id"] is None and original_stock() == before
        replay = require(api.post(f"/proposals/{pid}/approve", headers=headers | {"Prefer": "respond-async"},
                                  json={"digest": draft["digest"]}))
        assert replay["receipt_id"] == effect["receipt_id"]
        expect(shop.get_by_text("Already processed · cancel")).to_be_visible()
        expect(shop.get_by_role("button", name="Review after-sales action")).to_be_disabled()
        sid = shop.get_by_role("combobox", name="Conversation", exact=True).input_value()
        duplicate = api.post(f"/sessions/{sid}/proposals",
                             headers=headers | {"Idempotency-Key": secrets.token_hex(16)},
                             json={"tool": "aftercare", "arguments": {"order_id": oid,
                                   "product_id": sku, "action": "cancel"}})
        assert duplicate.status_code == 409 and duplicate.json()["detail"] == "already_processed"
        assert require(api.get("/retail/orders/" + oid, headers=headers)) == order
        assert original_stock() == before
        record("order_cancelled_once", order=oid, proposal=pid, receipt=effect["receipt_id"],
               sku=sku, cents=disposition["amount_cents"], stock=before, duplicate=409)
        return

    if expired_only:
        oid = purchase([sku])
        # Alter only the delivery fact of the order created by this isolated probe.
        subprocess.run([str(ROOT / ".venv/bin/python"),
                        "-c", """
import json, os, sys
from datetime import date, timedelta
from cartremedy.storage.postgres import PostgresStorage
storage = PostgresStorage(os.environ["CARTREMEDY_DATABASE_URL"])
with storage.connection(write=True) as conn:
    assert conn.execute("SELECT current_database() AS name").fetchone()["name"].startswith("cr_last_unit_")
    changed = conn.execute("UPDATE retail_state SET body=? WHERE kind='fulfillment' AND id=?",
                           (json.dumps({"delivered_at": (date.today() - timedelta(days=31)).isoformat()}), sys.argv[1]))
    assert changed.rowcount == 1
""", oid], check=True)
        shop.reload()
        sign_in(shop, shop.url, buyer)
        shop.get_by_role("button", name="Orders", exact=True).click()
        shop.get_by_role("button", name=oid, exact=True).click()
        expect(shop.get_by_text("This item is outside the after-sales policy window.", exact=True)).to_be_visible()
        options = require(api.get(f"/retail/orders/{oid}/aftercare-options", headers=headers,
                                  params={"product_id": sku}))
        source = options["policy_source"]
        assert source["source"] == "retail:policy:returns" and source["version"] == options["policy_version"]
        expect(shop.get_by_text(source["source"], exact=True)).to_be_visible()

        for action in ("return", "refund", "exchange"):
            expect(shop.locator(f"select[name=action] option[value={action}]")).to_be_disabled()
        expect(shop.get_by_role("button", name="Review after-sales action")).to_be_disabled()
        expect(shop.get_by_role("button", name="Approve proposal")).to_have_count(0)
        order = require(api.get("/retail/orders/" + oid, headers=headers))
        assert order["status"] == "delivered" and order["items"][0]["aftercare"] is None
        record("aftercare_window_closed", order=oid, days=31, line_effect=None)
        subprocess.run([str(ROOT / ".venv/bin/python"), "-c", """
import os, sys
from cartremedy.storage.postgres import PostgresStorage
storage = PostgresStorage(os.environ["CARTREMEDY_DATABASE_URL"])
with storage.connection(write=True) as conn:
    assert conn.execute("SELECT current_database() AS name").fetchone()["name"].startswith("cr_last_unit_")
    changed = conn.execute("DELETE FROM retail_state WHERE kind='fulfillment' AND id=?", (sys.argv[1],))
    assert changed.rowcount == 1
""", oid], check=True)
        shop.reload()
        sign_in(shop, shop.url, buyer)
        shop.get_by_role("button", name="Orders", exact=True).click()
        shop.get_by_role("button", name=oid, exact=True).click()
        expect(shop.get_by_text("The delivery date is unverified.", exact=False)).to_be_visible()
        expect(shop.get_by_role("button", name="Review after-sales action")).to_be_disabled()
        record("order_policy_source", order=oid, policy=source, delivery="unverified")

        return

    for shortage in (False, True):
        if shortage:
            oid = purchase([sku])
            shop.locator("select[name=action]").select_option("exchange")
            shop.get_by_label("Replacement option").select_option(other)
            shop.get_by_label("Item is in original condition").check()
            with shop.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/proposals")) as staged:
                shop.get_by_role("button", name="Review after-sales action").click()
            assert staged.value.status == 201
            old = staged.value.json()
            expect(shop.get_by_text("exchange · Order " + oid, exact=False)).to_be_visible()
            require(api.post("/merchant/incidents", headers=operator,
                             json={"product_id": other, "remaining": 0}), 201)
            shop.get_by_role("button", name="Approve proposal").click()
            expect(shop.get_by_text("Business data changed. Review a fresh proposal.")).to_be_visible(timeout=15000)
            effect = require(api.get(f"/proposals/{old['proposal_id']}/application", headers=headers))
            assert effect["status"] == "failed" and effect["error"] == "stale_state"
            assert not effect.get("receipt_id")
            unchanged = require(api.get("/retail/orders/" + oid, headers=headers))
            assert unchanged["status"] == "delivered" and not unchanged["items"][0]["aftercare"]
            record("stale_exchange", order=oid, proposal=old["proposal_id"], result=effect, stock=stock())
        else:
            oid = purchase([sku, "AR-1304"])
        before = stock()
        shop.locator("select[name=action]").select_option("exchange")
        shop.get_by_label("Replacement option").select_option(other)
        review = shop.get_by_role("button", name="Review after-sales action")
        expect(review).to_be_disabled()
        shop.get_by_label("Item is in original condition").check()
        if shortage:
            expect(review).to_be_disabled()
            shop.get_by_label("Refund if exchange is unavailable").check()
        review.click()
        expected = "refund" if shortage else "exchange"
        expect(shop.get_by_text(expected + " · Order " + oid, exact=False)).to_be_visible()
        shop.get_by_role("button", name="Approve proposal").click()
        expect(shop.get_by_text("Applied · Receipt")).to_be_visible(timeout=15000)
        result = require(api.get("/retail/orders/" + oid, headers=headers))
        line = next(item for item in result["items"] if item["product_id"] == sku)
        applied = line["aftercare"]
        assert applied["action"] == expected and applied["quantity"] == 1
        assert applied["amount_cents"] == round(line["price"] * 100)
        assert applied["replacement_id"] == (None if shortage else other)
        assert stock() == before - (0 if shortage else 1)
        if not shortage:
            shop.locator("select[name=item]").select_option("AR-1304")
            expect(shop.locator("select[name=action] option[value=refund]")).to_be_enabled()
            assert not next(item for item in result["items"] if item["product_id"] == "AR-1304")["aftercare"]
        record("aftercare_line", order=oid, action=expected, cents=applied["amount_cents"],
               stock_before=before, stock_after=stock())
