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


def _step_key(step: PlanStep) -> tuple[str, str]:
    target = str(step.condition.get("target") or step.condition.get("listing_id") or step.condition.get("product_id") or "")
    return (step.action_type, target)


def local_replan(existing: list[PlanStep], proposed: list[PlanStep]) -> list[PlanStep]:
    """Preserve all completed steps and receipts; replace only pending/failed steps without collapsing distinct targets."""
    preserved = [step for step in existing if step.status == "completed"]
    preserved_ids = {step.id for step in preserved}
    preserved_keys = {_step_key(step) for step in preserved}
    kept_proposed = [
        step for step in proposed
        if step.id not in preserved_ids and _step_key(step) not in preserved_keys
    ]
    valid_ids = preserved_ids | {step.id for step in kept_proposed}
    merged = list(preserved) + [
        step.model_copy(update={"dependency_ids": [dep for dep in step.dependency_ids if dep in valid_ids]})
        for step in kept_proposed
    ]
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
