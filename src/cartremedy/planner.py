"""Lightweight DAG task planner and local replanning over typed PlanSteps."""

import re

from .runtime.state import Constraint, Goal, PlanStep


def validate_dag(steps: list[PlanStep]) -> None:
    by_id = {step.id: step for step in steps}
    if len(by_id) != len(steps):
        raise ValueError("duplicate_step_id")
    for step in steps:
        for dep in step.dependency_ids:
            if dep not in by_id:
                raise ValueError(f"missing_dependency:{dep}")
    visiting: set[str] = set()
    visited: set[str] = set()

    def dfs(step_id: str) -> None:
        if step_id in visiting:
            raise ValueError("cycle_detected")
        if step_id in visited:
            return
        visiting.add(step_id)
        for dep in by_id[step_id].dependency_ids:
            dfs(dep)
        visiting.remove(step_id)
        visited.add(step_id)

    for step_id in by_id:
        dfs(step_id)


def ready_steps(steps: list[PlanStep]) -> list[PlanStep]:
    validate_dag(steps)
    completed = {step.id for step in steps if step.status == "completed"}
    return [
        step for step in steps
        if step.status == "pending" and all(dep in completed for dep in step.dependency_ids)
    ]


def _arg_target(arguments: dict | None) -> str:
    if not isinstance(arguments, dict):
        return ""
    for key in ("target", "listing_id", "product_id", "sku", "order_id", "incident_id"):
        if arguments.get(key):
            return str(arguments[key])
    return ""


def _step_key(step: PlanStep) -> tuple[str, str]:
    target = str(
        step.condition.get("target")
        or step.condition.get("listing_id")
        or step.condition.get("product_id")
        or step.condition.get("sku")
        or step.condition.get("order_id")
        or ""
    )
    return (step.action_type, target)


def check_dependencies(steps: list[PlanStep], tool_name: str, arguments: dict | None = None) -> dict | None:
    """Enforce DAG prerequisites before executing a high-risk action tool."""
    if not steps:
        return None
    by_id = {step.id: step for step in steps}
    completed = {step.id for step in steps if step.status == "completed"}
    arg_target = _arg_target(arguments)
    candidates = [s for s in steps if s.status == "pending" and s.action_type == tool_name]
    if not candidates:
        return None
    matched = None
    if arg_target:
        matched = next((s for s in candidates if _step_key(s)[1] == arg_target), None)
    if matched is None:
        matched = next((s for s in candidates if not _step_key(s)[1]), candidates[0])
    missing = [dep for dep in matched.dependency_ids if dep not in completed]
    if not missing:
        return None
    req_actions = [by_id[dep].action_type for dep in missing if dep in by_id]
    return {
        "status": "prerequisite_unmet",
        "step_id": matched.id,
        "action_type": tool_name,
        "missing_dependencies": missing,
        "required_actions": req_actions,
        "message": f"Complete prerequisite step(s) {req_actions} before calling {tool_name}.",
    }


def advance_step_on_read(steps: list[PlanStep], tool_name: str, arguments: dict | None, result: dict) -> tuple[list[PlanStep], str | None]:
    """Advance a matching ready read step to completed only on successful live read results."""
    if not steps or result.get("status") != "ok":
        return steps, None
    completed = {step.id for step in steps if step.status == "completed"}
    arg_target = _arg_target(arguments)
    ready_matches = [
        s for s in steps
        if s.status == "pending" and s.action_type == tool_name and all(d in completed for d in s.dependency_ids)
    ]
    if not ready_matches:
        return steps, None
    chosen = next((s for s in ready_matches if arg_target and _step_key(s)[1] == arg_target), ready_matches[0])
    updated = [
        s.model_copy(update={"status": "completed"}) if s.id == chosen.id else s
        for s in steps
    ]
    return updated, chosen.id


