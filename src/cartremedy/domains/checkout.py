"""Checkout bundle domain adapter: enforces find -> per-SKU cart -> get_cart -> checkout DAG & budget cap."""

import re

from ..runtime.state import PlanStep, TaskState

_BUDGET_RE = re.compile(
    r"(?:"
    r"(?:budget|max(?:imum)?|under|below|cap|limit|no more than|at most|不超过|最多|预算(?:上限|不超过|最多)?|总价(?:不超过|最多)?)\s*[:：]?\s*\$?\s*(\d+(?:\.\d{1,2})?)\s*(?:usd|dollars?|美元|美金|元)?"
    r"|"
    r"\$\s*(\d+(?:\.\d{1,2})?)"
    r")",
    re.I,
)
_NO_BUY_RE = re.compile(r"do not (?:buy|purchase|checkout|place(?: an)? order)|just recommend|only recommend|先别下单|不要下单|只推荐", re.I)


def extract_budget_cap_cents(text: str) -> int | None:
    """Extract an explicit user-stated total budget cap in integer cents, if any."""
    caps: list[int] = []
    for match in _BUDGET_RE.finditer(text or ""):
        raw = match.group(1) or match.group(2)
        if not raw:
            continue
        val = int(round(float(raw) * 100))
        if val > 0:
            caps.append(val)
    return min(caps) if caps else None


