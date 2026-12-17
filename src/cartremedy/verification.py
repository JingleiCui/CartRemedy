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
    """Strictly verify category-to-stock key-value binding, descending order, and total stock (rejects swapped numbers)."""
    lines = answer.splitlines()
    if expected_total is not None:
        total_ok = False
        for line in lines:
            if re.search(r"total|总库存|总计|合计|overall|sum", line, re.I):
                nums = [int(n.replace(",", "")) for n in re.findall(r"\b\d[\d,]*\b", line)]
                if expected_total in nums:
                    total_ok = True
                    break
        if not total_ok:
            return False

    if expected_categories is not None:
        positions: list[tuple[int, str, int]] = []
        for cat, count in expected_categories.items():
            cat_pat = re.compile(rf"(?<![\w-]){re.escape(cat)}(?![\w-])", re.I)
            matched_line = None
            for idx, line in enumerate(lines):
                if cat_pat.search(line):
                    rest = cat_pat.sub("", line)
                    nums = [int(n.replace(",", "")) for n in re.findall(r"\b\d[\d,]*\b", rest)]
                    if count in nums:
                        # Reject if another category's distinct count is the ONLY number or first number mismatched
                        if nums == [count] or (nums and nums[-1] == count):
                            matched_line = idx
                            break
            if matched_line is None:
                return False
            positions.append((matched_line, cat, count))
        if descending:
            ordered_by_pos = [count for _, _, count in sorted(positions, key=lambda x: x[0])]
            if ordered_by_pos != sorted(expected_categories.values(), reverse=True):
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
