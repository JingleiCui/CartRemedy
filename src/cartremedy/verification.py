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


class ExactCatalogFactGoal(Record):
    kind: Literal["exact_catalog_fact"]
    product_id: str = Field(pattern=r"^AR-[0-9]+(?:-[A-Z0-9]+)*$", max_length=80)
    requested_fields: list[Literal["price", "in_stock"]] = Field(min_length=1, max_length=2)


class CatalogCompareGoal(Record):
    kind: Literal["catalog_compare"]
    product_ids: list[str] = Field(min_length=2, max_length=4)


class CatalogLookupGoal(Record):
    kind: Literal["catalog_lookup"]
    required_fields: list[Literal["price", "in_stock"]] = Field(default_factory=lambda: ["price"], min_length=1, max_length=2)


class OrderLookupGoal(Record):
    kind: Literal["order_lookup"]
    latest: bool = False
    require_policy: bool = False
    order_id: str | None = Field(default=None, pattern=r"^CR-[A-Z0-9]{6,}$", max_length=80)


class AlertSubscribeGoal(Record):
    kind: Literal["alert_subscribe"]
    product_id: str = Field(pattern=r"^AR-[0-9]+(?:-[A-Z0-9]+)*$", max_length=80)
    condition: Literal["stock", "price"] | None = None
    max_cents: int | None = Field(default=None, ge=0, le=10_000_000)


class KnowledgePolicyGoal(Record):
    kind: Literal["knowledge_policy"]


class PendingApprovalGoal(Record):
    kind: Literal["pending_approvals"]


class StockTotalGoal(Record):
    kind: Literal["stock_total"]


class CategoryStockGoal(Record):
    kind: Literal["category_stock"]
    descending: bool = True


ReadGoal = Annotated[
    CatalogGoal | ExactCatalogFactGoal | CatalogCompareGoal | CatalogLookupGoal | OrderLookupGoal | AlertSubscribeGoal | KnowledgePolicyGoal | PendingApprovalGoal | StockTotalGoal | CategoryStockGoal,
    Field(discriminator="kind"),
]

_WRITE_INTENT = re.compile(
    r"(?:买一|购买|下单|结账|加入购物车|购物车|换成|换货|退货|退款|取消订单|补货|调价|促销|营销|提案|审核|确认再|方案)"
    r"|\b(?:buy|purchase|checkout|order|add to cart|exchange|refund|return|cancel|restock|update|propose|approve|campaign)\b"
    r"|\b(?:change|set)\b.{0,40}\b(?:price|pricing)\b",
    re.IGNORECASE,
)
_NEGATED_WRITE_CLAUSE = re.compile(
    r"(?:do not|don't|never)\s+[^.;!?\n]{0,120}?"
    r"(?:buy|purchase|checkout|order|add to cart|exchange|refund|return|cancel|restock|update|propose|approve|campaign|cart)"
    r"[^.;!?\n]*"
    r"|(?:不要|禁止)[^。！？\n]{0,40}?(?:购买|买|加入购物车|购物车|退款|换货|退货|补货|调价|下单|结账)[^。！？\n]*",
    re.IGNORECASE,
)
_POLICY_NOUN_RE = re.compile(
    r"\b(?:return|refund|exchange)\s+(?:window|policy|policies|conditions?)\b"
    r"|退货政策|退款政策|换货政策|退货窗口",
    re.IGNORECASE,
)
_READ_NOUN_RE = re.compile(
    r"\b(?:recent|latest|my|shopper|placed)\s+orders?(?:\s+status)?\b"
    r"|\border\s+status\b"
    r"|\b(?:restock|stock|price)[- ]alerts?\b"
    r"|到货提醒|降价提醒",
    re.IGNORECASE,
)

_PRICE_RE = re.compile(
    r"(?:\$\s*(\d[\d,]*(?:\.\d{1,2})?))|(?:(\d[\d,]*(?:\.\d{1,2})?)\s*(?:美元|USD\b))",
    re.IGNORECASE,
)


