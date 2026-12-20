"""Aftercare domain adapter: enforces owned order, original/replacement SKU binding, condition confirmation, and fallback authorization."""

import re

from ..runtime.state import PlanStep, TaskState

_ORDER_RE = re.compile(r"\b(?:CR|ORD|ORDER)-[A-Z0-9]+\b|\bAR-\d{5}\b", re.I)
_FORBID_REFUND_RE = re.compile(r"(?:do not|don't|no|never)\s+refund|不要退款|禁止退款|不接受退款|仅换货不退", re.I)
_ALLOW_REFUND_RE = re.compile(r"refund\s+if\s+(?:out of stock|unavailable)|if\s+(?:out of stock|unavailable).*refund|缺货.*退|没货.*退|可退原款|退原款|refund\s+fallback", re.I)


class AftercareDomainAdapter:
    kind = "aftercare_item"
    roles = frozenset({"shopping"})
    required_tools = frozenset({"list_orders", "get_product", "search_policy", "aftercare"})
    allowed_tools = frozenset({"list_orders", "get_order", "get_product", "search_policy", "aftercare"})

    def validate_goal(self, proposed, text: str, refs: set[str], source_refs: list[str], *, parent: TaskState | None = None) -> tuple[str | None, dict]:
        resource = proposed.resource or (source_refs[0] if len(source_refs) == 1 else None)
        if resource and resource not in refs:
            raise ValueError("goal_resource")
        order_ids = {m.group(0).upper() for m in _ORDER_RE.finditer(text or "")}
        order_id = proposed.order_id.upper() if proposed.order_id else (next(iter(order_ids)) if len(order_ids) == 1 else None)
        if order_id and order_ids and order_id not in order_ids:
            raise ValueError("goal_order_id")
        replacement_id = proposed.replacement_id.upper() if proposed.replacement_id else None
        if replacement_id:
            if resource and replacement_id == resource.upper():
                raise ValueError("aftercare_same_replacement")
            if refs and replacement_id not in refs:
                raise ValueError("goal_replacement_resource")
        if proposed.allow_fallback_refund is True:
            if _FORBID_REFUND_RE.search(text or "") or not _ALLOW_REFUND_RE.search(text or ""):
                raise ValueError("unauthorized_fallback_refund")

        predicate: dict = {"kind": self.kind, "source_span": proposed.source}
        if order_id:
            predicate["order_id"] = order_id
        if resource:
            predicate["product_id"] = resource
        if replacement_id:
            predicate["replacement_id"] = replacement_id
        if proposed.requested_action:
            predicate["requested_action"] = proposed.requested_action
        if proposed.allow_fallback_refund is not None:
            predicate["allow_fallback_refund"] = proposed.allow_fallback_refund
        if proposed.original_condition_confirmed is not None:
            predicate["original_condition_confirmed"] = proposed.original_condition_confirmed
        return resource, predicate

    def validate_step(self, step, goal, candidate_steps: list, allowed_reads: set[str], allowed_writes: set[str], text: str) -> tuple[str | None, dict]:
        if step.action not in self.allowed_tools:
            raise ValueError("aftercare_action")
        if step.action == "aftercare":
            order_id = (step.order_id or goal.predicate.get("order_id") or "").upper()
            product_id = (step.product_id or step.resource or goal.target_ref or "").upper()
            replacement_id = (step.replacement_id or goal.predicate.get("replacement_id") or "").upper() or None
            action = step.requested_action or goal.predicate.get("requested_action")
            allow_fallback = (
                step.allow_fallback_refund
                if step.allow_fallback_refund is not None
                else goal.predicate.get("allow_fallback_refund")
            )
            orig_cond = (
                step.original_condition_confirmed
                if step.original_condition_confirmed is not None
                else goal.predicate.get("original_condition_confirmed")
            )
            if not order_id or not product_id or not action:
                raise ValueError("aftercare_write_missing_binding")
            if action == "exchange":
                if not replacement_id or replacement_id == product_id:
                    raise ValueError("aftercare_invalid_replacement")
            if allow_fallback is True and (_FORBID_REFUND_RE.search(text or "") or not _ALLOW_REFUND_RE.search(text or "")):
                raise ValueError("unauthorized_fallback_refund")
            if not any(read.id in step.depends_on and read.action in ("list_orders", "get_order") for read in candidate_steps):
                raise ValueError("missing_order_read:aftercare step must include the get_order/list_orders step id in depends_on")
            condition: dict = {
                "predicate": self.kind,
                "order_id": order_id,
                "product_id": product_id,
                "requested_action": action,
                "allow_fallback_refund": bool(allow_fallback) if allow_fallback is not None else False,
                "original_condition_confirmed": orig_cond,
            }
            if replacement_id:
                condition["replacement_id"] = replacement_id
            return product_id, condition

        # Read steps: list_orders, get_order, get_product, search_policy
        resource = step.resource
        if step.action == "get_order" and not resource:
            resource = goal.predicate.get("order_id")
        return resource, {"predicate": self.kind}

    def validate_plan_post(self, goals: list, plan: list[PlanStep], refs: set[str], text: str) -> None:
        return None

    def observe_read(self, step: PlanStep, arguments: dict | None, result: dict) -> dict | None:
        if result.get("status") != "ok":
            return None
        data = result.get("data") or {}
        if step.action_type == "get_order":
            order = data.get("order") if isinstance(data.get("order"), dict) else data
            oid = str(order.get("order_id") or "").upper()
            if not oid:
                return None
            if step.target_ref and oid != step.target_ref.upper():
                return None
            return {"verified_fact": {"kind": "order", "order_id": oid, "status": order.get("status")}}
        if step.action_type == "list_orders":
            orders = data.get("orders") if isinstance(data, dict) else (data if isinstance(data, list) else None)
            if not isinstance(orders, list) or not orders:
                return None
            oids = sorted(str(o.get("order_id", "")).upper() for o in orders if isinstance(o, dict) and o.get("order_id"))
            if step.target_ref and step.target_ref.upper() not in oids:
                return None
            return {"verified_fact": {"kind": "orders_list", "order_ids": oids}}
        if step.action_type == "get_product":
            product = data.get("product") if isinstance(data.get("product"), dict) else data
            pid = str(product.get("product_id") or "").upper()
            if not pid:
                return None
            if step.target_ref and pid != step.target_ref.upper():
                return None
            return {"verified_fact": {"kind": "product", "resource": pid, "in_stock": bool(product.get("in_stock", False))}}
        if step.action_type == "search_policy":
            hits = data.get("matches") or data.get("results") or data.get("chunks") or data.get("policies")
            if isinstance(hits, list) and hits:
                return {"verified_fact": {"kind": "policy", "count": len(hits)}}
            if isinstance(data, dict) and data.get("text"):
                return {"verified_fact": {"kind": "policy", "count": 1}}
            return None
        return None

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

        order_id = str(arguments.get("order_id") or "").upper()
        product_id = str(arguments.get("product_id") or "").upper()
        replacement_id = str(arguments.get("replacement_id") or "").upper()
        action = str(arguments.get("action") or "").lower()
        orig_cond = arguments.get("original_condition")
        refund_fallback = bool(arguments.get("refund_if_unavailable", False))
        if not order_id or not product_id or not action:
            return None

        for step in ready:
            cond = step.condition or {}
            exp_order = str(cond.get("order_id") or "").upper()
            exp_prod = str(cond.get("product_id") or "").upper()
            exp_repl = str(cond.get("replacement_id") or "").upper()
            exp_action = str(cond.get("requested_action") or "").lower()
            # Fail closed: step condition must bind order_id, product_id, and requested_action
            if not exp_order or not exp_prod or not exp_action:
                continue
            if order_id != exp_order or product_id != exp_prod or action != exp_action:
                continue
            if action == "exchange":
                if not exp_repl or not replacement_id or replacement_id != exp_repl or replacement_id == exp_prod:
                    continue
                if cond.get("original_condition_confirmed") is not True or orig_cond is not True:
                    continue
            else:
                if cond.get("original_condition_confirmed") is False or orig_cond is False:
                    continue
            # Fail closed on fallback refund authorization
            if refund_fallback and cond.get("allow_fallback_refund") is not True:
                continue
            return step
        return None
