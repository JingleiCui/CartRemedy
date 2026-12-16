"""Independent readback of explicit, machine-verifiable goals."""

import json
import re
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import Field

from .runtime.state import Record


class CatalogGoal(Record):
    kind: Literal["catalog"]
    max_price_cents: int = Field(ge=0, le=10_000_000)
    in_stock: Literal[True] = True


class StockTotalGoal(Record):
    kind: Literal["stock_total"]


ReadGoal = Annotated[CatalogGoal | StockTotalGoal, Field(discriminator="kind")]


def _results(history, names):
    for message in history:
        if message["role"] == "tool" and message["tool_name"] in names:
            value = json.loads(message["content"])
            if value.get("status") == "ok":
                yield value.get("data", {})


def business_goal(goal, storage, retail, principal):
    async def verify(history):
        from .adapters.commerce import cents

        answer = history[-1].get("content", "")
        if isinstance(goal, CatalogGoal):
            if principal.role != "shopping":
                return False
            prices = {cents(Decimal(amount.replace(",", ""))) for amount in
                      re.findall(r"\$\s*(\d[\d,]*(?:\.\d{1,2})?)", answer)}
            quotes = [item for result in _results(history, {"find_products", "recommend_products"})
                      for item in result.get("products", [])]
            if not quotes:
                return False
            confirmed = False
            with storage.connection() as conn:
                for quote in quotes:
                    current = retail.product(conn, quote["product_id"])
                    if current is None or not current["in_stock"]:
                        return False
                    price = cents(current["price"])
                    if price > goal.max_price_cents or cents(quote["price"]) != price:
                        return False
                    exact_sku = re.search(r"(?<![\w-])" + re.escape(current["product_id"]) + r"(?![\w-])", answer)
                    confirmed |= bool(exact_sku and price in prices)
            return confirmed
        if principal.role != "merchant":
            return False
        with storage.connection() as conn:
            _, merchant = retail.snapshot(conn)
            total = sum(item.stock for item in merchant.all_listings())
        results = _results(history, {"analyze_sales"})
        figures = {int(value.replace(",", "")) for value in re.findall(r"\b\d[\d,]*\b", answer) if value.strip(",")}
        return total in figures and any(result.get("rows") == [[total]] for result in results)

    return verify
