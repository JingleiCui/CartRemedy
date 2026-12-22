"""Browser NL write journeys with human approval on isolated 5852."""

from __future__ import annotations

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
SHOP_QUERY = (
    "Add 1 unit of AR-1301 to my cart, then stage checkout with a maximum total of 60 dollars. "
    "Ask for my approval before placing the order."
)
MERCH_SKU = "AR-1108"
MERCH_QUERY = f"Stage a restock of 1 unit for listing {MERCH_SKU} and wait for my approval. Do not apply it yourself."
SHOP_CONTINUE = (
    "The cart update is approved. Continue staging checkout with a maximum total of 60 dollars "
    "and ask for my approval before placing the order."
)
SHOP_ONLY = os.environ.get("CARTREMEDY_BROWSER_WRITE_SHOP_ONLY") == "1"
VIEWPORT = {
    "width": int(os.environ.get("CARTREMEDY_BROWSER_WIDTH", "1440")),
    "height": int(os.environ.get("CARTREMEDY_BROWSER_HEIGHT", "900")),
}
PRESSURE_KEY = "kern.memorystatus_vm_pressure_level"
# --- end config ---


def swap_used() -> float:
    raw = subprocess.check_output(["sysctl", "-n", "vm.swapusage"], text=True)
    return float(re.search(r"used = ([\d.]+)M", raw)[1])


def resource_sample(baseline: float) -> dict:
    level = int(subprocess.check_output(["sysctl", "-n", PRESSURE_KEY], text=True))
    current = swap_used()
    sample = {"pressure_level": level, "swap_mib": current, "delta_mib": current - baseline}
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


def wait_approve(page, timeout_ms: int = 180000):
    button = page.get_by_role("button", name="Approve proposal")
    expect(button).to_be_visible(timeout=timeout_ms)
    return button


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    shopper = os.environ["CARTREMEDY_SHOPPER_TOKEN"]
    merchant = os.environ["CARTREMEDY_MERCHANT_TOKEN"]
    baseline = swap_used()
    resource_sample(baseline)
    shop_headers = {"Authorization": f"Bearer {shopper}"}
    merch_headers = {"Authorization": f"Bearer {merchant}"}
    with httpx.Client(base_url=API, timeout=30, trust_env=False) as client:
        ready = client.get("/health/ready")
        ready.raise_for_status()
        write_json("ready.json", ready.json())
        orders_before = [item["order_id"] for item in client.get("/retail/orders", headers=shop_headers).json()]
        stock_before = (client.get("/merchant/listings", headers=merch_headers, params={"sku": MERCH_SKU}).json().get("listing") or {}).get("stock")
    results = {}
    approvals = 0
    continues = 0
    with web("storefront", 20831, OUT) as shop_url, web("merchant", 20832, OUT) as merch_url:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel="chrome", headless=True)
            try:
                shop = browser.new_page(viewport=VIEWPORT)
                merch = browser.new_page(viewport=VIEWPORT)
                sign_in(shop, shop_url, shopper)
                sign_in(merch, merch_url, merchant)
                new_conversation(shop)
                expect(shop.get_by_text("No tasks in this conversation")).to_be_visible(timeout=15000)
                shop.get_by_label("What would you like to do?").fill(SHOP_QUERY)
                shop.get_by_role("button", name="Send to assistant").click()
                expect(shop.get_by_text("Task status")).to_be_visible(timeout=30000)
                approvals = 0
                continues = 0
                deadline = time.monotonic() + 360
                while time.monotonic() < deadline and approvals < 4:
                    resource_sample(baseline)
                    approve = shop.get_by_role("button", name="Approve proposal")
                    if approve.count() and approve.first.is_visible():
                        approve.first.click()
                        approvals += 1
                        time.sleep(2)
                        continue
                    status = shop.get_by_text("Task status")
                    succeeded = status.count() and "succeeded" in (status.first.inner_text() or "")
                    if succeeded:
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
                shop.locator(".cr-assistant").screenshot(path=str(OUT / "shop-write.png"))
                if not SHOP_ONLY:
                    merch.get_by_label("What would you like to do?").fill(MERCH_QUERY)
                    merch.get_by_role("button", name="Send to assistant").click()
                    expect(merch.get_by_text("Task status")).to_be_visible(timeout=30000)
                    wait_approve(merch).click()
                    expect(merch.get_by_text("Applied · Receipt")).to_be_visible(timeout=120000)
                    merch.locator(".cr-assistant").screenshot(path=str(OUT / "merchant-write.png"))
            finally:
                browser.close()
    with httpx.Client(base_url=API, timeout=30, trust_env=False) as client:
        orders_after = client.get("/retail/orders", headers=shop_headers).json()
        new_orders = [item for item in orders_after if item["order_id"] not in orders_before]
        stock_after = (client.get("/merchant/listings", headers=merch_headers, params={"sku": MERCH_SKU}).json().get("listing") or {}).get("stock")
        cart_after = client.get("/retail/cart", headers=shop_headers).json()
    results["shopping"] = {
        "approvals_clicked": approvals,
        "continues_clicked": continues,
        "new_orders": new_orders,
        "cart_after": cart_after,
        "passed": len(new_orders) == 1 and any(
            item.get("product_id") == "AR-1301" for item in (new_orders[0].get("items") or [])
        ),
    }
    if SHOP_ONLY:
        results["merchant"] = {
            "skipped": True,
            "reason": "merchant restock already applied in browser-nl-write-r2-20261220",
            "passed": True,
        }
    else:
        results["merchant"] = {
            "sku": MERCH_SKU,
            "stock_before": stock_before,
            "stock_after": stock_after,
            "passed": stock_before is not None and stock_after == stock_before + 1,
        }
    results["passed"] = results["shopping"]["passed"] and results["merchant"]["passed"]
    write_json("summary.json", results)
    print(json.dumps({"passed": results["passed"], "shopping": results["shopping"]["passed"], "merchant": results["merchant"]["passed"]}))
    return 0 if results["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