_SKU_RE = re.compile(r"(?<![\w-])AR-[0-9]+(?:-[A-Z0-9]+)*(?![\w-])", re.IGNORECASE)
_ORDER_ID_RE = re.compile(r"\bCR-[A-Z0-9]{6,}\b", re.IGNORECASE)
_STOCK_RE = re.compile(r"\b(?:out of stock|not in stock|in[- ]stock)\b|无现货|缺货|有现货", re.IGNORECASE)
_ORDER_STATUSES = ("processing", "delivered", "cancelled", "canceled", "shipped", "refunded", "returned")


def has_write_intent(text: str) -> bool:
    stripped = _READ_NOUN_RE.sub(" ", _POLICY_NOUN_RE.sub(" ", _NEGATED_WRITE_CLAUSE.sub(" ", text)))
    return bool(_WRITE_INTENT.search(stripped))


def needs_proposal_nudge(text: str) -> bool:
    """Write-proposal self-check is only for actual write effects, not domain keywords."""
    from .intent import classify_effect_level

    return classify_effect_level(text) == "write"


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
        from .context import text_budget

        parsed_budget = text_budget(text)
        if parsed_budget is not None:
            limits.append(parsed_budget)
        asks_catalog = any(
            marker in lowered
            for marker in ("现货", "可买", "商品", "价格", "推荐", "in stock", "in-stock", "available", "recommend", "price")
        )
        if limits and asks_catalog:
            return CatalogGoal(kind="catalog", max_price_cents=min(limits), in_stock=True)
        skus = {match.upper() for match in _SKU_RE.findall(text)}
        fields = []
        if re.search(r"price|how much|价格|多少钱", lowered):
            fields.append("price")
        if re.search(r"in stock|out of stock|availability|库存|现货|缺货|\bstock\b", lowered):
            fields.append("in_stock")
        if re.search(r"\b(?:alert|subscribe|notification)\b|提醒", lowered):
            if len(skus) == 1:
                condition = None
                max_cents = None
                if re.search(r"\b(?:restock|stock|in[- ]stock)\b|到货", lowered):
                    condition = "stock"
                elif re.search(r"\bprice\b|降价|\$", lowered) or _PRICE_RE.search(text):
                    condition = "price"
                    match = _PRICE_RE.search(text)
                    if match:
                        raw = next(group for group in match.groups() if group)
                        max_cents = int(round(float(raw.replace(",", "")) * 100))
                return AlertSubscribeGoal(
                    kind="alert_subscribe", product_id=next(iter(skus)),
                    condition=condition, max_cents=max_cents,
                )
            return None
        if re.search(r"order status|recent order|latest order|my order|订单", lowered):
            order_ids = [match.upper() for match in _ORDER_ID_RE.findall(text)]
            return OrderLookupGoal(
                kind="order_lookup",
                latest=bool(re.search(r"most recent|recent order|latest order|最近|最新", lowered)),
                require_policy=bool(re.search(r"policy|政策", lowered)),
                order_id=order_ids[0] if len(order_ids) == 1 else None,
            )
        if len(skus) == 1 and fields:
            return ExactCatalogFactGoal(kind="exact_catalog_fact", product_id=next(iter(skus)), requested_fields=fields)
        if len(skus) >= 2 and re.search(r"compar|description|描述|比较", lowered):
            return CatalogCompareGoal(kind="catalog_compare", product_ids=sorted(skus))
        if asks_catalog:
            required = ["price"]
            if re.search(r"in[- ]stock|out of stock|availability|库存|现货|缺货|\bstock\b", lowered):
                required.append("in_stock")
            return CatalogLookupGoal(kind="catalog_lookup", required_fields=required)
        if re.search(r"knowledge base|search_knowledge|知识库", lowered) or (
            re.search(r"\bpolicy\b|政策", lowered)
            and re.search(r"return window|refund|退货窗口|退款政策|退货政策", lowered)
        ):
            return KnowledgePolicyGoal(kind="knowledge_policy")
        return None
    if principal.role == "merchant":
        if re.search(r"pending approvals?|waiting for my approval|待审|待审批", lowered):
            return PendingApprovalGoal(kind="pending_approvals")
        if re.search(r"order|fulfillment|订单", lowered):
            order_ids = [match.upper() for match in _ORDER_ID_RE.findall(text)]
            return OrderLookupGoal(
                kind="order_lookup",
                latest=bool(re.search(r"most recent|recent|latest|最近|最新", lowered)),
                order_id=order_ids[0] if len(order_ids) == 1 else None,
            )
        if re.search(
            r"(?:每个.*类目|按类目).*(?:库存|stock)|(?:stock|inventory).*by category"
            r"|(?:each|every|per).{0,24}categor|(?:categor(?:y|ies)).{0,48}(?:stock|inventory)"
            r"|(?:stock|inventory).{0,48}categor",
            lowered,
        ):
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


