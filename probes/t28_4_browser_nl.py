"""Dual-end browser natural-language journeys against isolated 5852."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

import httpx
from playwright.sync_api import sync_playwright

from browser import sign_in, web

# --- user-editable config ---
OUT = Path(sys.argv[1] if len(sys.argv) > 1 else ".cache/cartremedy/evidence/T28/browser-nl")
API = os.environ.get("CARTREMEDY_PROBE_API", "http://127.0.0.1:20830")
SHOP_QUERY = "What is the current price and stock of AR-1106? Do not buy or change my cart."
MERCH_QUERY = "Read the exact current stock count for listing AR-1306. Do not change inventory."
VIEWPORTS = (("1440", {"width": 1440, "height": 900}), ("1280", {"width": 1280, "height": 800}))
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


def wait_answer(page, needle: str, timeout_ms: int = 180000) -> str:
    answer = page.locator(".cr-answer").last
    deadline = time.monotonic() + timeout_ms / 1000
    last = ""
    while time.monotonic() < deadline:
        last = page.locator("body").inner_text()
        if answer.count() and needle in answer.inner_text() and "Working…" not in last:
            return answer.inner_text()
        time.sleep(1)
    raise TimeoutError(last[-500:])


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    shopper = os.environ["CARTREMEDY_SHOPPER_TOKEN"]
    merchant = os.environ["CARTREMEDY_MERCHANT_TOKEN"]
    baseline = swap_used()
    resource_sample(baseline)
    results = {"api": API, "cases": []}
    with httpx.Client(base_url=API, timeout=30, trust_env=False) as client:
        ready = client.get("/health/ready")
        ready.raise_for_status()
        write_json("ready.json", ready.json())
        catalog = client.get("/retail/catalog/AR-1106", headers={"Authorization": f"Bearer {shopper}"}).json()
        listing = client.get(
            "/merchant/listings", headers={"Authorization": f"Bearer {merchant}"}, params={"sku": "AR-1306"},
        ).json()
        stock = (listing.get("listing") or listing)["stock"]
    with web("storefront", 20831, OUT) as shop_url, web("merchant", 20832, OUT) as merch_url:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel="chrome", headless=True)
            try:
                for label, viewport in VIEWPORTS:
                    resource_sample(baseline)
                    shop = browser.new_page(viewport=viewport)
                    merch = browser.new_page(viewport=viewport)
                    sign_in(shop, shop_url, shopper)
                    sign_in(merch, merch_url, merchant)
                    for page in (shop, merch):
                        new_conversation = page.get_by_role("button", name="New conversation")
                        if new_conversation.count():
                            new_conversation.click()
                    shop.get_by_label("What would you like to do?").fill(SHOP_QUERY)
                    shop.get_by_role("button", name="Send to assistant").click()
                    shop_text = wait_answer(shop, "AR-1106")
                    shop.locator(".cr-assistant").screenshot(path=str(OUT / f"shop-{label}.png"))
                    merch.get_by_label("What would you like to do?").fill(MERCH_QUERY)
                    merch.get_by_role("button", name="Send to assistant").click()
                    merch_text = wait_answer(merch, "AR-1306")
                    merch.locator(".cr-assistant").screenshot(path=str(OUT / f"merchant-{label}.png"))
                    case = {
                        "viewport": label,
                        "shop_has_sku": "AR-1106" in shop_text,
                        "shop_has_price": f"${catalog['price']:.2f}" in shop_text or str(catalog["price"]) in shop_text,
                        "merchant_has_sku": "AR-1306" in merch_text,
                        "merchant_has_stock": str(stock) in merch_text,
                        "live_price": catalog["price"],
                        "live_stock": stock,
                    }
                    case["passed"] = all(case[key] for key in (
                        "shop_has_sku", "shop_has_price", "merchant_has_sku", "merchant_has_stock",
                    ))
                    results["cases"].append(case)
                    write_json(f"case-{label}.json", case)
                    shop.close()
                    merch.close()
            finally:
                browser.close()
    results["passed"] = bool(results["cases"]) and all(item["passed"] for item in results["cases"])
    write_json("summary.json", results)
    print(json.dumps({"passed": results["passed"], "cases": results["cases"]}))
    return 0 if results["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