class CheckoutDomainAdapter:
    kind = "checkout_bundle"
    roles = frozenset({"shopping"})
    required_tools = frozenset({"find_products", "set_cart_quantity", "get_cart", "checkout"})
    allowed_tools = frozenset({"find_products", "get_product", "set_cart_quantity", "get_cart", "checkout"})

    def validate_goal(self, proposed, text: str, refs: set[str], source_refs: list[str], *, parent: TaskState | None = None) -> tuple[str | None, dict]:
        resource = proposed.resource or (source_refs[0] if len(source_refs) == 1 else None)
        if resource and resource not in refs:
            raise ValueError("goal_resource")
        if not resource and not proposed.lookup_query:
            # Allow unbound checkout_bundle goal only when source describes a search/bundle item
            if not proposed.source.strip():
                raise ValueError("checkout_resource_missing")
        user_cap = extract_budget_cap_cents(text)
        cap = proposed.max_total_cents
        if user_cap is not None and cap is not None and cap > user_cap:
            raise ValueError("checkout_cap_exceeds_user_budget")
        predicate: dict = {"kind": self.kind, "source_span": proposed.source}
        if proposed.quantity is not None:
            predicate["quantity"] = proposed.quantity
        if cap is not None:
            predicate["max_total_cents"] = cap
        elif user_cap is not None:
            predicate["user_budget_cap_cents"] = user_cap
        if proposed.lookup_query:
            predicate["lookup_query"] = proposed.lookup_query
        return resource, predicate

    def validate_step(self, step, goal, candidate_steps: list, allowed_reads: set[str], allowed_writes: set[str], text: str) -> tuple[str | None, dict]:
        if step.action not in self.allowed_tools:
            raise ValueError("checkout_action")
        resource = step.resource or step.product_id or (goal.target_ref if step.action in ("get_product", "set_cart_quantity") else None)
        if step.action == "set_cart_quantity":
            if _NO_BUY_RE.search(text or ""):
                raise ValueError("purchase_not_requested")
            if not resource:
                raise ValueError("unbound_write_resource")
            if goal.target_ref and resource != goal.target_ref:
                raise ValueError("step_resource")
            qty = step.quantity if step.quantity is not None else goal.predicate.get("quantity")
            if not isinstance(qty, int) or qty < 1:
                raise ValueError("checkout_quantity_missing")
            if not any(
                read.id in step.depends_on and read.action in ("find_products", "get_product")
                for read in candidate_steps
            ):
                raise ValueError("missing_product_read:set_cart_quantity step must include the get_product/find_products step id in depends_on")
            return resource, {"predicate": self.kind, "quantity": qty, "product_id": resource}

        if step.action == "checkout":
            if _NO_BUY_RE.search(text or ""):
                raise ValueError("purchase_not_requested")
            user_cap = extract_budget_cap_cents(text)
            cap = step.max_total_cents if step.max_total_cents is not None else goal.predicate.get("max_total_cents")
            if cap is None or int(cap) <= 0:
                raise ValueError("checkout_cap_missing")
            if user_cap is not None and int(cap) > user_cap:
                raise ValueError("checkout_cap_exceeds_user_budget")
            if not any(read.id in step.depends_on and read.action == "get_cart" for read in candidate_steps):
                raise ValueError("missing_cart_read:checkout step must include the get_cart step id in depends_on")
            return None, {"predicate": self.kind, "max_total_cents": int(cap)}

        # Read steps: find_products, get_product, get_cart
        if step.action == "get_product" and goal.target_ref and resource != goal.target_ref:
            raise ValueError("step_resource")
        return resource, {"predicate": self.kind}

    def validate_plan_post(self, goals: list, plan: list[PlanStep], refs: set[str], text: str) -> None:
        # If user explicitly forbids buying, no write steps are allowed
        if _NO_BUY_RE.search(text or "") and any(s.action_type in ("set_cart_quantity", "checkout") for s in plan):
            raise ValueError("purchase_not_requested")

    def observe_read(self, step: PlanStep, arguments: dict | None, result: dict) -> dict | None:
        if result.get("status") != "ok":
            return None
        data = result.get("data") or {}
        if step.action_type == "get_product":
            product = data.get("product") if isinstance(data.get("product"), dict) else data
            pid = str(product.get("product_id") or "").upper()
            if not pid:
                return None
            if step.target_ref and pid != step.target_ref.upper():
                return None
            price = product.get("price_cents")
            if price is None and product.get("price") is not None:
                price = int(round(float(product["price"]) * 100))
            return {
                "verified_fact": {
                    "kind": "product",
                    "resource": pid,
                    "price_cents": price,
                    "in_stock": bool(product.get("in_stock", True)),
                }
            }
        if step.action_type == "find_products":
            products = data.get("products")
            if not isinstance(products, list) or not products:
                return None
            return {"verified_fact": {"kind": "product_search", "count": len(products)}}
        if step.action_type == "get_cart":
            items = data.get("items")
            if not isinstance(items, list):
                return None
            summary = sorted(
                (str(it.get("product_id", "")).upper(), int(it.get("quantity", 0)))
                for it in items if isinstance(it, dict)
            )
            return {
                "verified_fact": {
                    "kind": "cart",
                    "items": summary,
                    "subtotal": data.get("subtotal"),
                }
            }
        return None

    def match_ready_effect(self, task: TaskState, tool_name: str, arguments: dict) -> PlanStep | None:
        if tool_name not in ("set_cart_quantity", "checkout"):
            return None
        completed = {s.id for s in task.plan if s.status == "completed"}
        ready = [
            s for s in task.plan
            if s.status == "pending" and s.action_type == tool_name and all(d in completed for d in s.dependency_ids)
        ]
        if not ready:
            return None
        if tool_name == "set_cart_quantity":
            pid = str(arguments.get("product_id") or "").upper()
            if not pid:
                return None
            # Strict resource binding: NEVER fall back to an unbound step
            matched = next((s for s in ready if s.target_ref and s.target_ref.upper() == pid), None)
            if matched is None:
                return None
            expected_qty = matched.condition.get("quantity")
            arg_qty = arguments.get("quantity")
            if expected_qty is not None:
                if arg_qty is None or int(arg_qty) != int(expected_qty):
                    return None
            return matched

        # checkout: fail closed if cap is missing on step condition or arguments, or arg_cap > cap
        step = ready[0]
        cap = step.condition.get("max_total_cents")
        arg_cap = arguments.get("max_total_cents")
        if cap is None or int(cap) <= 0:
            return None
        if arg_cap is None or int(arg_cap) <= 0 or int(arg_cap) > int(cap):
            return None
        return step
