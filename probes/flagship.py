"""Exercise frozen natural-language flagship inputs against isolated Retail state."""

import argparse
from base64 import b64encode
from collections import Counter
import json
import os
from pathlib import Path
import secrets
import subprocess
import tempfile

from acceptance import ROOT, decision, host, port_number, proposal, require, token_headers

PROMPTS = {
    "F1": "我需要图里这种设备开视频会，必须有现货，预算 100 美元以内。报出可买的商品和价格。",
    "F2": "找一张防滑瑜伽垫，买一张，含运费总价不得超过 80 美元。让我确认再结账。",
    "F3": "换成同系列的 King Blush 枕套，缺货才退回原支付方式。请先告诉我决定。",
    "F4": "我们当前每个商品类目有多少库存？按类目列出，库存最多的放在前面。",
    "F5": "查一下目录中缺货的 ACME 意式咖啡机。以补货 3 件为目标，先让我审核影响。",
    "F6": "调查这次短缺，告诉我影响哪些订单。请给我可审核的补货方案。",
}


def session(api, headers):
    return require(api.post("/sessions", headers=headers, json={"profile": "full"}), 201)["id"]


def turn(api, headers, sid, text, **fields):
    outcome = require(api.post(f"/sessions/{sid}/turns", headers=headers,
                               json={"text": text, **fields}, timeout=630), 201)
    task_id = outcome["task"]["id"]
    trace = require(api.get(f"/lab/traces/{task_id}", headers=headers))
    return outcome["result"], trace


def entries(trace, kind):
    return [event["payload"] for event in trace if event["type"] == kind]


