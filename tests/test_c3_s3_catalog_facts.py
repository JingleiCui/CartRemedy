"""C3: S3 image catalog facts require attributed SKU, integer cents, and requested stock."""

import asyncio
import json
from pathlib import Path

from cartremedy.adapters.commerce import Retail, cents
from cartremedy.runtime.state import Principal
from cartremedy.storage import Storage
from cartremedy.verification import CatalogLookupGoal, business_goal, infer_read_goal

ROOT = Path(".cache/upstream/commerce")
SHOPPER = Principal(actor_id="demo-user", role="shopping", tenant_id="acme-retail")
PROMPT = (
    "Identify the product type in this photo, then look up a matching in-stock catalog SKU "
    "and current price. Do not buy."
)
WEBCAM_TRACE = Path(".cache/cartremedy/evidence/T28/s3-image-20261220/s3-a-trace.json")


def _history(answer: str, product: dict) -> list[dict]:
    return [
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "c1", "function": {"name": "find_products", "arguments": {"query": "webcam"}}},
        ]},
        {"role": "tool", "tool_name": "find_products", "tool_call_id": "c1",
         "content": json.dumps({"status": "ok", "data": {"products": [product]}})},
        {"role": "assistant", "content": answer},
    ]


def test_s3_prompt_requires_price_and_in_stock_fields():
    goal = infer_read_goal(PROMPT, SHOPPER, [])
    assert isinstance(goal, CatalogLookupGoal)
    assert set(goal.required_fields) == {"price", "in_stock"}
    price_only = infer_read_goal("What is the current price of a yoga mat? Do not buy.", SHOPPER, [])
    assert isinstance(price_only, CatalogLookupGoal)
    assert price_only.required_fields == ["price"]


def test_saved_webcam_answer_is_unverified_without_currency_and_stock():
    events = json.loads(WEBCAM_TRACE.read_text(encoding="utf-8"))
    complete = next(event for event in events if event["type"] == "turn_complete")
    verification = next(event for event in events if event["type"] == "verification")
    assert complete["payload"]["answer"] == "AR-1106 69.0"
    assert complete["payload"]["status"] == "partial"
    assert verification["payload"]["passed"] is False


def test_catalog_lookup_binds_sku_cents_and_stock(tmp_path):
    retail = Retail(ROOT)
    storage = Storage(tmp_path / "s3-facts.db")
    with storage.connection() as conn:
        product = retail.product(conn, "AR-1106")
    goal = infer_read_goal(PROMPT, SHOPPER, [])
    verify = business_goal(goal, storage, retail, SHOPPER)
    live = {
        "product_id": "AR-1106",
        "title": product["title"],
        "price": product["price"],
        "in_stock": product["in_stock"],
        "currency": "USD",
    }
    price_cents = cents(product["price"])
    dollars = f"${price_cents // 100}.{price_cents % 100:02d}"
    whole = f"${price_cents // 100}" if price_cents % 100 == 0 else dollars
    ok = f"AR-1106 {product['title']} {dollars} in-stock"
    assert asyncio.run(verify(_history(ok, live))) is True
    assert asyncio.run(verify(_history(f"AR-1106 {product['title']} {whole} in stock", live))) is True
    assert asyncio.run(verify(_history(f"AR-1106 {product['title']} {dollars} in-stock", live))) is True
    assert asyncio.run(verify(_history(
        f"AR-1106 {product['title']} {price_cents // 100}.{price_cents % 100:02d} USD in stock", live,
    ))) is True
    assert asyncio.run(verify(_history("AR-1106 69.0", live))) is False
    assert asyncio.run(verify(_history(f"AR-1106 {dollars}", live))) is False
    assert asyncio.run(verify(_history(f"AR-1106 {product['title']} {dollars} out of stock", live))) is False
    swapped = dict(live)
    other = {
        "product_id": "AR-1501",
        "title": "dog bed",
        "price": 79.0,
        "in_stock": True,
        "currency": "USD",
    }
    mixed = [
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "c1", "function": {"name": "find_products", "arguments": {"query": "webcam"}}},
        ]},
        {"role": "tool", "tool_name": "find_products", "tool_call_id": "c1",
         "content": json.dumps({"status": "ok", "data": {"products": [live, other]}})},
        {"role": "assistant", "content": f"AR-1106 $79.00 in-stock. AR-1501 {dollars} in-stock."},
    ]
    assert asyncio.run(verify(mixed)) is False
    stale = dict(live)
    stale["price"] = float(product["price"]) + 10
    assert asyncio.run(verify(_history(ok, stale))) is False
    oos = dict(live)
    oos["in_stock"] = False
    assert asyncio.run(verify(_history(ok, oos))) is False
    no_tool = [{"role": "assistant", "content": ok}]
    assert asyncio.run(verify(no_tool)) is False


def test_catalog_lookup_allows_consistent_preamble_but_keeps_sku_line_facts(tmp_path):
    retail = Retail(ROOT)
    storage = Storage(tmp_path / "s3-preamble.db")
    with storage.connection() as conn:
        product = retail.product(conn, "AR-1106")
    goal = infer_read_goal(PROMPT, SHOPPER, [])
    verify = business_goal(goal, storage, retail, SHOPPER)
    live = {
        "product_id": "AR-1106",
        "title": product["title"],
        "price": product["price"],
        "in_stock": product["in_stock"],
        "currency": "USD",
    }
    attributed = (
        "The product in the photo is a webcam. Here's an in-stock catalog match:\n\n"
        f"- {product['title']} (SKU: AR-1106) - $69.00, In Stock"
    )
    assert asyncio.run(verify(_history(attributed, live))) is True
    missing_line_stock = (
        "Here's an in-stock catalog match:\n\n"
        f"- {product['title']} (SKU: AR-1106) - $69.00"
    )
    assert asyncio.run(verify(_history(missing_line_stock, live))) is False
    conflicting_stock = (
        "Here's an out of stock catalog match:\n\n"
        f"- {product['title']} (SKU: AR-1106) - $69.00, In Stock"
    )
    assert asyncio.run(verify(_history(conflicting_stock, live))) is False
    conflicting_price = (
        "The matching item is $79.00.\n\n"
        f"- {product['title']} (SKU: AR-1106) - $69.00, In Stock"
    )
    assert asyncio.run(verify(_history(conflicting_price, live))) is False
    unbound_only = "Here's an in-stock catalog match at $69.00."
    assert asyncio.run(verify(_history(unbound_only, live))) is False
