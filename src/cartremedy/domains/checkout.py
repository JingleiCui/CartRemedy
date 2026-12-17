"""Checkout bundle domain adapter: enforces find -> per-SKU cart -> get_cart -> checkout DAG & budget cap."""

from ..runtime.state import PlanStep, TaskState


class CheckoutDomainAdapter:
    kind = "checkout_bundle"
    roles = frozenset({"shopping"})
    required_tools = frozenset({"find_products", "set_cart_quantity", "get_cart", "checkout"})
    allowed_tools = frozenset({"find_products", "get_product", "set_cart_quantity", "get_cart", "checkout"})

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
            # Must match exact bound target_ref if any ready step is bound
            matched = next((s for s in ready if (s.target_ref or "").upper() == pid), None)
            if matched is not None:
                return matched
            return next((s for s in ready if not s.target_ref), None)

        # checkout: enforce max_total_cents cap if present on step condition
        step = ready[0]
        cap = step.condition.get("max_total_cents")
        arg_cap = arguments.get("max_total_cents")
        if cap is not None and arg_cap is not None and int(arg_cap) > int(cap):
            return None
        return step