def _order_status_bound(answer: str, order_id: str, status) -> bool:
    live_status = str(status or "").casefold()
    if not order_id or not live_status:
        return False
    text = answer.casefold()
    oid = order_id.casefold()
    start = 0
    while True:
        idx = text.find(oid, start)
        if idx < 0:
            return False
        rest = text[idx + len(oid):]
        next_order = _ORDER_ID_RE.search(rest)
        window = rest[: next_order.start() if next_order else 80]
        found = [token for token in _ORDER_STATUSES if re.search(rf"\b{token}\b", window)]
        if found and found[0] == live_status:
            return True
        start = idx + len(oid)


_DAY_WINDOW_RE = re.compile(r"\b(\d+)\s*-?\s*days?\b", re.IGNORECASE)
_POLICY_STOPWORDS = {
    "about", "allows", "current", "days", "policy", "return", "returns", "root",
    "synthetic", "that", "the", "this", "window", "with", "your",
}


def _knowledge_chunks(history) -> list[dict]:
    chunks = []
    for result in _results(history, {"search_knowledge"}):
        items = result.get("chunks") or []
        if isinstance(items, list):
            chunks.extend(item for item in items if isinstance(item, dict) and item.get("text"))
    return chunks


def _knowledge_policy_bound(history, answer: str) -> bool:
    chunks = _knowledge_chunks(history)
    if not chunks:
        return False
    current_chunks = [
        chunk for chunk in chunks
        if "current" in str(chunk.get("text") or "").casefold()
    ] or chunks
    retrieved_text = " ".join(str(chunk.get("text") or "") for chunk in chunks)
    current_text = " ".join(str(chunk.get("text") or "") for chunk in current_chunks)
    retrieved_days = {int(match.group(1)) for match in _DAY_WINDOW_RE.finditer(retrieved_text)}
    current_days = {int(match.group(1)) for match in _DAY_WINDOW_RE.finditer(current_text)}
    answer_days = {int(match.group(1)) for match in _DAY_WINDOW_RE.finditer(answer)}
    lowered = answer.casefold()
    if current_days and not (answer_days & current_days):
        return False
    if answer_days - retrieved_days:
        return False
    if not any(token in lowered for token in ("policy", "return")):
        return False
    subjects = {
        token for token in re.findall(r"[a-z]{5,}", current_text.casefold())
        if token not in _POLICY_STOPWORDS
    }
    if subjects and not any(token in lowered for token in subjects):
        return False
    if "stage a refund" in lowered or "your order id" in lowered:
        return False
    if "ar-1301" in lowered and "ar-1304" in lowered and "compar" in lowered:
        return False
    return True


def _stock_token_in_stock(value: str) -> bool:
    return value.lower().replace("-", " ") in {"in stock", "有现货"}


