"""Lightweight DAG task planner and local replanning over typed PlanSteps."""

import re
import hashlib
import json

from .runtime.state import ClarificationQuestion, Constraint, Goal, PlanStep, ProgressLedger


def progress_signature(steps, goals, questions, intent_revision, plan_revision):
    inv_facts = sorted((step.target_ref or "", step.condition.get("inventory_revision", -1),
                        step.condition.get("verified_stock", -1)) for step in steps
                       if step.status == "completed" and "verified_stock" in step.condition)
    domain_facts = sorted(
        (step.id, step.action_type, step.target_ref or "", json.dumps(step.condition["verified_fact"], sort_keys=True, ensure_ascii=False))
        for step in steps
        if step.status == "completed" and isinstance(step.condition.get("verified_fact"), dict)
    )
    projection = {
        "intent": intent_revision,
        "satisfied": sorted(goal.id for goal in goals if goal.status == "satisfied"),
        "completed": sorted(step.id for step in steps if step.status == "completed"),
        "facts": inv_facts, "domain_facts": domain_facts,
        "receipts": sorted(step.receipt_id for step in steps if step.receipt_id),
        "resolved": sorted(q.id for q in questions if q.status == "answered"),
    }
    return hashlib.sha256(json.dumps(projection, sort_keys=True).encode()).hexdigest()


def derive_progress(
    steps: list[PlanStep],
    goals: list[Goal],
    questions: list[ClarificationQuestion] | None = None,
    *,
    verified_facts: list[str] | None = None,
    stagnation_count: int = 0,
    last_reason: str | None = None,
    intent_revision: int = 0,
    plan_revision: int = 0,
) -> ProgressLedger:
    """Derive ProgressLedger directly from authoritative TaskState without duplicating business DB truth."""
    completed = {s.id for s in steps if s.status == "completed"}
    ready_ids = [s.id for s in steps if s.status == "pending" and all(d in completed for d in s.dependency_ids)]
    blocked_ids = [s.id for s in steps if s.status == "pending" and any(d not in completed for d in s.dependency_ids)]
    receipts = [s.receipt_id for s in steps if s.receipt_id]
    open_qs = [q.prompt for q in (questions or []) if q.status == "open"]
    return ProgressLedger(
        verified_facts=list(verified_facts or []),
        open_questions=open_qs,
        stagnation_count=stagnation_count,
        ready_step_ids=ready_ids,
        blocked_step_ids=blocked_ids,
        completed_receipts=receipts,
        last_reason=last_reason,
        signature=progress_signature(steps, goals, questions or [], intent_revision, plan_revision),
    )


def validate_plan_candidate(candidate_steps: list[dict], allowed_tools: set[str], goal_ids: list[str]) -> list[PlanStep]:
    """Validate a model-proposed typed plan candidate against DAG rules, tool permissions, and resource bindings."""
    parsed: list[PlanStep] = []
    for raw in candidate_steps:
        action = str(raw.get("action_type", "")).strip()
        if not action or action not in allowed_tools:
            raise ValueError(f"disallowed_plan_action:{action}")
        step = PlanStep(
            id=str(raw["id"]),
            goal_ids=list(raw.get("goal_ids") or goal_ids),
            dependency_ids=list(raw.get("dependency_ids") or []),
            action_type=action,
            target_ref=str(raw["target_ref"]).upper() if raw.get("target_ref") else None,
            resource_refs=[str(r).upper() for r in (raw.get("resource_refs") or []) if r],
            condition=dict(raw.get("condition") or {}),
        )
        parsed.append(step)
    validate_dag(parsed)
    return parsed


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


def _step_target(step: PlanStep) -> str:
    val = (
        step.target_ref
        or step.condition.get("target")
        or step.condition.get("listing_id")
        or step.condition.get("product_id")
        or step.condition.get("sku")
        or step.condition.get("order_id")
        or ""
    )
    return str(val).upper()


def _step_key(step: PlanStep) -> tuple[str, str]:
    return (step.action_type, _step_target(step))