def local_replan(existing: list[PlanStep], proposed: list[PlanStep]) -> list[PlanStep]:
    """Preserve all completed steps and receipts; replace only pending/failed steps without collapsing distinct targets or silently dropping unknown dependencies."""
    preserved = [step for step in existing if step.status == "completed"]
    preserved_ids = {step.id for step in preserved}
    preserved_keys = {_step_key(step) for step in preserved}
    dropped_ids = {
        step.id for step in proposed
        if step.id in preserved_ids or _step_key(step) in preserved_keys
    }
    kept_proposed = [
        step for step in proposed
        if step.id not in preserved_ids and _step_key(step) not in preserved_keys
    ]
    # Only remap dependencies that pointed to a step deduplicated against an already-completed step;
    # never silently strip unknown/missing dependencies.
    key_to_preserved_id = {_step_key(step): step.id for step in preserved}
    proposed_by_id = {step.id: step for step in proposed}
    remapped = []
    for step in kept_proposed:
        new_deps = []
        for dep in step.dependency_ids:
            if dep in dropped_ids and dep in proposed_by_id:
                mapped = key_to_preserved_id.get(_step_key(proposed_by_id[dep]), dep)
                new_deps.append(mapped)
            else:
                new_deps.append(dep)
        remapped.append(step.model_copy(update={"dependency_ids": new_deps}))
    merged = list(preserved) + remapped
    validate_dag(merged)
    return merged


def build_plan(role: str, text: str, goals: list[Goal], constraints: list[Constraint]) -> list[PlanStep]:
    """Build a minimal typed DAG only for multi-step or conditional tasks; return [] for simple lookups."""
    goal_ids = [g.id for g in goals[-1:]]
    low = text.casefold()
    budget = next((c.predicate["usd_budget_cents"] for c in constraints
                   if c.explicit and "usd_budget_cents" in c.predicate), None)

    if role == "shopping":
        if any(k in low for k in ("换成", "换货", "exchange")) and any(k in low for k in ("缺货", "refund", "退回", "退款")):
            return [
                PlanStep(id="inspect_order", goal_ids=goal_ids, action_type="list_orders"),
                PlanStep(id="inspect_variants", goal_ids=goal_ids, dependency_ids=["inspect_order"], action_type="get_product"),
                PlanStep(id="propose_aftercare", goal_ids=goal_ids, dependency_ids=["inspect_variants"],
                         action_type="aftercare", condition={"fallback": "refund_if_unavailable"}),
            ]
        if any(k in low for k in ("买", "结账", "buy", "checkout")) and any(k in low for k in ("结账", "checkout", "确认")):
            cond = {"max_total_cents": budget} if budget is not None else {}
            return [
                PlanStep(id="discover_sku", goal_ids=goal_ids, action_type="find_products", condition=cond),
                PlanStep(id="stage_cart", goal_ids=goal_ids, dependency_ids=["discover_sku"], action_type="set_cart_quantity"),
                PlanStep(id="stage_checkout", goal_ids=goal_ids, dependency_ids=["stage_cart"],
                         action_type="checkout", condition=cond),
            ]
        if re.search(r"比较|对比|compare|\bvs\b", low):
            return [
                PlanStep(id="gather_candidates", goal_ids=goal_ids, action_type="find_products"),
                PlanStep(id="compare_live", goal_ids=goal_ids, dependency_ids=["gather_candidates"], action_type="compare"),
            ]
        return []

    if role == "merchant":
        if any(k in low for k in ("短缺", "shortage", "incident", "异常")) and any(k in low for k in ("补货", "restock", "方案")):
            return [
                PlanStep(id="investigate", goal_ids=goal_ids, action_type="investigate_incident"),
                PlanStep(id="stage_restock", goal_ids=goal_ids, dependency_ids=["investigate"], action_type="manage_inventory"),
            ]
        if any(k in low for k in ("促销", "promotion")) and any(k in low for k in ("创建", "设置", "create", "stage")):
            return [
                PlanStep(id="check_listing", goal_ids=goal_ids, action_type="get_listings"),
                PlanStep(id="stage_promotion", goal_ids=goal_ids, dependency_ids=["check_listing"], action_type="manage_promotion"),
            ]
    return []