def _pending_approvals_bound(history, answer: str, storage, retail, principal) -> bool:
    from .proposal_views import list_filtered_proposals, pending_approval_tool_view

    pages = list(_results(history, {"list_pending_approvals"}))
    if not pages:
        return False
    observed = []
    saw_terminal_page = False
    for page in pages:
        view = page if "proposals" in page else pending_approval_tool_view(page)
        observed.extend(view.get("proposals") or [])
        if not view.get("next_cursor"):
            saw_terminal_page = True
    if not saw_terminal_page:
        return False
    live = pending_approval_tool_view(list_filtered_proposals(
        storage, principal, backend="retail", status="actionable", limit=100, cursor=None,
    ))
    live_rows = live["proposals"]
    if live.get("next_cursor"):
        return False
    live_ids = {row["proposal_id"] for row in live_rows}
    observed_ids = {row.get("proposal_id") for row in observed}
    if observed_ids != live_ids:
        return False
    if not live_rows:
        return bool(re.search(r"\b0\b|no pending|none|没有|零", answer, re.IGNORECASE))
    if re.search(r"\b0\b pending|no pending approvals|there are 0", answer, re.IGNORECASE):
        return False
    live_by_id = {row["proposal_id"]: row for row in live_rows}
    for proposal_id, row in live_by_id.items():
        if proposal_id not in answer:
            return False
        window_start = answer.find(proposal_id)
        window = answer[window_start: window_start + 160]
        if str(row.get("action") or "") not in window:
            return False
        if not any(sku in window for sku in row.get("skus") or []):
            return False
        if "pending" not in window.casefold() and "待审" not in window:
            return False
    mentioned = set(re.findall(r"\b[0-9a-f]{32}\b", answer))
    if mentioned - live_ids:
        return False
    return True


def _policy_source_bound(history, answer: str) -> bool:
    answer_lower = answer.casefold()
    retrieved = []
    for result in _results(history, {"search_policy", "retrieve_policy"}):
        policies = result.get("policies") or result.get("matches") or result.get("results") or []
        if not isinstance(policies, list):
            continue
        for item in policies:
            if not isinstance(item, dict):
                continue
            source = str(item.get("source") or "")
            if not source:
                policy_id = item.get("policy_id") or item.get("id")
                source = f"retail:policy:{policy_id}" if policy_id else ""
            retrieved.append((source, item.get("version")))
    if not retrieved:
        return False
    for source, version in retrieved:
        if not source or source.casefold() not in answer_lower:
            continue
        if version is None or str(version).casefold() in answer_lower:
            return True
    return False


