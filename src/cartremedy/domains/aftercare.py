"""Aftercare domain adapter: enforces owned order, original/replacement SKU binding, condition confirmation, and fallback authorization."""

from ..runtime.state import PlanStep, TaskState


class AftercareDomainAdapter:
    kind = "aftercare_item"
    roles = frozenset({"shopping"})
    required_tools = frozenset({"list_orders", "get_product", "search_policy", "aftercare"})
    allowed_tools = frozenset({"list_orders", "get_order", "get_product", "search_policy", "aftercare"})

    def match_ready_effect(self, task: TaskState, tool_name: str, arguments: dict) -> PlanStep | None:
        if tool_name != "aftercare":
            return None
        completed = {s.id for s in task.plan if s.status == "completed"}
        ready = [
            s for s in task.plan
            if s.status == "pending" and s.action_type == "aftercare" and all(d in completed for d in s.dependency_ids)
        ]
        if not ready:
            return None

        order_id = str(arguments.get("order_id") or "")
        product_id = str(arguments.get("product_id") or "")
        replacement_id = str(arguments.get("replacement_id") or "")
        orig_cond = arguments.get("original_condition")
        refund_fallback = bool(arguments.get("refund_if_unavailable", False))

        for step in ready:
            cond = step.condition or {}
            exp_order = str(cond.get("order_id") or "")
            exp_prod = str(cond.get("product_id") or "")
            exp_repl = str(cond.get("replacement_id") or "")
            if exp_order and order_id != exp_order:
                continue
            if exp_prod and product_id != exp_prod:
                continue
            # Reject swapped original/replacement SKU
            if exp_repl and replacement_id and replacement_id != exp_repl:
                continue
            if exp_prod and replacement_id and replacement_id == exp_prod:
                continue
            # Reject unconfirmed original_condition when required
            if cond.get("original_condition_confirmed") is False or orig_cond is False:
                continue
            # Reject unauthorized fallback refund
            if refund_fallback and cond.get("allow_fallback_refund") is False:
                continue
            return step
        return None