def check_dependencies(steps: list[PlanStep], tool_name: str, arguments: dict | None = None) -> dict | None:
    """Enforce resource-strict DAG prerequisites before executing a high-risk action tool."""
    if not steps:
        return None
    by_id = {step.id: step for step in steps}
    completed = {step.id for step in steps if step.status == "completed"}
    arg_target = _arg_target(arguments).upper()
    candidates = [s for s in steps if s.status == "pending" and s.action_type == tool_name]
    if not candidates:
        return None
    matched = None
    if arg_target:
        # Resource-strict: if steps carry bound target_refs, NEVER fall back to a step bound to a DIFFERENT resource!
        matched = next((s for s in candidates if _step_target(s) == arg_target), None)
        if matched is None:
            unbound = [s for s in candidates if not _step_target(s)]
            if unbound:
                matched = unbound[0]
            else:
                return {
                    "status": "prerequisite_unmet",
                    "step_id": None,
                    "action_type": tool_name,
                    "missing_dependencies": [],
                    "required_actions": [],
                    "message": f"Target {arg_target} does not match any planned {tool_name} step; investigate or replan first.",
                }
    else:
        matched = next((s for s in candidates if not _step_target(s)), candidates[0])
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
    """Advance a matching ready read step ONLY when action and bound resource match (reading A cannot complete B)."""
    if not steps or result.get("status") != "ok":
        return steps, None
    completed = {step.id for step in steps if step.status == "completed"}
    arg_target = _arg_target(arguments).upper()
    ready_matches = [
        s for s in steps
        if s.status == "pending" and s.action_type == tool_name and all(d in completed for d in s.dependency_ids)
    ]
    if not ready_matches:
        return steps, None
    if arg_target:
        chosen = next((s for s in ready_matches if _step_target(s) == arg_target), None)
        if chosen is None:
            # Allow matching an unbound step, but NEVER advance a step bound to a different target!
            chosen = next((s for s in ready_matches if not _step_target(s)), None)
        if chosen is None:
            return steps, None
    else:
        # Unscoped read (e.g. get_listings without target) only advances unbound steps
        chosen = next((s for s in ready_matches if not _step_target(s)), None)
        if chosen is None:
            return steps, None
    pred = chosen.condition.get("predicate")
    condition = chosen.condition
    if pred:
        from .domain_contracts import DOMAIN_REGISTRY

        adapter = DOMAIN_REGISTRY.get(str(pred))
        if adapter is not None and hasattr(adapter, "observe_read"):
            observed = adapter.observe_read(chosen, arguments, result)
            if observed is None:
                return steps, None
            condition = condition | observed
    updated = [
        s.model_copy(update={"status": "completed", "condition": condition}) if s.id == chosen.id else s
        for s in steps
    ]
    return updated, chosen.id


def guarded_inventory_step(steps: list[PlanStep], arguments: dict) -> PlanStep | None:
    items = arguments.get("items", [])
    if len(items) != 1 or items[0].get("action") != "restock":
        return None
    item = items[0]
    for step in ready_steps(steps):
        if step.action_type != "manage_inventory" or step.target_ref != item.get("listing_id"):
            continue
        dependencies = [read for read in steps if read.id in step.dependency_ids and read.target_ref == step.target_ref]
        stock = next((read.condition["verified_stock"] for read in dependencies
                      if type(read.condition.get("verified_stock")) is int), None)
        threshold = step.condition.get("stock_below")
        target = step.condition.get("target_stock")
        if stock is not None and type(threshold) is int and type(target) is int and stock < threshold <= target:
            if item.get("quantity") == target - stock:
                return step
    return None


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
        distinct_skus = list(dict.fromkeys([g.target_ref for g in goals if g.status == "open" and g.target_ref and g.target_ref.startswith("AR-")]))
        if len(distinct_skus) >= 2 and any(k in low for k in ("补货", "restock", "库存", "inventory")):
            steps: list[PlanStep] = []
            for sku in distinct_skus:
                read_id = f"check_{sku}"
                write_id = f"restock_{sku}"
                steps.append(PlanStep(id=read_id, goal_ids=goal_ids, action_type="get_listings", target_ref=sku, condition={"target": sku}))
                steps.append(PlanStep(id=write_id, goal_ids=goal_ids, dependency_ids=[read_id], action_type="manage_inventory", target_ref=sku, condition={"target": sku}))
            return steps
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


def refresh_domain_subgraph(
    steps: list[PlanStep],
    *,
    reason: str,
    read_action: str,
    target_ref: str | None = None,
    predicate: str | None = None,
) -> tuple[list[PlanStep], list[str]]:
    """Invalidate uncommitted descendants of a stale domain read, preserve all completed steps/receipts, and schedule a fresh read."""
    from uuid import uuid4

    norm_target = str(target_ref).upper() if target_ref else None
    read = next(
        (
            step for step in reversed(steps)
            if step.action_type == read_action
            and step.status == "completed"
            and (norm_target is None or (step.target_ref or "").upper() == norm_target)
        ),
        None,
    )
    if read is None:
        return steps, []
    invalidated = {read.id}
    while True:
        descendants = {
            step.id for step in steps
            if step.status not in {"completed", "skipped"} and set(step.dependency_ids) & invalidated
        }
        if descendants <= invalidated:
            break
        invalidated.update(descendants)
    invalidated.remove(read.id)
    changed = [
        step.model_copy(update={"status": "skipped", "condition": step.condition | {"invalidation_reason": reason}})
        if step.id in invalidated else step
        for step in steps
    ]
    new_cond = {"predicate": predicate} if predicate else {}
    changed.append(
        PlanStep(
            id=uuid4().hex,
            goal_ids=read.goal_ids,
            action_type=read_action,
            target_ref=read.target_ref,
            condition=new_cond,
        )
    )
    validate_dag(changed)
    return changed, sorted(invalidated)


def refresh_inventory_subgraph(steps, sku):
    """Invalidate uncommitted descendants of a stale inventory read and schedule a fresh read."""
    return refresh_domain_subgraph(
        steps,
        reason="inventory_version_changed",
        read_action="get_listings",
        target_ref=sku,
        predicate="inventory_stock",
    )