def business_goal(goal, storage, retail, principal):
    async def verify(history):
        from .adapters.commerce import cents

        answer = history[-1].get("content", "")
        if isinstance(goal, KnowledgePolicyGoal):
            if principal.role != "shopping":
                return False
            return _knowledge_policy_bound(history, answer if isinstance(answer, str) else "")
        if isinstance(goal, PendingApprovalGoal):
            if principal.role != "merchant":
                return False
            return _pending_approvals_bound(history, answer if isinstance(answer, str) else "", storage, retail, principal)
        if isinstance(goal, AlertSubscribeGoal):
            if principal.role != "shopping" or goal.condition not in {"stock", "price"}:
                return False
            if goal.condition == "price" and goal.max_cents is None:
                return False
            if goal.condition == "stock" and goal.max_cents is not None:
                return False
            subscription_ids = []
            for result in _results(history, {"subscribe_alert"}):
                subscription_id = result.get("subscription_id")
                if subscription_id and (result.get("status") == "subscribed" or subscription_id):
                    subscription_ids.append(str(subscription_id))
            if not subscription_ids:
                return False
            from .events import RetailEvents
            subs = {item.get("id"): item for item in RetailEvents(storage, retail).subscriptions(principal)}
            for subscription_id in subscription_ids:
                live = subs.get(subscription_id)
                if (
                    live
                    and live.get("product_id") == goal.product_id
                    and live.get("condition") == goal.condition
                    and live.get("max_cents") == goal.max_cents
                    and live.get("active")
                    and live.get("owner") in {None, principal.actor_id}
                ):
                    return True
            return False
        if isinstance(goal, OrderLookupGoal):
            answer_text = history[-1].get("content", "")
            orders = []
            for result in _results(history, {"list_orders", "get_order", "list_store_orders", "get_store_order"}):
                if isinstance(result.get("orders"), list):
                    orders.extend(item for item in result["orders"] if isinstance(item, dict))
                elif result.get("order_id"):
                    orders.append(result)
                elif isinstance(result.get("order"), dict):
                    orders.append(result["order"])
            if not orders:
                return False
            with storage.connection() as conn:
                if principal.role == "shopping":
                    live = retail.orders(conn, principal)
                else:
                    from .adapters.merchant import MerchantOperations
                    live = MerchantOperations(retail).orders(conn, principal, {}).get("orders") or []
            live_ids = {item["order_id"]: item for item in live}
            tool_ids = {item.get("order_id") for item in orders if item.get("order_id") in live_ids}
            target_id = goal.order_id
            if goal.latest:
                newest = max(live, key=lambda item: (str(item.get("placed_at") or ""), item["order_id"]))
                if target_id and target_id != newest["order_id"]:
                    return False
                target_id = newest["order_id"]
            if target_id:
                if target_id not in live_ids or target_id not in tool_ids:
                    return False
                if not _order_status_bound(answer_text, target_id, live_ids[target_id].get("status")):
                    return False
            else:
                matched = [
                    item for item in orders
                    if item.get("order_id") in live_ids
                    and _order_status_bound(answer_text, item["order_id"], live_ids[item["order_id"]].get("status"))
                ]
                if not matched:
                    return False
            if goal.require_policy:
                return _policy_source_bound(history, answer_text)
            return True
        if isinstance(goal, CatalogCompareGoal):
            if principal.role != "shopping":
                return False
            quotes: dict[str, dict] = {}
            for result in _results(history, {"find_products", "recommend_products", "get_product"}):
                items = result.get("products", [result, *result.get("variants", [])])
                for item in items:
                    if isinstance(item, dict) and isinstance(sku := item.get("product_id"), str):
                        quotes[sku] = item
            if any(sku not in quotes or not quotes[sku].get("short_description") for sku in goal.product_ids):
                return False
            with storage.connection() as conn:
                live = {sku: retail.product(conn, sku) for sku in goal.product_ids}
            for sku in goal.product_ids:
                current = live[sku]
                observed = quotes[sku]
                if not current or observed.get("short_description") != current.get("short_description"):
                    return False
                if sku not in answer or current["short_description"] not in answer:
                    return False
            return True
        if isinstance(goal, (CatalogGoal, ExactCatalogFactGoal, CatalogLookupGoal)):
            if principal.role != "shopping":
                return False
            quotes: dict[str, list[dict]] = {}
            for result in _results(history, {"find_products", "recommend_products", "get_product"}):
                items = result.get("products", [result, *result.get("variants", [])])
                for item in items:
                    if isinstance(item, dict) and isinstance(sku := item.get("product_id"), str):
                        quotes.setdefault(sku, []).append(item)
            if not quotes:
                return False
            with storage.connection() as conn:
                live = {sku: retail.product(conn, sku) for sku in quotes}
            if isinstance(goal, ExactCatalogFactGoal):
                mentioned = {sku.upper() for sku in _SKU_RE.findall(answer)}
                if mentioned != {goal.product_id.upper()} or goal.product_id not in quotes:
                    return False
                current = live.get(goal.product_id)
                observed = quotes[goal.product_id][-1]
                if not current:
                    return False
                price = cents(current["price"])
                prices = {cents(Decimal((m.group(1) or m.group(2)).replace(",", ""))) for m in _PRICE_RE.finditer(answer)}
                availability = {_stock_token_in_stock(value) for value in _STOCK_RE.findall(answer)}
                required_fields = set(goal.requested_fields)
                if "price" in required_fields and prices != {price}:
                    return False
                if "in_stock" in required_fields and availability != {current["in_stock"]}:
                    return False
                if "price" in required_fields and (observed.get("price") is None or cents(observed["price"]) != price):
                    return False
                if "in_stock" in required_fields and observed.get("in_stock") is not current["in_stock"]:
                    return False
                return True
            confirmed = set()
            unbound_prices: set[int] = set()
            unbound_stock: set[bool] = set()
            for part in re.split(r"[;；。\n]+|(?<=[.!?])\s+", answer):
                explicit = {sku.upper() for sku in _SKU_RE.findall(part)}
                if explicit - quotes.keys():
                    return False
                named = {sku for sku, item in live.items() if item and item["title"].casefold() in part.casefold()}
                targets = explicit or named
                prices = {cents(Decimal((m.group(1) or m.group(2)).replace(",", ""))) for m in _PRICE_RE.finditer(part)}
                availability = {_stock_token_in_stock(value) for value in _STOCK_RE.findall(part)}
                if not targets:
                    unbound_prices.update(prices)
                    unbound_stock.update(availability)
                    continue
                if len(targets) != 1:
                    return False
                sku = next(iter(targets))
                current = live[sku]
                if not current:
                    return False
                price = cents(current["price"])
                if prices and prices != {price} or availability and availability != {current["in_stock"]}:
                    return False
                if isinstance(goal, CatalogGoal):
                    if not prices or not current["in_stock"] or price > goal.max_price_cents:
                        return False
                    required_fields = {"price"}
                elif isinstance(goal, CatalogLookupGoal):
                    required_fields = set(goal.required_fields or ["price"])
                    if "price" in required_fields and not prices:
                        return False
                    if "in_stock" in required_fields and not availability:
                        return False
                    if "in_stock" in required_fields and current["in_stock"] is not True:
                        return False
                else:
                    if sku != goal.product_id:
                        return False
                    required_fields = set(goal.requested_fields)
                    if ("price" in required_fields and not prices
                            or "in_stock" in required_fields and not availability):
                        return False
                observed = quotes[sku][-1]
                if "price" in required_fields and (observed.get("price") is None or cents(observed["price"]) != price):
                    return False
                if "in_stock" in required_fields and observed.get("in_stock") is not current["in_stock"]:
                    return False
                confirmed.add(sku)
            if not confirmed:
                return False
            confirmed_prices = {cents(live[sku]["price"]) for sku in confirmed}
            confirmed_stock = {live[sku]["in_stock"] for sku in confirmed}
            if unbound_prices and unbound_prices != confirmed_prices:
                return False
            if unbound_stock and unbound_stock != confirmed_stock:
                return False
            return True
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


