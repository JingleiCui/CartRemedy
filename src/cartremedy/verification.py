"""Independent readback of explicit, machine-verifiable goals."""

from collections import Counter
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


class CategoryStockGoal(Record):
    kind: Literal["category_stock"]
    descending: bool = True


ReadGoal = Annotated[CatalogGoal | StockTotalGoal | CategoryStockGoal, Field(discriminator="kind")]

_WRITE_INTENT = re.compile(
    r"(?:买一|购买|下单|结账|加入购物车|购物车|换成|换货|退货|退款|取消订单|补货|调价|促销|营销|提案|审核|确认再|方案)"
    r"|\b(?:buy|purchase|checkout|order|add to cart|exchange|refund|return|cancel|restock|update|propose|approve|campaign)\b",
    re.IGNORECASE,
)

_PRICE_RE = re.compile(
    r"(?:\$\s*(\d[\d,]*(?:\.\d{1,2})?))|(?:(\d[\d,]*(?:\.\d{1,2})?)\s*(?:美元|USD\b))",
    re.IGNORECASE,
)


def has_write_intent(text: str) -> bool:
    return bool(_WRITE_INTENT.search(text))


def infer_read_goal(text: str, principal, constraints) -> ReadGoal | None:
    if has_write_intent(text):
        return None
    lowered = text.lower()
    if principal.role == "shopping":
        limits = [
            constraint.predicate["usd_budget_cents"]
            for constraint in constraints
            if constraint.explicit and "usd_budget_cents" in constraint.predicate
        ]
        asks_catalog = any(
            marker in lowered
            for marker in ("现货", "可买", "商品", "价格", "推荐", "in stock", "available", "recommend", "price")
        )
        if limits and asks_catalog:
            return CatalogGoal(kind="catalog", max_price_cents=min(limits), in_stock=True)
        return None
    if principal.role == "merchant":
        if re.search(r"(?:每个.*类目|按类目).*(?:库存|stock)|(?:stock|inventory).*by category", lowered):
            descending = any(
                marker in lowered
                for marker in ("最多", "降序", "从多到少", "从高到低", "放在前面", "highest", "most", "desc")
            )
            return CategoryStockGoal(kind="category_stock", descending=descending)
        if re.search(r"总库存|total\s+stock", lowered):
            return StockTotalGoal(kind="stock_total")
    return None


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
            prices = {
                cents(Decimal((m.group(1) or m.group(2)).replace(",", "")))
                for m in _PRICE_RE.finditer(answer)
            }
            quotes = [item for result in _results(history, {"find_products", "recommend_products"})
                      for item in result.get("products", [])]
            if not quotes:
                return False
            confirmed = False
            answer_lower = answer.lower()
            with storage.connection() as conn:
                for quote in quotes:
                    current = retail.product(conn, quote["product_id"])
                    if current is None or not current["in_stock"]:
                        return False
                    price = cents(current["price"])
                    if price > goal.max_price_cents or cents(quote["price"]) != price:
                        return False
                    exact_sku = re.search(r"(?<![\w-])" + re.escape(current["product_id"]) + r"(?![\w-])", answer)
                    exact_title = current["title"].lower() in answer_lower
                    confirmed |= bool((exact_sku or exact_title) and price in prices)
            return confirmed
        if principal.role != "merchant":
            return False
        with storage.connection() as conn:
            _, merchant = retail.snapshot(conn)
            listings = merchant.all_listings()
        results = list(_results(history, {"analyze_sales"}))
        if isinstance(goal, CategoryStockGoal):
            totals = Counter()
            for item in listings:
                totals[item.category] += item.stock
            matched_rows = any(
                len(result.get("rows", [])) == len(totals)
                and all(isinstance(row, list) and len(row) == 2 for row in result["rows"])
                and dict(result["rows"]) == totals
                and (not goal.descending or [row[1] for row in result["rows"]] == sorted(totals.values(), reverse=True))
                for result in results
            )
            if not matched_rows:
                return False
            answer_lower = answer.lower()
            return all(
                category.lower() in answer_lower and re.search(rf"(?<!\d){stock}(?!\d)", answer)
                for category, stock in totals.items()
            )
        total = sum(item.stock for item in listings)
        figures = {int(value.replace(",", "")) for value in re.findall(r"\b\d[\d,]*\b", answer) if value.strip(",")}
        return total in figures and any(result.get("rows") == [[total]] for result in results)

    return verify


def verify_inventory_contract(storage, retail, principal, goals):
    from .task_contract import inventory_answer_matches

    async def verify(history):
        if principal.role != "merchant":
            return False
        targets = {goal.target_ref for goal in goals}
        with storage.connection() as conn:
            _, merchant = retail.snapshot(conn)
            expected = {item.listing_id: item.stock for item in merchant.all_listings() if item.listing_id in targets}
        if expected.keys() != targets:
            return False
        evidence = {}
        for result in _results(history, {"get_listings"}):
            if isinstance(listing := result.get("listing"), dict) and listing.get("listing_id") in targets:
                sku = listing["listing_id"]
                if type(listing.get("stock")) is not int or listing["stock"] != expected[sku]:
                    return False
                evidence[sku] = listing["stock"]
        return evidence == expected and inventory_answer_matches(history[-1].get("content", ""), expected)

    return verify


def verify_inventory_approval(conn, principal, tool, task, proposal):
    from .task_contract import current_inventory_reads

    if tool.read_effect is None:
        return set()
    goals = {goal.target_ref: goal for goal in task.goals if goal.status == "open" and goal.target_ref
             and goal.predicate.get("kind") == "inventory_stock" and "stock_below" in goal.predicate}
    current = tool.read_effect(conn, principal, {"skus": set(goals)})
    verified = set()
    for read in current_inventory_reads(task):
        goal = goals.get(read.target_ref)
        if goal is None or not read.evidence_id or read.target_ref not in current:
            continue
        before = read.condition["verified_stock"]
        if goal.id in proposal["goal_ids"]:
            if before < goal.predicate["stock_below"] and current[read.target_ref] == goal.predicate["target_stock"]:
                verified.add(goal.id)
        elif before >= goal.predicate["stock_below"] and current[read.target_ref] == before:
            verified.add(goal.id)
    return verified


def verify_catalog_name_lookup(storage, retail, principal):
    """Independent verifier for read-only catalog name lookup turns (X2): confirms matched SKU stocks against live snapshot and final answer."""
    from .task_contract import inventory_answer_matches

    async def verify(history):
        if not history or history[-1].get("role") != "assistant":
            return False
        matched: dict[str, int] = {}
        for result in _results(history, {"read_tool_page"}):
            lk = result.get("lookup")
            if isinstance(lk, dict) and lk.get("status") == "matched" and lk.get("listing_id") and type(lk.get("stock")) is int:
                matched[str(lk["listing_id"])] = lk["stock"]
        for result in _results(history, {"get_listings"}):
            if isinstance(listing := result.get("listing"), dict) and listing.get("listing_id") and type(listing.get("stock")) is int:
                matched[str(listing["listing_id"])] = listing["stock"]
        if not matched:
            return False
        with storage.connection() as conn:
            _, merchant = retail.snapshot(conn)
            live = {
                sku: int(merchant._inventory[sku]["stock"] if isinstance(merchant._inventory[sku], dict) else merchant._inventory[sku])
                for sku in matched if sku in merchant._inventory
            }
        if live != matched:
            return False
        return inventory_answer_matches(history[-1].get("content", ""), live)

    return verify
