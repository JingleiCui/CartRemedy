"""Exercise checkout, refund and cross-role pricing in Chrome against isolated PG."""

import json
import os
import sys
import time
from contextlib import ExitStack
from pathlib import Path

import httpx
from playwright.sync_api import expect, sync_playwright
from browser import web, sign_in, checkout, compare_products, shopper_aftercare, fixture_headers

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
    if "--keyboard" in sys.argv:
        sign_in(ops, merchant_url, merchant)

        def open_with_keyboard(page, label):
            button = page.get_by_role("navigation", name="Workspace").get_by_role("button", name=label, exact=True)
            expect(button).to_be_visible()
            for _ in range(35):
                if button.evaluate("node => node === document.activeElement"):
                    break
                page.keyboard.press("Tab")
            else:
                raise AssertionError(f"Workspace tab {label} was unreachable by keyboard")
            assert button.evaluate(
                "node => node.matches(':focus-visible') && getComputedStyle(node).outlineStyle !== 'none'"
            )
            page.keyboard.press("Enter")
            expect(button).to_have_attribute("aria-current", "page")
            expect(page.get_by_role("heading", name=label, exact=True)).to_be_visible()

        workspaces = [(shop, ("Cart", "Catalog")), (ops, ("Listings", "Operations"))]
        for width, height in ((1440, 900), (1280, 800)):
            for page, labels in workspaces:
                page.set_viewport_size({"width": width, "height": height})
                for label in labels:
                    open_with_keyboard(page, label)
                    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                    page.screenshot(path=logs / f"{width}-{label.lower()}-keyboard.png")
            assert not errors, errors
            record("keyboard_workspaces", viewport={"width": width, "height": height}, shopper=workspaces[0][1],
                   merchant=workspaces[1][1], page_errors=errors)
        sys.exit(0)
    if "--native-read" in sys.argv:
        sign_in(ops, merchant_url, merchant)
        from collections import defaultdict
        import subprocess
        failures = []
        for page, token, prompt, tab in [
            (shop, buyer, "What is the current price of AR-1301? Just look up the price. Do not change my cart.", "Orders"),
            (ops, merchant, "Report total stock and stock for every category, sorted by stock descending. Read only.", "Listings"),
        ]:
            if "--merchant-only" in sys.argv and token == buyer:
                continue
            headers = {"Authorization": "Bearer " + token}
            raw = []
            page.on("request", lambda request: raw.append(request.url) if "/lab/traces" in request.url else None)
            with page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/turns")) as accepted:
                page.get_by_label("What would you like to do?").fill(prompt)
                page.get_by_role("button", name="Send to assistant").click()
            assert accepted.value.status == 202
            task_id = accepted.value.json()["task"]["id"]
            record("native_accepted", task=task_id, prompt=prompt)
            for _ in range(600):
                task = api.get(f"/tasks/{task_id}/view", headers=headers).raise_for_status().json()
                if task["phase"] not in ("queued", "running"):
                    break
                page.wait_for_timeout(1000)
            trace = api.get("/lab/traces/" + task_id, headers=fixture_headers(api, token)).raise_for_status().json()
            calls = [e["payload"].get("name") for e in trace if e["type"] == "tool_call"]
            answer = task["answer"]
            if token == buyer:
                price = api.get("/retail/catalog/AR-1301", headers=headers).json()["price"]
                verified = f"${price:g}" in answer and "get_product" in calls
            else:
                category = defaultdict(int)
                for row in api.get("/merchant/listings", headers=headers).json()["listings"]:
                    category[row["category"]] += row["stock"]
                check = subprocess.run([".venv/bin/python", "-c",
                    "import json,sys; from cartremedy.verification import analytics_answer_matches; "
                    "a,c=json.load(sys.stdin);sys.exit(not analytics_answer_matches(a,expected_total=sum(c.values()),expected_categories=c))"],
                    input=json.dumps([answer, category]), text=True)
                verified = check.returncode == 0 and "analyze_sales" in calls
            record("native_read", task=task_id, answer=answer, status=task["status"], calls=calls, verified=verified,
                   facts=price if token == buyer else dict(category), error=task["error_code"])
            if not verified or task["status"] != "succeeded":
                failures.append(task_id)
            page.reload()
            sign_in(page, shopper_url if token == buyer else merchant_url, token)
            page.get_by_role("button", name=prompt[:48], exact=True).click()
            expect(page.get_by_label("Selected task")).to_contain_text(prompt)
            if answer:
                expect(page.locator(".cr-answer")).to_have_text(answer)
            page.get_by_role("navigation").get_by_role("button", name=tab, exact=True).click()
            expect(page.get_by_label("Selected task")).to_contain_text(prompt)
            assert not raw, raw
            record("native_restored", task=task_id, raw_requests=len(raw))
        assert not errors and not failures, (errors, failures)
        sys.exit(0)
    if "--analysis-drilldown" in sys.argv:
        sign_in(ops, merchant_url, merchant)
        headers = {"Authorization": "Bearer " + merchant}
        requests = []
        ops.on("request", lambda req: requests.append(req.url))
        products = api.get("/merchant/listings", headers=headers).raise_for_status().json()["listings"]
        stock = next(item["stock"] for item in products if item["listing_id"] == "AR-1301")
        with ops.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/turns")) as submitted:
            ops.get_by_label("What would you like to do?").fill("Use the read-only sales analysis tool to show listing AR-1301.")
            ops.get_by_role("button", name="Send to assistant").click()
        assert submitted.value.status == 202
        tid = submitted.value.json()["task"]["id"]
        tables = ops.get_by_role("table")
        expect(tables).to_have_count(2, timeout=15000)
        expect(tables.first.get_by_role("row").filter(has_text="AR-1301")).to_contain_text(str(stock))
        expect(tables.nth(1).get_by_role("button")).to_have_count(0)
        tables.first.get_by_role("button", name="AR-1301", exact=True).click()
        expect(ops.get_by_label("Filter listings")).to_have_value("AR-1301")
        expect(ops.get_by_role("row").filter(has_text="AR-1301")).to_contain_text(str(stock))
        result = api.get(f"/tasks/{tid}/view", headers=headers).raise_for_status().json()
        assert not result["proposals"] and result["status"] != "succeeded"
        assert api.get("/merchant/listings", headers=headers).json()["listings"] == products
        assert sum("/turns" in path for path in requests) <= 2
        assert not any("/lab/traces" in path for path in requests) and not errors
        record("analysis_drilldown", task=tid, stock=stock, sku="AR-1301", status=result["status"], tables=2)
        sys.exit(0)
    if "--reviews" in sys.argv:
        sign_in(ops, merchant_url, merchant)
        headers = {"Authorization": "Bearer " + merchant}
        sid = ops.get_by_role("combobox", name="Conversation", exact=True).input_value()
        keys = ["AR-1301", "AR-1304"]
        def stocks():
            rows = api.get("/merchant/listings", headers=headers).raise_for_status().json()["listings"]
            return [next(row["stock"] for row in rows if row["listing_id"] == key) for key in keys]
        before = stocks()
        ids = []
        for sku in keys:
            staged = api.post(f"/sessions/{sid}/proposals", headers=headers | {"Idempotency-Key": "review-" + sku},
                              json={"tool": "manage_inventory", "arguments": {"items": [
                                  {"listing_id": sku, "quantity": 2, "action": "restock"}]}}).raise_for_status().json()
            ids.append(staged["proposal_id"])
        ops.reload()
        sign_in(ops, merchant_url, merchant)
        expect(ops.get_by_role("button", name="Awaiting review", exact=True)).to_be_visible()
        cards = ops.get_by_label("Approval card", exact=True)
        expect(cards).to_have_count(2)
        # Keep the first real approval response in flight while acting on the second card.
        held = []
        approval_url = f"**/proposals/{ids[1]}/approve"
        def defer_approval(route):
            if route.request.method != "POST":
                route.continue_()
                return
            response = route.fetch()
            assert response.status == 202
            held.append((route, response))

        ops.route(approval_url, defer_approval)
        first = cards.filter(has_text=keys[1]).get_by_role("button", name="Approve proposal")
        first.click()
        expect(first).to_be_disabled()
        with ops.expect_response(lambda response: response.request.method == "POST"
                                 and response.url.endswith(f"/proposals/{ids[0]}/reject")) as rejected:
            cards.filter(has_text=keys[0]).get_by_role("button", name="Reject proposal").click()
        assert rejected.value.status == 200 and len(held) == 1
        route, response = held[0]
        route.fulfill(response=response)
        ops.unroute(approval_url, defer_approval)
        expect(ops.get_by_text("Applied · Receipt")).to_be_visible(timeout=15000)
        ops.get_by_role("button", name="Review history", exact=True).click()
        expect(cards.filter(has_text=keys[0])).to_contain_text("rejected")
        expect(cards.filter(has_text=keys[1])).to_contain_text("applied")
        expect(ops.get_by_role("button", name="Approve proposal")).to_have_count(0)
        assert stocks() == [before[0], before[1] + 2]
        applied_card = cards.filter(has_text=keys[1])
        lines = applied_card.get_by_label("Receipt lines")
        expect(lines).to_contain_text("applied")
        expect(lines).to_contain_text(str(before[1] + 2))
        lines.get_by_role("button", name="View listing " + keys[1]).click()
        expect(ops.get_by_label("Filter listings")).to_have_value(keys[1])
        expect(ops.get_by_role("row").filter(has_text=keys[1])).to_contain_text(str(before[1] + 2))

        assert not errors, errors
        record("two_decisions", ids=ids, before=before, after=stocks(), rejection_completed_during_held_approval=True)
        sys.exit(0)
    if {"--exchange", "--aftercare-expired", "--aftercare-cancel"}.intersection(sys.argv):
        from browser import exchange_journey
        sign_in(ops, merchant_url, merchant)
        exchange_journey(shop, ops, api, buyer, merchant, record, expired_only="--aftercare-expired" in sys.argv,
                         cancel_only="--aftercare-cancel" in sys.argv)
        assert not errors
        sys.exit(0)
    if "--consumer" in sys.argv:
        sign_in(ops, merchant_url, merchant)
        search = shop.get_by_label("Find by name or SKU")
        for sku in ("AR-1301", "AR-1304", "AR-1106"):
            search.fill(sku)
            shop.locator(".cr-product").get_by_role("button", name="Compare", exact=True).click()
        search.fill("AR-1002")
        expect(shop.locator(".cr-product").get_by_role("button", name="Compare", exact=True)).to_be_disabled()
        expect(shop.locator(".cr-product").get_by_role("button", name="Add to cart", exact=True)).to_be_disabled()
        expect(shop.get_by_role("button", name="Remove from comparison")).to_have_count(3)
        record("three_selected_fourth_denied")
        shop.get_by_role("button", name="Remove from comparison").last.click()
        search.fill("AR-1008")
        parent = shop.locator(".cr-product").filter(has_text="AR-1008")
        parent.get_by_role("button", name="Choose options").click()
        failures = []
        if parent.get_by_role("button", name="Compare", exact=True).is_enabled():
            failures.append("parent selectable")
        if not shop.get_by_role("button", name="Refresh comparison").count():
            failures.append("missing comparison refresh")
        if not failures:
            shop.get_by_role("button", name="Compare AR-1008-12LB", exact=True).click()
            ops.get_by_role("button", name="Operations", exact=True).click()
            ops.get_by_label("Operation", exact=True).select_option("manage_pricing")
            ops.get_by_label("Select product").select_option("AR-1301")
            ops.get_by_label("New price (USD)").fill("43.00")
            ops.get_by_role("button", name="Review change").click()
            ops.get_by_role("button", name="Approve proposal").click()
            expect(ops.get_by_text("Applied · Receipt")).to_be_visible(timeout=15000)
            shop.get_by_role("button", name="Refresh comparison").click()
            expect(shop.get_by_label("Comparing AR-1301")).to_contain_text("$43.00")
            expect(shop.get_by_label("Comparing AR-1008-12LB")).to_be_visible()
            record("variant_and_price_refresh", sku="AR-1301", price=43)
        search.fill("AR-1304")
        shop.locator(".cr-product").get_by_role("button", name="Add to cart").click()
        expect(shop.get_by_text("Cart updated")).to_be_visible()
        shop.get_by_role("button", name="Cart", exact=True).click()
        expect(shop.get_by_text("Subtotal $29.00")).to_be_visible()
        cap = shop.get_by_label("Maximum total", exact=False)
        if cap.input_value():
            failures.append("implicit budget")
        for amount in ("1e2", "-1", "10.001"):
            cap.fill(amount)
            if shop.get_by_role("button", name="Review demo checkout").is_enabled():
                failures.append("invalid budget accepted: " + amount)
        shop.get_by_role("button", name="Orders", exact=True).click()
        orders = api.get("/retail/orders", headers={"Authorization": "Bearer " + buyer}).json()
        order = next(item for item in orders if item["order_id"].startswith("CR-"))
        shop.get_by_role("button", name=order["order_id"], exact=True).click()
        if not failures:
            expect(shop.get_by_text("Already processed", exact=False).first).to_be_visible()
        if not shop.get_by_text("Already processed", exact=False).count():
            failures.append("processed line has no reason")
        if shop.get_by_role("button", name="Review after-sales action").is_enabled():
            failures.append("processed line still actionable")
        assert not failures, failures
        assert not errors, errors
        record("explicit_budget_and_processed_line")
        sys.exit(0)
    if "--merchant-records" in sys.argv:
        sign_in(ops, merchant_url, merchant)
        headers = {"Authorization": "Bearer " + merchant}
        def drafts():
            return api.get("/merchant/campaign-drafts", headers=headers).raise_for_status().json()
        original = drafts()[0]
        order = next(item for item in api.get("/retail/orders", headers={"Authorization": "Bearer " + buyer}).json()
                     if item["order_id"].startswith("CR-"))
        if "--draft-only" not in sys.argv:
            expect(ops.get_by_role("button", name="Orders", exact=True)).to_be_visible()
            ops.get_by_role("button", name="Orders", exact=True).click()
            ops.get_by_label("Order status").select_option(order["status"])
            ops.get_by_role("button", name=order["order_id"], exact=True).click()
            panel = ops.get_by_label("Order facts")
            expect(panel).to_contain_text(order["items"][0]["product_id"])
            expect(panel).to_contain_text("refund")
            expect(panel).to_contain_text("Read only")
            record("merchant_order", order=order["order_id"], status=order["status"])
        ops.get_by_role("button", name="Operations", exact=True).click()
        ops.get_by_label("Operation", exact=True).select_option("draft_campaign")
        ops.get_by_role("button", name="Copy draft " + original["id"], exact=True).click(timeout=3000)
        expect(ops.get_by_role("textbox", name="Copy", exact=True)).to_have_value(original["draft"]["copy_text"])
        updated = "Revised local draft for the selected pair."
        ops.get_by_role("textbox", name="Copy", exact=True).fill(updated)
        ops.get_by_role("button", name="Review change").click()
        expect(ops.get_by_role("button", name="Approve proposal")).to_be_visible()
        assert drafts() == [original]
        ops.get_by_role("button", name="Approve proposal").click()
        expect(ops.get_by_text("Applied · Receipt")).to_be_visible(timeout=15000)
        ops.reload()
        sign_in(ops, merchant_url, merchant)
        ops.get_by_role("button", name="Operations", exact=True).click()
        ops.get_by_label("Operation", exact=True).select_option("draft_campaign")
        expect(ops.get_by_text(updated, exact=True)).to_be_visible()
        final = drafts()
        assert len(final) == 2 and original in final
        other = next(row for row in final if row["id"] != original["id"])
        assert [p["sku"] for p in other["draft"]["products"]] == [p["sku"] for p in original["draft"]["products"]]
        assert other["draft"]["copy_text"] == updated
        for product in other["draft"]["products"]:
            live = api.get("/retail/catalog/" + product["sku"], headers={"Authorization": "Bearer " + buyer}).json()
            assert product["price"] == live["price"] and product["title"] == live["title"]
        assert not errors
        record("draft_copy", old=original["id"], new=other["id"])
        sys.exit(0)
    if "--running-offline" in sys.argv:
        headers = {"Authorization": "Bearer " + buyer}
        sid = shop.get_by_role("combobox", name="Conversation", exact=True).input_value()
        prompt = "What is the current price of AR-1301?"
        with shop.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/turns")) as response:
            shop.get_by_label("What would you like to do?").fill(prompt)
            shop.get_by_role("button", name="Send to assistant").click()
        assert response.value.status == 202
        tid = response.value.json()["task"]["id"]
        expect(shop.get_by_text("Running", exact=True)).to_be_visible(timeout=15000)
        start = time.monotonic()
        nav = shop.get_by_role("navigation", name="Workspace")
        nav.get_by_role("button", name="Orders", exact=True).click()
        shop.context.set_offline(True)
        try:
            expect(shop.get_by_text("Connection lost.", exact=False)).to_be_visible()
            shop.wait_for_timeout(125000)
            expect(shop.get_by_text("Running", exact=True)).to_be_visible()
        finally:
            shop.context.set_offline(False)
        expect(shop.get_by_text("Connection lost.", exact=False)).to_have_count(0, timeout=15000)
        snapshot = api.get(f"/tasks/{tid}/view", headers=headers).raise_for_status().json()
        assert snapshot["phase"] == "running"
        shop.get_by_role("button", name="Stop", exact=True).click()
        expect(shop.get_by_label("Selected task")).to_contain_text("cancelled")
        snapshot = api.get(f"/tasks/{tid}/view", headers=headers).raise_for_status().json()
        assert snapshot["status"] == "cancelled" and not snapshot["proposals"]
        assert len(api.get(f"/sessions/{sid}/tasks", headers=headers).json()["tasks"]) == 1
        assert not errors, errors
        record("running_offline_cancelled", task=tid, seconds=time.monotonic()-start,
               effects=0, model="deterministic delayed provider")
        sys.exit(0)
    if "--task-offline" in sys.argv:
        headers = {"Authorization": "Bearer " + buyer}
        sid = shop.get_by_role("combobox", name="Conversation", exact=True).input_value()
        ready_stream = []
        shop.on("response", lambda r: ready_stream.append(r) if "/events?follow=true" in r.url else None)
        with shop.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/turns")) as result:
            shop.get_by_label("What would you like to do?").fill("Find a reading lamp while I browse")
            shop.get_by_role("button", name="Send to assistant").click()
        assert result.value.status == 202
        task = result.value.json()["task"]["id"]
        expect(shop.get_by_text("Queued", exact=True)).to_be_visible()
        nav = shop.get_by_role("navigation", name="Workspace")
        nav.get_by_role("button", name="Orders", exact=True).click()
        shop.context.set_offline(True)
        try:
            expect(shop.get_by_text("Connection lost.", exact=False)).to_be_visible(timeout=8000)
            expect(shop.get_by_text("Queued", exact=True)).to_be_visible()
            api.post(f"/tasks/{task}/cancel", headers=headers).raise_for_status()
            expect(shop.get_by_text("Queued", exact=True)).to_be_visible()
        finally:
            shop.context.set_offline(False)
        expect(shop.get_by_label("Selected task")).to_contain_text("cancelled", timeout=15000)
        expect(shop.get_by_text("Queued", exact=True)).to_have_count(0)
        expect(shop.get_by_text("Connection lost.", exact=False)).to_have_count(0)
        assert ready_stream and not errors
        assert len(api.get(f"/sessions/{sid}/tasks", headers=headers).json()["tasks"]) == 1
        record("offline_task_recovered", task=task, before="queued", after="cancelled")
        sys.exit(0)
    if "--turn-capacity" in sys.argv:
        headers = {"Authorization": "Bearer " + buyer, "Prefer": "respond-async"}
        sid = shop.get_by_role("combobox", name="Conversation", exact=True).input_value()
        task_ids = []
        for index in range(4):
            accepted = api.post(f"/sessions/{sid}/turns",
                                headers=headers | {"Idempotency-Key": f"capacity-{index}"},
                                json={"text": f"Find a reading lamp for room {index}"})
            assert accepted.status_code == 202, accepted.text
            task_ids.append(accepted.json()["task"]["id"])

        def submit():
            with shop.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/turns")) as result:
                shop.get_by_role("button", name="Send to assistant").click()
            return result.value

        shop.get_by_label("What would you like to do?").fill("Find a blue reading lamp")
        rejected = submit()
        assert rejected.status == 429 and rejected.headers["retry-after"] == "2"
        key = rejected.request.headers["idempotency-key"]
        assert len(api.get(f"/sessions/{sid}/tasks", headers=headers).json()["tasks"]) == 4
        expect(shop.get_by_role("alert").filter(has_text="Try again in 2 seconds")).to_be_visible()
        api.post(f"/tasks/{task_ids[0]}/cancel", headers=headers).raise_for_status()
        shop.wait_for_timeout(2100)
        accepted = submit()
        assert accepted.status == 202 and accepted.request.headers["idempotency-key"] == key
        tasks = api.get(f"/sessions/{sid}/tasks", headers=headers).json()["tasks"]
        assert len(tasks) == 5 and len({task["task_id"] for task in tasks}) == 5
        assert not errors, errors
        record("turn_capacity_retry", rejected=429, retry_after=2, accepted=202,
               reused_key=True, cancelled=task_ids[0], accepted_task=accepted.json()["task"]["id"])
        sys.exit(0)
    if "--text-boundary" in sys.argv:
        import base64

        ready = api.get("/health/ready").json()["checks"]
        expect(shop.get_by_label("Add product photo")).to_have_count(0)
        expect(shop.get_by_text("describe items in text", exact=False)).to_be_visible()
        headers = {"Authorization": "Bearer " + buyer, "Prefer": "respond-async"}
        sid = shop.get_by_role("combobox", name="Conversation", exact=True).input_value()
        image = base64.b64encode(b"\x89PNG\r\n\x1a\n" + bytes(16)).decode()
        denied = api.post(f"/sessions/{sid}/turns", headers=headers, json={"text": "Find this", "image": image})
        assert ready["vision"] is False and denied.status_code == 422
        assert "does not support image input" in denied.text
        malformed = api.post(f"/sessions/{sid}/turns", headers=headers,
                             json={"text": "Find this", "image": "not-valid-base64"})
        assert malformed.status_code == 422 and "Invalid image encoding" in malformed.text
        assert api.get(f"/sessions/{sid}/tasks", headers=headers).json()["tasks"] == []
        with shop.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/turns")) as accepted:
            shop.get_by_label("What would you like to do?").fill("Find a reading lamp")
            shop.get_by_role("button", name="Send to assistant").click()
        assert accepted.value.status == 202 and accepted.value.request.post_data_json["image"] is None
        expect(shop.get_by_text("Queued", exact=True)).to_be_visible()
        assert not errors, errors
        record("text_boundary", profile=ready["profile_id"], denied=denied.status_code, malformed=malformed.status_code, text=accepted.value.status)
        sys.exit(0)
    if "--budget-recommendation" in sys.argv:
        headers = {"Authorization": "Bearer " + buyer}
        trace_headers = fixture_headers(api, buyer)
        api.get("/lab/traces", headers=trace_headers, params={"limit": 1}).raise_for_status()
        shop.get_by_role("button", name="Preferences", exact=True).click()
        shop.get_by_label("Preference name").fill("preferred_brand")
        shop.get_by_label("Preference value").fill("ACME Select premium home accessories")
        shop.get_by_role("button", name="Save preference").click()
        expect(shop.get_by_text("preferred_brand: ACME Select premium home accessories", exact=True)).to_be_visible()
        before = api.get("/retail/cart", headers=headers).raise_for_status().json()
        prompt = "Recommend in-stock household products under $15 per item. List the exact SKU and current price for each. Do not change my cart."
        with shop.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/turns")) as response:
            shop.get_by_label("What would you like to do?").fill(prompt)
            shop.get_by_role("button", name="Send to assistant").click()
        assert response.value.status == 202
        task = response.value.json()["task"]["id"]
        for _ in range(120):
            detail = api.get(f"/tasks/{task}/view", headers=headers).raise_for_status().json()
            if detail["phase"] not in ("queued", "running"):
                break
            shop.wait_for_timeout(1000)
        trace = api.get(f"/lab/traces/{task}", headers=trace_headers).raise_for_status().json()
        import re
        skus = set(re.findall(r"\bAR-[A-Z0-9-]+\b", detail["answer"]))
        facts = {sku: api.get(f"/retail/catalog/{sku}", headers=headers).raise_for_status().json()
                 for sku in skus}
        calls = [event["payload"]["name"] for event in trace if event["type"] == "tool_call"]
        native = sum(event["type"] == "model_response" for event in trace)
        record("budget_recommendation", task=task, status=detail["status"], answer=detail["answer"],
               calls=calls, native_responses=native,
               facts={sku: {"price": item["price"], "in_stock": item["in_stock"]} for sku, item in facts.items()})
        assert native and any(tool in {"find_products", "recommend_products"} for tool in calls)
        assert detail["status"] == "succeeded" and facts
        assert all(item["price"] < 15 and item["in_stock"] for item in facts.values())
        assert api.get("/retail/cart", headers=headers).raise_for_status().json() == before
        assert not detail["proposals"] and not errors
        sys.exit(0)
    if "--preference-context" in sys.argv or "--preference-scope" in sys.argv:
        key, value = "colors", "navy-plum-swatch"
        headers = {"Authorization": "Bearer " + buyer}
        shop.get_by_role("button", name="Preferences", exact=True).click()
        shop.get_by_label("Preference name").fill(key)
        shop.get_by_label("Preference value").fill(value)
        shop.get_by_role("button", name="Save preference").click()
        expect(shop.get_by_text(f"{key}: {value}", exact=True)).to_be_visible()
        assert api.get("/retail/memory", headers=headers).raise_for_status().json()[key] == value
        assert key not in api.get("/retail/memory", headers={"Authorization": "Bearer " + merchant}).raise_for_status().json()

        def run_read(expected):
            with shop.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/turns")) as accepted:
                shop.get_by_label("What would you like to do?").fill("What is the current price of AR-1301? Just look up the price.")
                shop.get_by_role("button", name="Send to assistant").click()
            assert accepted.value.status == 202, accepted.value.text()
            task_id = accepted.value.json()["task"]["id"]
            for _ in range(120):
                detail = api.get(f"/tasks/{task_id}/view", headers=headers).raise_for_status().json()
                if detail["phase"] not in ("queued", "running"):
                    break
                shop.wait_for_timeout(1000)
            trace = api.get(f"/lab/traces/{task_id}", headers=fixture_headers(api, buyer)).raise_for_status().json()
            contexts = [event["payload"]["compiled_messages"] for event in trace if event["type"] == "context_compiled"]
            messages = json.dumps(contexts)
            native = [event for event in trace if event["type"] == "model_response"]
            verified = detail["status"] == "succeeded" and "$42" in detail["answer"]
            record("preference_context", task=task_id, expected=expected, present=value in messages,
                   compiled=len(contexts), native_responses=len(native), business_verified=verified)
            assert contexts and native and (value in messages) == expected
            assert verified, detail

        if "--preference-context" in sys.argv:
            run_read(True)
        shop.get_by_role("button", name="Delete", exact=True).click()
        expect(shop.get_by_text(f"{key}: {value}", exact=True)).to_have_count(0)
        assert key not in api.get("/retail/memory", headers=headers).raise_for_status().json()
        if "--preference-context" in sys.argv:
            run_read(False)
        else:
            shop.reload()
            sign_in(shop, shopper_url, buyer)
            shop.get_by_role("button", name="Preferences", exact=True).click()
            expect(shop.get_by_text(f"{key}: {value}", exact=True)).to_have_count(0)
            record("preference_scope_and_delete", role_isolated=True, persisted_after_reload=False)
        assert not errors, errors
        sys.exit(0)
    if "--last-unit" in sys.argv:
        other = os.environ["CARTREMEDY_SECOND_SHOPPER_TOKEN"]
        sign_in(ops, shopper_url, other)
        sku = "AR-1301"
        api.post("/merchant/incidents", headers=fixture_headers(api, merchant),
                 json={"product_id": sku, "remaining": 1}).raise_for_status()
        drafts = []
        for page, token in zip(pages, (buyer, other)):
            page.reload()
            sign_in(page, shopper_url, token)
            page.get_by_label("Find by name or SKU").fill(sku)
            page.locator(".cr-product").get_by_role("button", name="Add to cart").click()
            expect(page.get_by_text("Cart updated")).to_be_visible()
            page.get_by_role("button", name="Cart", exact=True).click()
            page.get_by_label("Maximum total", exact=False).fill("47.99")
            with page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/proposals")) as staged:
                page.get_by_role("button", name="Review demo checkout").click()
            assert staged.value.status == 201
            drafts.append(staged.value.json())
            expect(page.get_by_text("Total $47.99")).to_be_visible()
        # Both quotes have already been staged against the last unit.
        for page in pages:
            page.get_by_role("button", name="Approve proposal").click()
        results = []
        for token, draft in zip((buyer, other), drafts):
            headers = {"Authorization": "Bearer " + token}
            for _ in range(60):
                response = api.get(f"/proposals/{draft['proposal_id']}/application", headers=headers)
                if response.is_success and (effect := response.json())["status"] in ("applied", "failed"):
                    break
                time.sleep(.25)
            else:
                raise AssertionError("Application did not reach a terminal state")
            orders = [row for row in api.get("/retail/orders", headers=headers).raise_for_status().json()
                      if row["order_id"].startswith("CR-")]
            assert len(orders) == int(effect["status"] == "applied")
            assert bool(effect.get("receipt_id")) == bool(orders)
            if orders:
                assert orders[0]["total"] == 47.99
            else:
                assert effect["error"] == "stale_state"
            results.append({"proposal": draft["proposal_id"], "effect": effect["status"],
                            "receipt": effect.get("receipt_id"), "orders": [row["order_id"] for row in orders]})
        stock = api.get("/merchant/listings", params={"sku": sku}, headers={"Authorization": "Bearer " + merchant}
                        ).raise_for_status().json()["listing"]["stock"]
        assert stock == 0 and sorted(row["effect"] for row in results) == ["applied", "failed"]
        assert not errors, errors
        record("last_unit_checkout", stock=stock, results=results)
        sys.exit(0)
    if "--incident-stale" in sys.argv:
        sign_in(ops, merchant_url, merchant)
        headers = {"Authorization": "Bearer " + merchant}
        sku = "AR-1501"
        initial = api.post("/merchant/incidents", headers=fixture_headers(api, merchant),
                           json={"product_id": sku, "remaining": 0}).raise_for_status().json()
        buyer_headers = {"Authorization": "Bearer " + buyer}
        shop.reload()
        sign_in(shop, shopper_url, buyer)
        shop.get_by_label("Find by name or SKU").fill(sku)
        product = shop.locator(".cr-product").filter(has_text=sku)
        expect(product.get_by_role("button", name="Add to cart")).to_be_disabled()
        product.get_by_role("button", name="Set alert").click()
        expect(shop.get_by_label("Product", exact=True)).to_have_value(sku)
        shop.get_by_label("Alert condition").select_option("stock")
        shop.get_by_role("button", name="Create alert").click()
        expect(shop.get_by_role("button", name="Cancel alert")).to_be_visible()
        assert api.get("/retail/notifications", headers=buyer_headers).raise_for_status().json() == []
        path = f"/merchant/incidents/{initial['id']}"
        for _ in range(3):
            assert api.get(path, headers=headers).raise_for_status().json() == initial
        ops.get_by_role("button", name="Incidents", exact=True).click()
        line = ops.locator(".cr-line").filter(has_text=sku)
        expect(line).to_contain_text("Needs investigation")
        timestamp = api.get("/merchant/incidents", headers=headers).raise_for_status().json()[0]["created_at"]
        expect(line.locator("time")).to_have_attribute("datetime", timestamp)
        line.get_by_role("button", name="Investigate").click()
        expect(ops.get_by_text("0 in stock · 1 affected orders")).to_be_visible()
        session = api.post("/sessions", headers=headers, json={"profile": "full"}).raise_for_status().json()
        draft = api.post(f"/sessions/{session['id']}/proposals",
                         headers=headers | {"Idempotency-Key": "incident-intervening-restock"},
                         json={"tool": "manage_inventory", "arguments": {"items": [
                             {"listing_id": sku, "action": "restock", "quantity": 1}
                         ]}}).raise_for_status().json()
        ops.get_by_role("button", name="Awaiting review", exact=True).click()
        ops.get_by_role("button", name="Approve proposal").click()
        expect(ops.get_by_text("Applied · Receipt")).to_be_visible(timeout=15000)
        ops.get_by_role("button", name="Review restock").click()
        expect(ops.get_by_text("1 in stock · 0 affected orders")).to_be_visible()
        expect(ops.get_by_role("button", name="Review restock")).to_have_count(0)
        assert not api.get("/proposals/pending?status=actionable", headers=headers).json()["proposals"]
        current = api.get(path, headers=headers).raise_for_status().json()
        expect(line).to_contain_text("Stock available")
        assert current["stock"] == 1 and current["recommended_restock"] == 0
        assert current["object_version"] == initial["object_version"] + 1
        notices = []
        for _ in range(20):
            notices = api.get("/retail/notifications", headers=buyer_headers).raise_for_status().json()
            if notices:
                break
            shop.wait_for_timeout(250)
        assert len(notices) == 1 and notices[0]["product_id"] == sku and notices[0]["payload"]["in_stock"]
        shop.reload()
        sign_in(shop, shopper_url, buyer)
        shop.get_by_role("button", name="Notifications", exact=True).click()
        expect(shop.get_by_text(f"{sku} met your alert condition.")).to_have_count(1)
        shop.get_by_role("button", name="View product").click()
        expect(product.get_by_role("button", name="Add to cart")).to_be_enabled()
        assert api.get("/retail/notifications", headers=buyer_headers).raise_for_status().json() == notices
        assert not errors, errors
        record("incident_stock_alert", sku=sku, event=notices[0]["event_id"], notice=notices[0]["id"])
        record("incident_rechecked", old=initial, current=current, only_proposal=draft["proposal_id"])
        sys.exit(0)
    if "--review-terminal" in sys.argv:
        import subprocess
        headers = {"Authorization": "Bearer " + merchant}
        seeded = subprocess.check_output([".venv/bin/python", "-c", """
import json, os, sys
sys.path.insert(0, "tests")
from test_t23_6_projections_safety_sse import _seed_proposal
from cartremedy.runtime.state import Principal
from cartremedy.storage.postgres import PostgresStorage
storage = PostgresStorage(os.environ["CARTREMEDY_DATABASE_URL"])
actor = Principal(actor_id="demo-operator", tenant_id="acme-retail", role="merchant")
session = storage.create_session(actor, "full")
cases = {mode: _seed_proposal(storage, session.id, actor, mode=mode)["proposal_id"]
         for mode in ("expired", "unknown_approved")}
cases["history"] = [
    _seed_proposal(storage, session.id, actor, mode="rejected", idx=idx)["proposal_id"]
    for idx in range(60)
]
print(json.dumps(cases))
"""], text=True)
        cases = json.loads(seeded)
        sign_in(ops, merchant_url, merchant)
        cards = ops.get_by_label("Approval card", exact=True)
        sid = ops.get_by_role("combobox", name="Conversation", exact=True).input_value()
        active = api.post(f"/sessions/{sid}/proposals", headers=headers | {"Idempotency-Key": "history-live"},
                          json={"tool": "manage_inventory", "arguments": {"items": [
                              {"listing_id": "AR-1301", "action": "restock", "quantity": 1}
                          ]}}).raise_for_status().json()
        ops.get_by_role("button", name="Awaiting review", exact=True).click()
        expect(cards).to_have_count(1)
        expect(cards.filter(has_text="AR-1301").get_by_role("button", name="Approve proposal")).to_be_visible()
        ops.get_by_role("button", name="Needs attention", exact=True).click()
        expect(cards).to_contain_text("Reconciliation or manual review required")
        expect(cards.get_by_role("button", name="Approve proposal")).to_have_count(0)
        ops.get_by_role("button", name="Review history", exact=True).click()
        collected = []
        for index, count in enumerate((30, 30, 2)):
            expect(cards).to_have_count(count)
            expect(cards.get_by_role("button", name="Approve proposal")).to_have_count(0)
            collected.extend(cards.all_inner_texts())
            if index < 2:
                ops.get_by_role("button", name="Next page").click()
        assert len(set(collected)) == 62
        assert sum("expired" in card for card in collected) == 1
        history = api.get("/proposals/pending?status=history&limit=100", headers=headers).raise_for_status().json()
        expected = dict.fromkeys(cases["history"], "rejected")
        expected.update({cases["expired"]: "expired", cases["unknown_approved"]: "effect_unknown"})
        assert {row["proposal_id"]: row["status"] for row in history["proposals"]} == expected
        assert all(not row.get("receipt_ref") for row in history["proposals"])
        ops.get_by_role("button", name="Awaiting review", exact=True).click()
        expect(cards.filter(has_text="AR-1301").get_by_role("button", name="Approve proposal")).to_be_visible()
        assert not errors, errors
        record("review_terminal_projection", pages=[30, 30, 2], historical=len(collected),
               pending=active["proposal_id"], expired=cases["expired"], unknown=cases["unknown_approved"])
        sys.exit(0)
    if "--listing-stale" in sys.argv:
        sign_in(ops, merchant_url, merchant)
        headers = {"Authorization": "Bearer " + merchant}
        sku = "AR-1301"
        ops.get_by_role("button", name="Listings", exact=True).click()
        ops.get_by_label("Filter listings").fill(sku)
        ops.get_by_role("checkbox", name="Select " + sku, exact=True).check()
        ops.get_by_role("button", name="Operations", exact=True).click()
        ops.get_by_label("Operation", exact=True).select_option("update_listing")
        expect(ops.get_by_label("Select product")).to_have_value(sku)
        ops.get_by_label("Copy").fill("   ")
        with ops.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/proposals")) as denied:
            ops.get_by_role("button", name="Review change").click()
        assert denied.value.status == 409
        expect(ops.get_by_role("button", name="Approve proposal")).to_have_count(0)
        record("blank_listing_rejected", status=denied.value.status)
        ops.get_by_label("Copy").fill("Old proposal description")
        with ops.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/proposals")) as staged:
            ops.get_by_role("button", name="Review change").click()
        old = staged.value.json()
        session = api.post("/sessions", headers=headers, json={"profile": "full"}).raise_for_status().json()
        edit = api.post(f"/sessions/{session['id']}/proposals",
                        headers=headers | {"Idempotency-Key": "intervening-listing-edit"},
                        json={"tool": "update_listing", "arguments": {"items": [
                            {"listing_id": sku, "changes": {"short_description": "Current description from second session"}}
                        ]}}).raise_for_status().json()
        cards = ops.get_by_label("Approval card", exact=True)
        ops.get_by_role("button", name="Awaiting review", exact=True).click()
        cards.filter(has_text="Current description from second session").get_by_role("button", name="Approve proposal").click()
        expect(ops.get_by_text("Applied · Receipt")).to_be_visible(timeout=15000)
        cards.filter(has_text="Old proposal description").get_by_role("button", name="Approve proposal").click()
        expect(ops.get_by_text("The listing changed. Review a fresh proposal.")).to_be_visible(timeout=15000)
        result = api.get(f"/proposals/{old['proposal_id']}/application", headers=headers).raise_for_status().json()
        current = api.get("/retail/catalog/" + sku, headers={"Authorization": "Bearer " + buyer}).raise_for_status().json()
        assert result["status"] == "failed" and result["error"] == "stale_state"
        assert not result.get("receipt_id") and current["short_description"] == "Current description from second session"
        terminal = api.get(f"/tasks/{old['task_id']}/view", headers=headers).raise_for_status().json()
        assert terminal["status"] == "failed" and terminal["current_action_count"] == 0
        ops.get_by_role("button", name="Needs attention", exact=True).click()
        failed_card = cards.filter(has_text="Old proposal description")
        expect(failed_card).to_contain_text("failed")
        expect(failed_card.get_by_role("button", name="Approve proposal")).to_have_count(0)
        record("stale_task_terminal", task=old["task_id"], status=terminal["status"])

        ops.get_by_role("button", name="Listings", exact=True).click()
        expect(ops.get_by_label("Filter listings")).to_have_value(sku)
        expect(ops.get_by_role("checkbox", name="Select " + sku, exact=True)).to_be_checked()
        record("listing_context_retained", sku=sku, filter=sku, selected=True)
        assert not errors, errors
        record("stale_listing", old=old["proposal_id"], applied=edit["proposal_id"], result=result,
               current=current["short_description"])
        sys.exit(0)
    if "--checkout-boundary" in sys.argv:
        sign_in(ops, merchant_url, merchant)
        ops.get_by_role("button", name="Operations", exact=True).click()
        ops.get_by_label("Operation", exact=True).select_option("manage_pricing")
        ops.get_by_label("Select product").select_option("AR-1306")
        ops.get_by_label("New price (USD)").fill("20.00")
        ops.get_by_role("button", name="Review change").click()
        ops.get_by_role("button", name="Approve proposal").click()
        expect(ops.get_by_text("Applied · Receipt")).to_be_visible(timeout=15000)
        shop.reload()
        sign_in(shop, shopper_url, buyer)
        headers = {"Authorization": "Bearer " + buyer}
        operator = {"Authorization": "Bearer " + merchant}
        def stock(sku):
            return api.get("/merchant/listings", headers=operator, params={"sku": sku}).raise_for_status().json()["listing"]["stock"]
        quantities = {"AR-1306": 2, "AR-2005": 1}
        before = {sku: stock(sku) for sku in quantities}
        for sku, quantity in quantities.items():
            shop.get_by_label("Find by name or SKU").fill(sku)
            for expected_quantity in range(1, quantity + 1):
                with shop.expect_response(lambda r: r.request.method == "PUT" and "/retail/cart/" in r.url) as updated:
                    shop.locator(".cr-product").get_by_role("button", name="Add to cart", exact=True).click()
                assert updated.value.ok, updated.value.text()
                assert any(item["product_id"] == sku and item["quantity"] == expected_quantity
                           for item in updated.value.json()["items"])
        shop.get_by_role("button", name="Cart", exact=True).click()
        expect(shop.get_by_text("Subtotal $49.00")).to_be_visible()
        shop.get_by_label("Maximum total", exact=False).fill("54.99")
        with shop.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/proposals")) as staged:
            shop.get_by_role("button", name="Review demo checkout").click()
        assert staged.value.status == 201
        draft = staged.value.json()
        expect(shop.get_by_text("Shipping $5.99", exact=False)).to_be_visible()
        expect(shop.get_by_text("Total $54.99", exact=True)).to_be_visible()
        shop.get_by_role("button", name="Approve proposal").click()
        expect(shop.get_by_text("Applied · Receipt")).to_be_visible(timeout=15000)
        expect(shop.get_by_text("Your cart is empty.")).to_be_visible()
        receipt = api.get(f"/proposals/{draft['proposal_id']}/application", headers=headers).raise_for_status().json()
        oid = receipt["data"]["order_id"]
        order = api.get(f"/retail/orders/{oid}", headers=headers).raise_for_status().json()
        assert order["total"] == 54.99 and order["currency"] == "USD"
        assert {row["product_id"]: (row["quantity"], row["price"]) for row in order["items"]} == {
            "AR-1306": (2, 20), "AR-2005": (1, 9)}
        after = {sku: stock(sku) for sku in quantities}
        assert after == {sku: before[sku] - qty for sku, qty in quantities.items()}
        ops.get_by_role("button", name="Orders", exact=True).click()
        ops.get_by_label("Order status").select_option("processing")
        ops.get_by_role("button", name=oid, exact=True).click()
        facts = ops.get_by_label("Order facts")
        expect(facts).to_contain_text("Read only")
        expect(facts).to_contain_text("processing")
        expect(facts).to_contain_text("No recorded delivery date")
        expect(facts).to_contain_text("AR-1306 × 2")
        expect(facts).to_contain_text("AR-2005 × 1")
        merchant_order = api.get(f"/merchant/orders/{oid}", headers=operator).raise_for_status().json()
        assert merchant_order["fulfillment"] is None and merchant_order["aftercare"] == []
        assert merchant_order["total"] == order["total"]
        assert set(merchant_order) == {"order_id", "status", "placed_at", "currency", "total",
                                       "items", "fulfillment", "aftercare", "capabilities"}
        assert all(set(line) == {"product_id", "title", "quantity", "price"} for line in merchant_order["items"])
        assert api.get(f"/merchant/orders/{oid}", headers=headers).status_code == 403
        assert api.get(f"/retail/orders/{oid}", headers=headers).raise_for_status().json() == order
        record("merchant_processing_readback", order=oid, fulfillment=None, shopping_denied=403)

        assert not api.get("/retail/cart", headers=headers).raise_for_status().json()["items"]
        assert not errors, errors
        record("checkout_boundary", order=oid, receipt=receipt["receipt_id"], before=before, after=after,
               subtotal_cents=4900, shipping_cents=599, total_cents=5499)
        sys.exit(0)
    if "--promotion" in sys.argv:
        from datetime import date, timedelta

        sign_in(ops, merchant_url, merchant)
        ops.get_by_role("button", name="Operations", exact=True).click()
        ops.get_by_label("Operation", exact=True).select_option("manage_promotion")
        ops.get_by_label("Select product").select_option("AR-1301")
        ops.get_by_label("Name", exact=True).fill("Sandbox promotion")
        ops.get_by_label("Discount percentage").fill("5")
        ops.get_by_label("Starts").fill(date.today().isoformat())
        ops.get_by_label("Ends").fill((date.today() + timedelta(days=2)).isoformat())
        ops.get_by_role("button", name="Review change").click()
        ops.get_by_role("button", name="Approve proposal").click()
        expect(ops.get_by_text("Applied · Receipt")).to_be_visible(timeout=15000)
        headers = {"Authorization": "Bearer " + buyer}
        product = api.get("/retail/catalog/AR-1301", headers=headers).raise_for_status().json()
        assert product["base_price"] == 42 and product["price"] == 39.9
        shop.reload()
        sign_in(shop, shopper_url, buyer)
        shop.get_by_label("Find by name or SKU").fill("AR-1301")
        expect(shop.locator(".cr-product")).to_contain_text("$39.90")
        shop.get_by_role("button", name="Add to cart", exact=True).click()
        expect(shop.get_by_text("Cart updated")).to_be_visible()
        shop.get_by_role("button", name="Cart", exact=True).click()
        shop.get_by_label("Maximum total", exact=False).fill("45.89")
        shop.get_by_role("button", name="Review demo checkout").click()
        expect(shop.get_by_text("Total $45.89")).to_be_visible()
        shop.get_by_role("button", name="Approve proposal").click()
        expect(shop.get_by_text("Applied · Receipt")).to_be_visible(timeout=15000)
        orders = api.get("/retail/orders", headers=headers).raise_for_status().json()
        order = next(row for row in orders if row["order_id"].startswith("CR-"))
        assert order["total"] == 45.89 and order["items"][0]["price"] == 39.9
        assert not errors, errors
        record("promotion_checkout", order=order["order_id"], base_price=42, effective_price=39.9, total=45.89)
        sys.exit(0)
    if "--batch-correction" in sys.argv:
        sign_in(ops, merchant_url, merchant)
        headers = {"Authorization": "Bearer " + merchant}
        keys = ["AR-1008-12LB", "AR-1008-15LB"]
        def stocks():
            return [api.get("/merchant/listings", headers=headers, params={"sku": sku})
                    .raise_for_status().json()["listing"]["stock"] for sku in keys]
        before = stocks()
        ops.get_by_role("button", name="Listings", exact=True).click()
        for sku in keys:
            ops.get_by_role("checkbox", name="Select " + sku, exact=True).check()
        ops.get_by_role("button", name="Restock selected").click()
        review = ops.get_by_role("button", name="Review change")
        review.click()
        rejected = ops.get_by_label("Rejected batch")
        expect(rejected).to_contain_text(keys[1] + " · rejected")
        expect(rejected).to_contain_text(keys[0] + " · staged")
        expect(ops.get_by_role("button", name="Approve proposal")).to_have_count(0)
        assert stocks() == before
        ops.get_by_role("button", name="Remove " + keys[1], exact=True).click()
        review.click()
        expect(rejected).to_have_count(0)
        ops.get_by_role("button", name="Approve proposal").click()
        expect(ops.get_by_text("Applied · Receipt")).to_be_visible(timeout=15000)
        assert stocks() == [before[0] + 1, before[1]]
        assert not errors, errors
        record("batch_corrected", sku=keys, before=before, after=stocks())
        sys.exit(0)
    if "--batch" in sys.argv:
        sign_in(ops, merchant_url, merchant)
        headers = {"Authorization": "Bearer " + merchant}
        api.post("/merchant/incidents", headers=fixture_headers(api, merchant),
                 json={"product_id": "AR-1304", "remaining": 7}).raise_for_status()
        def rows():
            return {row["listing_id"]: row for row in api.get("/merchant/listings", headers=headers).json()["listings"]}
        before = rows()
        keys = ["AR-2102", "AR-1304"]
        assert [before[k]["stock"] for k in keys] == [3, 7]
        ops.get_by_role("button", name="Listings", exact=True).click()
        expect(ops.get_by_role("button", name="Select filtered")).to_be_disabled()
        ops.get_by_label("Low stock only").check()
        expect(ops.get_by_role("row").filter(has_text=keys[1])).to_have_count(0)
        ops.get_by_label("Stock at most").fill("7")
        expect(ops.get_by_role("row").filter(has_text=keys[1])).to_have_count(1)
        search = ops.get_by_label("Filter listings")
        search.fill(before[keys[0]]["title"])
        for sku in keys:
            if sku == keys[1]:
                search.fill(sku)
            ops.get_by_role("checkbox", name="Select " + sku, exact=True).check()
        ops.get_by_role("button", name="Restock selected").click()
        for sku, units in zip(keys, (2, 4)):
            ops.get_by_label("Units to add for " + sku).fill(str(units))
        ops.get_by_role("button", name="Review change").click()
        expect(ops.get_by_role("button", name="Approve proposal")).to_be_visible()
        assert [rows()[k]["stock"] for k in keys] == [3, 7]
        ops.get_by_role("button", name="Approve proposal").click()
        expect(ops.get_by_text("Applied · Receipt")).to_be_visible(timeout=15000)
        after = rows()
        assert [after[k]["stock"] for k in keys] == [5, 11]
        ops.get_by_role("button", name="Listings", exact=True).click()
        expect(search).to_have_value(keys[1])
        ops.get_by_role("button", name="Clear selection").click()
        expect(ops.get_by_role("button", name="Restock selected")).to_be_disabled()
        assert not errors
        record("selected_restock", sku=keys, before=[3, 7], after=[5, 11])
        sys.exit(0)
    if "--older" in sys.argv:
        shop.get_by_role("button", name="Older conversations").click(timeout=3000)
        expect(shop.get_by_role("combobox", name="Conversation", exact=True).locator("option")).to_have_count(22)
        shop.get_by_role("button", name="Older tasks").click()
        shop.get_by_role("button", name="Earlier request 0", exact=True).click()
        detail = shop.get_by_label("Selected task")
        expect(detail).to_contain_text("Earlier request 0")
        shop.get_by_role("button", name="Hide assistant").click()
        expect(detail).to_be_hidden()
        shop.get_by_role("button", name="Show assistant").click()
        expect(detail).to_contain_text("cancelled")
        assert not errors
        record("older_history", conversations=22, tasks=34)
        sys.exit(0)
    if "--lost-writes" in sys.argv:
        headers = {"Authorization": "Bearer " + buyer}
        sku = "AR-1301"
        def drop_write(pattern, method, trigger):
            accepted = []
            def intercept(route):
                if route.request.method != method:
                    return route.continue_()
                result = route.fetch()
                assert result.ok, result.text()
                accepted.append((route.request.headers["idempotency-key"], result.json()))
                route.abort()
            shop.route(pattern, intercept)
            trigger.click()
            expect(shop.get_by_role("alert").filter(has_text="Failed to fetch")).to_be_visible()
            shop.unroute(pattern, intercept)
            assert len(accepted) == 1
            shop.reload()
            sign_in(shop, shopper_url, buyer)
            return accepted[0]

        shop.get_by_label("Find by name or SKU").fill(sku)
        key, saved = drop_write("**/retail/cart/" + sku, "PUT",
                                shop.get_by_role("button", name="Add to cart", exact=True))
        current = api.get("/retail/cart", headers=headers).raise_for_status().json()
        assert current["revision"] == saved["applied_revision"] == 1
        assert len(current["items"]) == 1 and current["items"][0]["quantity"] == 1
        record("cart_committed_once", revision=current["revision"])
        expect(shop.get_by_text("Unconfirmed cart change", exact=True)).to_be_visible()
        shop.get_by_role("button", name="Check cart").click()
        expect(shop.get_by_text("Subtotal $42.00")).to_be_visible()
        shop.get_by_role("button", name="Start a new change").click()
        shop.get_by_role("button", name="Increase", exact=False).click()
        expect(shop.get_by_text("Subtotal $84.00")).to_be_visible()
        assert api.get("/retail/cart", headers=headers).json()["revision"] == 2
        shop.get_by_role("button", name="Notifications", exact=True).click()
        shop.get_by_label("Product", exact=True).select_option(sku)
        key, saved = drop_write("**/retail/subscriptions", "POST", shop.get_by_role("button", name="Create alert"))
        expect(shop.get_by_text("Unconfirmed alert request", exact=True)).to_be_visible()
        shop.get_by_role("button", name="Check alerts").click()
        expect(shop.get_by_role("button", name="Cancel alert")).to_have_count(1)
        subscriptions = api.get("/retail/subscriptions", headers=headers).raise_for_status().json()
        assert len(subscriptions) == 1 and subscriptions[0]["id"] == saved["id"]
        shop.get_by_label("Product", exact=True).select_option(sku)
        with shop.expect_request(lambda r: r.method == "POST" and r.url.endswith("/retail/subscriptions")) as replay:
            shop.get_by_role("button", name="Create alert").click()
        assert replay.value.headers["idempotency-key"] == key
        expect(shop.get_by_text("Unconfirmed alert request", exact=True)).to_have_count(0)
        assert api.get("/retail/subscriptions", headers=headers).json() == subscriptions
        assert not errors
        record("subscription_replayed_once", subscription=saved["id"])
        sys.exit(0)
    if "--questions" in sys.argv:
        second = ops
        sign_in(second, shopper_url, buyer)
        headers = {"Authorization": "Bearer " + buyer}
        sid = shop.get_by_role("combobox", name="Conversation", exact=True).input_value()
        def tasks():
            return api.get(f"/sessions/{sid}/tasks", headers=headers).raise_for_status().json()["tasks"]
        before = tasks()
        a, b = sorted(before, key=lambda item: item["user_text"])
        for page in pages:
            page.get_by_role("button", name=b["user_text"]).click()
            expect(page.get_by_text("Which product under $40?")).to_be_visible()
            page.get_by_role("button", name="AR-1301", exact=True).click(timeout=3000)
            expect(page.get_by_label("What would you like to do?")).to_have_value("AR-1301")
        def submit(page, code):
            with page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/turns")) as result:
                page.get_by_role("button", name="Send to assistant").click()
            assert result.value.status == code, result.value.text()
            return result.value.request.post_data_json
        payload = submit(shop, 202)
        assert payload["continue_task"] == b["task_id"] and payload["question_id"] == b["open_questions"][0]["id"]
        assert submit(second, 409) == payload
        expect(second.get_by_role("alert").filter(has_text="changed")).to_be_visible()
        expect(second.get_by_label("Selected task")).to_contain_text(b["user_text"])
        expect(second.get_by_text("Which product under $40?")).to_be_visible()
        second.get_by_label("What would you like to do?").fill("What are store hours?")
        new = submit(second, 202)
        assert not ({"continue_task", "expected_parent_revision", "question_id", "question_revision"} & new.keys())
        after = {item["task_id"]: item for item in tasks()}
        assert after[a["task_id"]] == a and not after[b["task_id"]]["open_questions"]
        assert len(after) == 4 and not errors
        record("question_conflict", parent=b["task_id"], untouched=a["task_id"], responses=[202,409,202])
        shop.get_by_role("button", name="Stop", exact=True).click()
        expect(shop.get_by_label("Selected task")).to_contain_text("cancelled")
        shop.get_by_role("button", name="Continue task", exact=True).click()
        shop.get_by_role("button", name="Start a new task", exact=True).click()
        record("cancelled_and_exited_continuation")
        if "--delay" in sys.argv:
            lost = []
            def lose_turn(route):
                if route.request.method != "POST":
                    return route.continue_()
                response = route.fetch()
                assert response.status == 202
                lost.append(response.json()["task"]["id"])
                route.abort()
            shop.route("**/sessions/*/turns", lose_turn)
            shop.get_by_label("What would you like to do?").fill("Check the current price of AR-1301")
            shop.get_by_role("button", name="Send to assistant").click()
            expect(shop.get_by_role("alert").filter(has_text="Failed to fetch")).to_be_visible()
            assert len(lost) == 1
            shop.unroute("**/sessions/*/turns", lose_turn)
            shop.reload()
            sign_in(shop, shopper_url, buyer)
            expect(shop.get_by_text("Queued", exact=True)).to_be_visible()
            assert len(tasks()) == 5
            record("turn_recovered", task=lost[0])
            started = time.monotonic()
            shop.wait_for_timeout(130000)
            shop.get_by_role("button", name="Orders", exact=True).click()
            expect(shop.get_by_role("heading", name="Orders", exact=True)).to_be_visible()
            shop.get_by_role("button", name="Stop", exact=True).click()
            expect(shop.get_by_label("Selected task")).to_contain_text("cancelled")
            assert next(t for t in tasks() if t["task_id"] == lost[0])["status"] == "cancelled"
            record("queued_cancelled", seconds=time.monotonic()-started, task=lost[0])
        sys.exit(0)
    if "--alerts" in sys.argv:
        sign_in(ops, merchant_url, merchant)
        headers = {"Authorization": "Bearer " + buyer}
        sku = "AR-1306"
        product = shop.locator(".cr-product").filter(has_text=sku)
        shop.get_by_label("Find by name or SKU").fill(sku)
        product.get_by_role("button", name="Set alert").click(timeout=4000)
        expect(shop.get_by_label("Product", exact=True)).to_have_value(sku)
        ops.get_by_role("button", name="Operations", exact=True).click()
        def price_change(price, expected):
            ops.get_by_label("Operation", exact=True).select_option("manage_pricing")
            ops.get_by_label("Select product").select_option(sku)
            ops.get_by_label("New price (USD)").fill(str(price))
            ops.get_by_role("button", name="Review change").click()
            ops.get_by_role("button", name="Approve proposal").click()
            expect(ops.get_by_text("Applied · Receipt")).to_be_visible(timeout=15000)
            assert api.get("/retail/catalog/" + sku, headers=headers).raise_for_status().json()["price"] == price
            notices = api.get("/retail/notifications", headers=headers).raise_for_status().json()
            assert len(notices) == expected, notices
            assert all(n["product_id"] == sku and n["payload"]["price_cents"] == 1500 and n["created_at"]
                       for n in notices)
            record("alert_crossing", price=price, events=[n["event_id"] for n in notices])
        price_change(20, 0)
        shop.get_by_label("Alert condition").select_option("price")
        shop.get_by_label("Price threshold (USD)").fill("15.00")
        shop.get_by_role("button", name="Create alert").click()
        expect(shop.get_by_role("button", name="Cancel alert")).to_be_visible()
        # Respect merchant price limits between the required crossing points.
        for price, count in [(17, 0), (15, 1), (14, 1), (16, 1), (19, 1), (20, 1), (17, 1), (15, 2)]:
            price_change(price, count)
        shop.reload()
        sign_in(shop, shopper_url, buyer)
        shop.get_by_role("button", name="Notifications", exact=True).click()
        expect(shop.get_by_text("Price $15.00")).to_have_count(2)
        shop.get_by_role("button", name="Cancel alert").click()
        expect(shop.get_by_role("button", name="Cancel alert")).to_have_count(0)
        for price in (18, 20, 17, 14, 13):
            price_change(price, 2)
        shop.get_by_role("button", name="View product").first.click()
        expect(product).to_contain_text("$13.00")
        assert not errors, errors
        record("cancelled_product_readback", sku=sku, price=13)
        sys.exit(0)
    if "--history" in sys.argv or "--partial-review" in sys.argv:
        cases = [(shop, buyer, "aftercare", "Orders")]
        if "--history" in sys.argv:
            sign_in(ops, merchant_url, merchant)
            cases.append((ops, merchant, "manage inventory", "Listings"))
        for page, token, operation, tab in cases:
            headers = {"Authorization": "Bearer " + token}
            sid = page.get_by_role("combobox", name="Conversation", exact=True).input_value()
            tasks = api.get(f"/sessions/{sid}/tasks", headers=headers).raise_for_status().json()["tasks"]
            task = tasks[0]
            detail = api.get(f"/tasks/{task['task_id']}/view", headers=headers).raise_for_status().json()
            receipt = next(item["stable_id"] for item in detail["results"] if item["type"] == "receipt")
            page.get_by_role("button", name=operation, exact=True).first.click(timeout=3000)
            card = page.get_by_label("Task receipt").filter(has_text=receipt)
            expect(card).to_contain_text(detail["effect_status"])
            page.get_by_role("navigation").get_by_role("button", name=tab, exact=True).click()
            expect(card).to_be_visible()
            expect(page.get_by_label("Selected task")).to_contain_text(task["status"])
            if task["status"] == "partial":
                page.get_by_role("button", name="Review history", exact=True).click()
                review = page.get_by_label("Approval card", exact=True).filter(has_text=receipt)
                expect(review).to_contain_text("applied")
                expect(review).to_contain_text("Task partially completed")
                expect(review.get_by_role("button", name="Approve proposal")).to_have_count(0)
                history = api.get("/proposals/pending?status=history", headers=headers).raise_for_status().json()
                order_ref = next(entry["order_ref"] for entry in history["proposals"] if entry["receipt_ref"] == receipt)
                page.get_by_role("button", name="Catalog", exact=True).click()
                review.get_by_role("button", name="View order", exact=True).click()
                expect(page.get_by_text("After-sales · " + order_ref, exact=True)).to_be_visible()

                record("partial_task_applied_receipt", task=task["task_id"], receipt=receipt)
            record("task_receipt", task=task["task_id"], status=task["status"], receipt=receipt,
                   effect=detail["effect_status"])
        assert not errors, errors
        sys.exit(0)
    if "--sessions" in sys.argv:
        sign_in(ops, merchant_url, merchant)
        for page, role in zip(pages, ("shopping", "merchant")):
            selector = page.get_by_role("combobox", name="Conversation", exact=True)
            expect(selector).to_be_visible()
            original = selector.input_value()
            page.get_by_role("button", name="New conversation", exact=True).click()
            expect(selector).not_to_have_value(original)
            with page.expect_response(lambda r: r.url.endswith(f"/sessions/{original}/snapshot")) as restored:
                selector.select_option(original)
            assert restored.value.status == 200
            expect(selector).to_have_value(original)
            record("conversation_restored", role=role, session=original)
        assert not errors, errors
        sys.exit(0)
    expect(shop.get_by_role("button", name="Agent Lab")).to_have_count(0)
    compare_products(shop)
    shop.get_by_label("Find by name or SKU").fill("AR-1301")
    shop.get_by_label("Unit budget (USD)").fill("1.00")
    expect(shop.get_by_text("No matching products. Try changing the filters.")).to_be_visible()
    shop.get_by_label("Unit budget (USD)").fill("50.00")
    expect(shop.locator(".cr-product").filter(has_text="AR-1301")).to_be_visible()
    shop.get_by_label("Unit budget (USD)").fill("")
    shop.get_by_label("Find by name or SKU").fill("")
    record("catalog_unit_budget_filters")
    if "--catalog-only" in sys.argv[2:]:
        shop.screenshot(path=logs / "consumer.png")
        assert not errors
        sys.exit(0)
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
    ops.get_by_role("button", name="Choose inventory products").click()
    for sku in items:
        ops.get_by_role("checkbox", name="Select " + sku, exact=True).check()
    ops.get_by_role("button", name="Restock selected").click()
    for sku in items:
        ops.get_by_label("Units to add for " + sku).fill("1")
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

    api.post("/merchant/incidents", headers=fixture_headers(api, merchant),
             json={"product_id": "AR-1501", "remaining": 0}).raise_for_status()
    ops.get_by_role("button", name="Incidents", exact=True).click()
    expect(ops.get_by_text("Simulate stock shortage")).to_have_count(0)
    ops.locator(".cr-line").filter(has_text="AR-1501").get_by_role("button", name="Investigate").click()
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

    if "--lost-response" in sys.argv[2:]:
        ops.get_by_role("button", name="Operations", exact=True).click()
        ops.get_by_label("Operation", exact=True).select_option("manage_pricing")
        ops.get_by_label("Select product").select_option("AR-1301")
        ops.get_by_label("New price (USD)").fill("42.50")
        accepted = []

        def lose_response(route):
            request = route.request
            if request.method != "POST":
                route.continue_()
                return
            response = route.fetch()
            assert response.status == 201
            accepted.append(response.json())
            route.abort("failed")

        ops.route("**/sessions/*/proposals", lose_response)
        ops.get_by_role("button", name="Review change").click()
        expect(ops.get_by_role("alert").filter(has_text="Failed to fetch")).to_be_visible()
        assert len(accepted) == 1
        ops.unroute("**/sessions/*/proposals", lose_response)
        ops.reload()
        sign_in(ops, merchant_url, merchant)
        expect(ops.get_by_role("button", name="Approve proposal")).to_be_visible()
        current = api.get("/proposals/pending", headers={"Authorization": f"Bearer {merchant}"}).raise_for_status().json()
        matches = [item for item in current["proposals"] if item["status"] == "pending"]
        assert len(matches) == 1 and matches[0]["proposal_id"] == accepted[0]["proposal_id"]
        assert matches[0]["receipt"] is None
        record("lost_proposal_response_recovered", proposal_id=matches[0]["proposal_id"], task_id=matches[0]["task_id"])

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
        trace = api.get(f"/lab/traces/{task_id}", headers=fixture_headers(api, buyer)).raise_for_status().json()
        model_events = [event["payload"] for event in trace if event["type"] == "model_response"]
        record("model_result", task_id=task_id, status=task["status"],
               answer=shop.locator(".cr-answer").inner_text(), model_events=model_events)
        shop.reload()
        sign_in(shop, shopper_url, buyer)
        expect(shop.get_by_text(prompt[:48], exact=True)).to_be_visible()
        record("model_session_recovered", task_id=task_id)
        assert model_events and task["status"] == "succeeded", task["status"]
        assert "$42" in next(event["payload"]["answer"] for event in reversed(trace) if event["type"] == "turn_complete")