def verify_domain_approval(conn, principal, tool, task, proposal, data=None):
    """Dispatch independent post-approval effect verification across all registered write domains."""
    if tool.name == "manage_inventory":
        return verify_inventory_approval(conn, principal, tool, task, proposal)

    if tool.name == "set_cart_quantity":
        args = proposal.get("arguments") or {}
        pid = str(args.get("product_id") or "")
        qty = args.get("quantity")
        row = conn.execute(
            "SELECT quantity FROM cart_lines WHERE owner = ? AND product_id = ?",
            (principal.actor_id, pid),
        ).fetchone()
        if qty == 0:
            ok = row is None
        else:
            ok = row is not None and int(row["quantity"]) == int(qty)
        if not ok:
            return set()
        # Only satisfy per-SKU cart goal if NO checkout step remains pending
        has_pending_checkout = any(s.action_type == "checkout" and s.status == "pending" for s in task.plan)
        if has_pending_checkout:
            return set()
        return {g.id for g in task.goals if g.status == "open" and g.id in (proposal.get("goal_ids") or [])}

    if tool.name == "checkout":
        from .adapters.commerce import cents

        if not isinstance(data, dict) or not data.get("order_id"):
            return set()
        order_id = str(data["order_id"])
        row = conn.execute(
            "SELECT body FROM retail_state WHERE kind = 'order' AND id = ? AND owner = ?",
            (order_id, principal.actor_id),
        ).fetchone()
        if not row:
            return set()
        order = json.loads(row["body"])
        if order.get("status") != "processing":
            return set()
        cap = (proposal.get("arguments") or {}).get("max_total_cents")
        if cap is None or cents(order["total"]) > int(cap):
            return set()
        cart_left = conn.execute("SELECT COUNT(*) AS n FROM cart_lines WHERE owner = ?", (principal.actor_id,)).fetchone()
        if cart_left and int(cart_left["n"]) != 0:
            return set()
        # Check every planned set_cart_quantity SKU+qty is present in the placed order
        expected_lines: dict[str, int] = {}
        for step in task.plan:
            if step.action_type == "set_cart_quantity" and step.status != "skipped" and step.target_ref:
                q = step.condition.get("quantity")
                if isinstance(q, int) and q > 0:
                    expected_lines[step.target_ref.upper()] = q
        actual_lines = {
            str(item["product_id"]).upper(): int(item["quantity"])
            for item in order.get("items", [])
        }
        if expected_lines and any(actual_lines.get(sku) != qty for sku, qty in expected_lines.items()):
            return set()
        return {
            g.id for g in task.goals
            if g.status == "open" and isinstance(g.predicate, dict) and g.predicate.get("kind") == "checkout_bundle"
        }

    if tool.name == "aftercare":
        if not isinstance(data, dict) or not isinstance(data.get("aftercare"), dict):
            return set()
        ac = data["aftercare"]
        order_id = str(ac.get("order_id") or "")
        product_id = str(ac.get("product_id") or "")
        key = f"{order_id}:{product_id}"
        row = conn.execute(
            "SELECT body FROM retail_state WHERE kind = 'aftercare' AND id = ? AND owner = ?",
            (key, principal.actor_id),
        ).fetchone()
        if not row:
            return set()
        stored = json.loads(row["body"])
        args = proposal.get("arguments") or {}
        if stored.get("order_id") != args.get("order_id") or stored.get("product_id") != args.get("product_id"):
            return set()
        req_action = args.get("action")
        actual_action = stored.get("action")
        if actual_action != req_action:
            if not (req_action == "exchange" and actual_action == "refund" and args.get("refund_if_unavailable")):
                return set()
        return {
            g.id for g in task.goals
            if g.status == "open" and isinstance(g.predicate, dict) and g.predicate.get("kind") == "aftercare_item"
        }

    return set()