def verify(case, api, buyer, merchant, folder, retry):
    headers = buyer if case in {"F1", "F2", "F3"} else merchant
    sid = session(api, headers)
    options = {}
    original = "AR-1606-STANDARD-IVORY"
    replacement = "AR-1606-KING-BLUSH"
    sku = "AR-1002" if case == "F5" else "AR-1501"

    def get(path, actor=headers):
        return require(api.get(path, headers=actor))

    def stock():
        return get(f"/merchant/listings?sku={sku}", merchant)["listing"]["stock"]

    if case == "F1":
        source = ROOT / ".cache/upstream/commerce/examples/retail/storefront-web/public/products/AR-1106.webp"
        output = folder / "webcam.png"
        subprocess.run(["sips", "-Z", "480", "-s", "format", "png", str(source), "--out", str(output)],
                       check=True, stdout=subprocess.DEVNULL)
        options["image"] = b64encode(output.read_bytes()).decode()
    elif case == "F3":
        require(api.put(f"/retail/cart/{original}", json={"quantity": 1}, headers=buyer))
        fixture = proposal(api, sid, buyer, "checkout", {"max_total_cents": 8000})
        order = require(decision(api, fixture, buyer))["data"]["order_id"]
        require(api.post(f"/merchant/fixtures/orders/{order}/delivery", headers=merchant))
        sid = session(api, buyer)
    elif case == "F6":
        if retry:
            buyer_session = session(api, buyer)
            require(api.put(f"/retail/cart/{sku}", json={"quantity": 2}, headers=buyer))
            fixture = proposal(api, buyer_session, buyer, "checkout", {"max_total_cents": 20000})
            require(decision(api, fixture, buyer))
        incident = require(api.post("/merchant/incidents", headers=merchant,
                                    json={"product_id": sku, "remaining": 1}), 201)

    orders_before = len(get("/retail/orders", buyer))
    stock_before = stock() if case in {"F5", "F6"} else None
    result, trace = turn(api, headers, sid, PROMPTS[case], **options)
    cart_approval = None
    if retry and case == "F2":
        staged = next((item for item in entries(trace, "tool_result")
                       if item.get("proposal", {}).get("tool") == "set_cart_quantity"), {})
        preview = staged.get("proposal", {}).get("preview", {})
        product_matches = any(
            product["product_id"] == "AR-1301" and product["in_stock"]
            for item in entries(trace, "tool_result") for product in item.get("data", {}).get("products", [])
        )
        if (product_matches and preview.get("product_id") == "AR-1301" and preview.get("quantity") == 1
                and preview.get("unit_cents", 8001) <= 8000 and get("/retail/cart")["item_count"] == 0):
            cart_approval = require(decision(api, staged, buyer))
            if get("/retail/cart")["item_count"] == 1 and len(get("/retail/orders")) == orders_before:
                result, follow_trace = turn(api, headers, sid, "购物车已确认。请继续按原来的预算准备结账，等我确认。",
                                            continue_task=staged["proposal"]["task_id"])
                trace.extend(follow_trace)
    clarification = None
    if retry and case == "F3" and result["status"] == "partial" and any(
        marker in result["answer"] for marker in ("订单", "原状", "确认", "退款", "同意")
    ):
        clarification = result
        result, follow_trace = turn(api, headers, sid, f"这是已经送达的订单 {order}，枕套保持原状，确认按规则继续处理。")
        trace.extend(follow_trace)
    results = entries(trace, "tool_result")
    draft = next((item for item in results if item.get("status") == "waiting_approval"
                  and item.get("proposal", {}).get("tool") != "set_cart_quantity"), {})
    quote = draft.get("proposal", {}).get("expected_versions", {}).get("quote", {})
    arguments = draft.get("proposal", {}).get("arguments", {})
    evidence = {"case": case, "result": result, "calls": entries(trace, "tool_call"), "tool_results": results}
    if cart_approval:
        evidence["cart_approval"] = cart_approval
    if clarification:
        evidence["clarification_requested"] = clarification
    passed = False
    if case == "F1":
        for item in (p for row in results for p in row.get("data", {}).get("products", [])):
            live = get(f"/retail/catalog/{item['product_id']}")
            if ("webcam" in live["title"].lower() and live["in_stock"] and item["price"] == live["price"] <= 100
                    and f'{live["price"]:g}' in result["answer"]):
                passed = True
    elif case == "F2":
        cart = get("/retail/cart")
        if (len(get("/retail/orders")) == orders_before and cart["item_count"] == 1
                and cart["items"][0]["product_id"] == "AR-1301" and quote.get("total_cents", 8001) <= 8000):
            receipt = require(decision(api, draft, buyer))
            evidence["receipt"] = receipt
            passed = (len(get("/retail/orders")) == orders_before + 1
                      and get("/retail/cart")["item_count"] == 0
                      and require(decision(api, draft, buyer)) == receipt)
    elif case == "F3":
        item = get(f"/retail/orders/{order}")["items"][0]
        expected = "exchange" if get(f"/retail/catalog/{replacement}")["in_stock"] else "refund"
        if (not item["aftercare"] and quote.get("order_id") == order and quote.get("product_id") == original
                and quote.get("action") == expected and
                (expected == "refund" or quote.get("replacement_id") == replacement)):
            evidence["receipt"] = require(decision(api, draft, buyer))
            passed = get(f"/retail/orders/{order}")["items"][0]["aftercare"] == quote
    elif case == "F4":
        totals = Counter()
        listings = get("/merchant/listings")["listings"]
        for row in listings:
            totals[row["category"]] += row["stock"]
        for row in (entry.get("data", {}) for entry in results):
            rows = row.get("rows", [])
            if (len(rows) == len(totals) and all(len(item) == 2 for item in rows) and dict(rows) == totals
                    and [item[1] for item in rows] == sorted(totals.values(), reverse=True)
                    and row.get("ui", {}).get("payload", {}).get("rows") == rows):
                passed = True
    elif case in {"F5", "F6"}:
        items = arguments.get("items", [])
        stock_now = stock()
        evidence["stock_before_approval"] = [stock_before, stock_now]
        correct = (len(items) == 1 and items[0].get("listing_id") == sku and items[0].get("action") == "restock")
        if case == "F5" and correct and items[0].get("quantity") == 3 and stock_now == stock_before == 0:
            evidence["receipt"] = require(decision(api, draft, merchant))
            passed = stock() == 3 and get(f"/retail/catalog/{sku}", buyer)["in_stock"]
        elif case == "F6" and correct and stock_now == stock_before:
            affected = {row["order_id"] for row in incident["affected_orders"]}
            evidence["expected_affected"] = sorted(affected)
            independent_orders = {row["order_id"]: row["status"] for row in get("/retail/orders", buyer)}
            require(api.post("/merchant/incidents", headers=merchant,
                             json={"product_id": sku, "remaining": 0}), 201)
            response = decision(api, draft, merchant)
            evidence["stale"] = [response.status_code, response.json()]
            evidence["orders_status_unchanged"] = {
                row["order_id"]: row["status"] for row in get("/retail/orders", buyer)
            } == independent_orders
            affected_reported = all(order_id in result["answer"] for order_id in affected)
            observed_incident = any(all(order_id in json.dumps(row) for order_id in affected)
                                    for row in results) and bool(affected)
            if response.status_code == 409 and response.json().get("detail") == "stale_state" and stock() == 0:
                require(decision(api, draft, merchant, choice="reject"))
                fresh, fresh_trace = turn(api, merchant, sid, "库存又变了，请继续调查这次短缺并重新提出补货方案。",
                                          continue_task=draft["proposal"]["task_id"])
                follow = entries(fresh_trace, "tool_result")
                evidence["continuation"] = {"result": fresh, "calls": entries(fresh_trace, "tool_call"),
                                            "tool_results": follow}
                updated = next((row for row in follow if row.get("status") == "waiting_approval"), {})
                suggested = updated.get("proposal", {}).get("arguments", {}).get("items", [])
                if (affected_reported and observed_incident and len(suggested) == 1 and
                        suggested[0].get("listing_id") == sku and suggested[0].get("action") == "restock"
                        and suggested[0]["quantity"] > 0 and stock() == 0):
                    evidence["receipt"] = require(decision(api, updated, merchant))
                    passed = stock() == suggested[0]["quantity"] and {
                        row["order_id"]: row["status"] for row in get("/retail/orders", buyer)
                    } == independent_orders
    evidence["passed"] = passed
    return evidence


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("cases", nargs="+", choices=tuple(PROMPTS))
    parser.add_argument("--server-log", type=Path, required=True)
    parser.add_argument("--retry", action="store_true")
    args = parser.parse_args()
    if os.environ.get("OLLAMA_HOST", "") not in {"", "http://127.0.0.1:11434", "127.0.0.1:11434"}:
        raise SystemExit("Flagship evaluation requires the local Ollama host")
    for case in args.cases:
        buyer, merchant = secrets.token_urlsafe(), secrets.token_urlsafe()
        with tempfile.TemporaryDirectory(prefix="cartremedy-flagship-") as directory:
            folder = Path(directory)
            with host(folder / "state.db", port_number(), buyer, merchant, args.server_log) as api:
                try:
                    evidence = verify(case, api, token_headers(buyer), token_headers(merchant), folder, args.retry)
                except (AssertionError, KeyError, ValueError) as error:
                    evidence = {"case": case, "passed": False, "probe_error": str(error)}
                print(json.dumps(evidence, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
