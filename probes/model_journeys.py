"""Real Qwen3.5 calls through the normal CartRemedy API for shopping and SQL."""

from base64 import b64encode
from pathlib import Path
import json
import secrets
import subprocess
import tempfile

from acceptance import ROOT, host, port_number, require, token_headers


def turn(client, headers, prompt, image=None, goal=None):
    session = require(client.post("/sessions", headers=headers, json={"profile": "full"}), 201)["id"]
    outcome = require(client.post(f"/sessions/{session}/turns", headers=headers,
                                  json={"text": prompt, "image": image, "goal": goal}, timeout=180), 201)
    task_id = outcome["task"]["id"]
    events = require(client.get(f"/lab/traces/{task_id}", headers=headers))
    replay = None
    if not image:
        replay = require(client.post(f"/lab/traces/{task_id}/replay", headers=headers))
    return outcome["result"], events, replay


def main():
    buyer, merchant = secrets.token_urlsafe(), secrets.token_urlsafe()
    headers = token_headers(buyer)
    directory = ROOT / ".cache/cartremedy/evidence/T14"
    directory.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="cartremedy-model-") as folder:
        state = Path(folder)
        source = ROOT / ".cache/upstream/commerce/examples/retail/storefront-web/public/products/AR-1106.webp"
        output = state / "webcam.png"
        subprocess.run(["sips", "-Z", "480", "-s", "format", "png", str(source), "--out", str(output)],
                       check=True, stdout=subprocess.DEVNULL)
        with host(state / "state.db", port_number(), buyer, merchant, directory / "api-model.log") as client:
            visual, visual_trace, _ = turn(client, headers, (
                "Identify the type of product in this photo. Use find_products to look up a matching product "
                "under 100 dollars that is in stock. Use max_price_cents=10000 and report the live SKU and price."
            ), b64encode(output.read_bytes()).decode(), goal={"kind": "catalog", "max_price_cents": 10000})
            queries = [entry["payload"] for entry in visual_trace if entry["type"] == "tool_call"]
            products = [product for entry in visual_trace if entry["type"] == "tool_result"
                        for product in entry["payload"].get("data", {}).get("products", [])]
            found = any(product["product_id"] == "AR-1106" for product in products)
            assert all(product["price"] <= 100 and product["in_stock"] for product in products)
            print(json.dumps({"case": "F1", "expected_sku": "AR-1106", "found": found,
                              "sku_returned": [product["product_id"] for product in products],
                              "response": visual, "tool_calls": queries}, ensure_ascii=False), flush=True)

            sql = "SELECT SUM(stock) AS total FROM listings"
            analytics, analytics_trace, replay = turn(
                client, token_headers(merchant),
                f"Use analyze_sales to run exactly this read-only query: {sql}. Summarize its result.",
                goal={"kind": "stock_total"},
            )
            dataset = [e["payload"]["data"] for e in analytics_trace if e["type"] == "tool_result"
                       and "columns" in e["payload"].get("data", {})]
            listing_data = require(client.get("/merchant/listings", headers=token_headers(merchant)))["listings"]
            expected = sum(item["stock"] for item in listing_data)
            matches = any(row["rows"] == [[expected]] for row in dataset)
            print(json.dumps({"case": "F4", "matches_catalog": matches, "observed_tables": dataset,
                              "response": analytics, "offline_replay": replay["status"]}), flush=True)
            if not found or not matches or visual["status"] != "succeeded" or analytics["status"] != "succeeded":
                raise SystemExit(1)


if __name__ == "__main__":
    main()