def analytics_answer_matches(answer: str, *, expected_total: int | None, expected_categories: dict[str, int] | None, descending: bool = True) -> bool:
    """Strictly verify category-to-stock key-value binding, descending order (allowing ties), and total stock via shared pure parser."""
    from .strict_scoring import parse_analytics_report, verify_analytics_order

    known = set(expected_categories.keys()) if expected_categories else None
    parsed = parse_analytics_report(answer, known_categories=known)
    if parsed["duplicate_categories"] or parsed["unknown_categories"] or parsed["conflicting_totals"]:
        return False
    if expected_total is not None and parsed["reported_total_stock"] != expected_total:
        return False
    if expected_categories is not None:
        if parsed["reported_category_stocks"] != expected_categories:
            return False
        if not verify_analytics_order(
            parsed["reported_order"],
            parsed["reported_category_stocks"],
            order_policy="stock_desc" if descending else "unordered",
            tie_break="none",
        ):
            return False
    return True


def verify_analytics_contract(storage, retail, principal, goals):
    """Independent verifier for multi-metric analytics_stock contracts."""
    async def verify(history):
        if principal.role != "merchant" or not history or history[-1].get("role") != "assistant":
            return False
        metrics = {g.predicate.get("metric") for g in goals if isinstance(g.predicate, dict) and g.predicate.get("kind") == "analytics_stock"}
        if not metrics:
            return False
        results = list(_results(history, {"analyze_sales"}))
        if not results:
            return False
        with storage.connection() as conn:
            _, merchant = retail.snapshot(conn)
            listings = merchant.all_listings()
        total = sum(item.stock for item in listings)
        cat_totals = Counter()
        for item in listings:
            cat_totals[item.category] += item.stock
        expected_total = total if "total_stock" in metrics else None
        expected_cats = dict(cat_totals) if "category_stock" in metrics else None
        desc = any(
            g.predicate.get("metric") == "category_stock" and g.predicate.get("sort_order", "desc") == "desc"
            for g in goals if isinstance(g.predicate, dict)
        )
        # Verify tool results actually observed the real values (not guessed)
        if expected_total is not None:
            has_total_row = any(
                any(expected_total in row for row in (r.get("rows") or []) if isinstance(row, list))
                for r in results
            )
            has_cat_sum = any(
                isinstance(r.get("rows"), list)
                and len(r["rows"]) == len(cat_totals)
                and all(isinstance(row, list) and len(row) == 2 and isinstance(row[1], int) for row in r["rows"])
                and sum(row[1] for row in r["rows"]) == expected_total
                for r in results
            )
            if not (has_total_row or has_cat_sum):
                return False
        if expected_cats is not None:
            has_cat_rows = any(
                isinstance(r.get("rows"), list)
                and len(r["rows"]) == len(cat_totals)
                and all(isinstance(row, list) and len(row) == 2 for row in r["rows"])
                and dict(r["rows"]) == cat_totals
                for r in results
            )
            if not has_cat_rows:
                return False
        return analytics_answer_matches(
            history[-1].get("content", ""),
            expected_total=expected_total,
            expected_categories=expected_cats,
            descending=desc,
        )

    return verify


def extract_requested_catalog_targets(request_text: str, listings: list[dict]) -> set[str]:
    """Resolve all distinct requested catalog listing IDs mentioned by SKU or unique product name in request_text."""
    from .domains.inventory import _norm, _tokens
    from .intent import extract_target_refs

    targets = set(extract_target_refs(request_text or ""))
    req_norm = _norm(request_text or "")
    req_toks = _tokens(req_norm)
    if not req_toks or not listings:
        return targets

    # Match any listing whose distinctive non-brand title tokens (at least 2 tokens) appear in the request text
    generic = {"acme", "with", "and", "the", "for", "set", "pack", "inch", "bar", "forged", "steam", "wand", "piece", "pc"}
    for item in listings:
        lid = str(item.get("listing_id") or item.get("product_id") or "").upper()
        title = str(item.get("title") or "")
        if not lid or not title:
            continue
        title_toks = _tokens(title) - generic
        overlap = title_toks & req_toks
        # Require >= 2 distinctive title tokens matching (e.g. {"espresso", "machine"} or {"chef", "knife"})
        if len(overlap) >= 2:
            targets.add(lid)
    return targets


def verify_catalog_name_lookup(storage, retail, principal, *, request_text: str | None = None, expected_names: list[str] | None = None):
    """Independent verifier for read-only catalog name lookup turns (X2/T22.8): requires complete target set, live match, and exact answer binding."""
    from .domains.inventory import lookup_catalog_entries
    from .task_contract import inventory_answer_matches

    async def verify(history):
        if not history or history[-1].get("role") != "assistant":
            return False
        matched: dict[str, int] = {}
        for result in _results(history, {"read_tool_page"}):
            lk = result.get("lookup")
            if isinstance(lk, dict) and lk.get("status") == "matched" and lk.get("listing_id") and type(lk.get("stock")) is int:
                matched[str(lk["listing_id"]).upper()] = lk["stock"]
        for result in _results(history, {"get_listings"}):
            if isinstance(listing := result.get("listing"), dict) and listing.get("listing_id") and type(listing.get("stock")) is int:
                matched[str(listing["listing_id"]).upper()] = listing["stock"]
        if not matched:
            return False
        with storage.connection() as conn:
            _, merchant = retail.snapshot(conn)
            all_listings = [
                {"listing_id": item.listing_id, "title": item.title, "stock": item.stock}
                for item in merchant.all_listings()
            ]
            required_skus: set[str] = set()
            if expected_names:
                for name in expected_names:
                    res = lookup_catalog_entries(all_listings, name)
                    if res.get("status") != "matched":
                        return False
                    required_skus.add(str(res["listing_id"]).upper())
            elif request_text:
                required_skus = extract_requested_catalog_targets(request_text, all_listings)
            if required_skus and not required_skus.issubset(matched.keys()):
                return False
            check_skus = required_skus or set(matched.keys())
            live = {
                sku: int(merchant._inventory[sku]["stock"] if isinstance(merchant._inventory[sku], dict) else merchant._inventory[sku])
                for sku in check_skus if sku in merchant._inventory
            }
        if len(live) != len(check_skus):
            return False
        if any(matched.get(sku) != count for sku, count in live.items()):
            return False
        return inventory_answer_matches(history[-1].get("content", ""), live)

    return verify
