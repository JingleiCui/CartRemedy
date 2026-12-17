"""Side-effect-free model candidates and host validation for complex turns."""

import asyncio
import json
import re
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import Field, StringConstraints

from .intent import extract_target_refs
from .ollama import ProviderError
from .planner import derive_progress, validate_plan_candidate
from .runtime.provider import ModelRequest
from .runtime.state import Goal, IntentDelta, Record

LocalId = Annotated[str, StringConstraints(min_length=1, max_length=64)]
Snippet = Annotated[str, StringConstraints(min_length=1, max_length=300)]
TOOL = "propose_task_contract"


class GoalCandidate(Record):
    id: LocalId
    kind: Literal["inventory_stock", "checkout_bundle", "aftercare_item", "analytics_stock", "unresolved"]
    objective: Snippet
    source: Snippet
    resource: LocalId | None = None


class StepCandidate(Record):
    id: LocalId
    goal_id: LocalId
    action: LocalId
    resource: LocalId | None = None
    depends_on: list[LocalId] = Field(default_factory=list, max_length=16)
    stock_below: int | None = Field(default=None, ge=1, le=1000)
    target_stock: int | None = Field(default=None, ge=1, le=1000)


class ContractCandidate(Record):
    base_intent_revision: int = Field(ge=0)
    operation: Literal["new", "update"]
    goals: list[GoalCandidate] = Field(min_length=1, max_length=8)
    steps: list[StepCandidate] = Field(max_length=16)


NUMBER = r"([0-9]+|[零一二两三四五六七八九十百千]+)"


def parse_quantity(value):
    if value.isascii():
        return int(value)
    digits = {digit: index for index, digit in enumerate("零一二三四五六七八九")} | {"两": 2}
    total = unit = 0
    for token in value:
        if token in digits:
            unit = digits[token]
        else:
            total += (unit or 1) * {"十": 10, "百": 100, "千": 1000}[token]
            unit = 0
    return total + unit


def inventory_intent_limits(text):
    if re.search(r"do not (?:change|alter|restock)|不做任何调整|不要补货", text, re.I):
        return None
    if not re.search(r"补齐|补货|补到|\b(?:restock|replenish)\b", text, re.I):
        return None
    threshold = re.search(r"(?:不足|低于|少于|below\s+|less than\s+)" + NUMBER, text, re.I)
    target = re.search(r"(?:补齐至|补到|提高到|to\s+)" + NUMBER + r"(?:\b|件)", text, re.I)
    if threshold is None or target is None:
        return None
    lower, final = parse_quantity(threshold[1]), parse_quantity(target[1])
    return (lower, final) if 1 <= lower <= final <= 1000 else None


def inventory_revision_scope(parent, text):
    refs = extract_target_refs(text)
    if parent is None or len(refs) != 1:
        return None
    target = re.search(r"(?:改为|改到|设为|to\s+)" + NUMBER + r"(?:\b|件)", text, re.I)
    if target is None or not re.search(r"改|change|adjust|set", text, re.I):
        return None
    prior = next((g for g in parent.goals if g.target_ref == refs[0] and g.status == "open"
                  and g.predicate.get("kind") == "inventory_stock" and "stock_below" in g.predicate), None)
    if prior is None:
        return None
    lower, final = prior.predicate["stock_below"], parse_quantity(target[1])
    if not 1 <= lower <= final <= 1000:
        return None
    return refs[0], lower, final


def validate_contract(candidate, task, text, source_id, allowed_reads, allowed_writes, *, parent=None):
    if candidate.base_intent_revision != task.intent_revision:
        raise ValueError("intent_revision")
    if candidate.operation != ("update" if task.continues_task else "new"):
        raise ValueError("operation")
    change = inventory_revision_scope(parent, text)
    limits = change[1:] if change else inventory_intent_limits(text)
    goals = {}
    refs = set(extract_target_refs(text))
    for proposed in candidate.goals:
        if proposed.id in goals or proposed.source.casefold() not in text.casefold():
            raise ValueError("goal_source")
        source_refs = extract_target_refs(proposed.source)
        resource = proposed.resource or (source_refs[0] if len(source_refs) == 1 else None)
        if resource and (resource not in refs or resource not in source_refs):
            raise ValueError("goal_resource")
        if proposed.kind == "inventory_stock" and not resource:
            raise ValueError("inventory_resource_missing")
        predicate = {"kind": proposed.kind, "source_span": proposed.source}
        if limits is not None and proposed.kind == "inventory_stock":
            predicate.update(stock_below=limits[0], target_stock=limits[1])
        existing = next((g for g in parent.goals if g.target_ref == resource), None) if change else None
        goals[proposed.id] = Goal(
            id=existing.id if existing else uuid4().hex, source_message_id=source_id,
            text=proposed.objective, target_ref=resource, predicate=predicate,
            revision=existing.revision + 1 if existing else 0,
        )
    if refs - {goal.target_ref for goal in goals.values()}:
        raise ValueError("omitted_explicit_resource")
    ids = {step.id: uuid4().hex for step in candidate.steps}
    if len(ids) != len(candidate.steps):
        raise ValueError("duplicate_step")
    steps = []
    for step in candidate.steps:
        goal = goals.get(step.goal_id)
        resource = step.resource or (goal.target_ref if goal else None)
        if goal is None or resource != goal.target_ref:
            raise ValueError("step_resource")
        if any(dep not in ids for dep in step.depends_on):
            raise ValueError("missing_dependency")
        condition = {"predicate": goal.predicate["kind"]}
        if step.action in allowed_writes:
            if not limits or step.action != "manage_inventory" or (step.stock_below, step.target_stock) != limits:
                raise ValueError("write_without_contract")
            if not any(read.id in step.depends_on and read.goal_id == step.goal_id and
                       read.resource in (None, resource) and read.action == "get_listings" for read in candidate.steps):
                raise ValueError("missing_inventory_read")
            condition.update(stock_below=step.stock_below, target_stock=step.target_stock)
        elif goal.predicate["kind"] == "inventory_stock" and step.action != "get_listings":
            raise ValueError("inventory_action")
        steps.append({
            "id": ids[step.id], "goal_ids": [goal.id], "action_type": step.action,
            "target_ref": resource, "dependency_ids": [ids[dep] for dep in step.depends_on],
            "condition": condition,
        })
    plan = validate_plan_candidate(steps, allowed_reads | allowed_writes, [goal.id for goal in goals.values()])
    if any(goal.id not in {g for step in plan for g in step.goal_ids} for goal in goals.values()):
        raise ValueError("goal_without_step")
    # A contract may deliberately defer its guarded branches until actual inventory evidence exists.
    guarded_resources = {step.target_ref for step in plan if step.action_type == "manage_inventory"}
    if guarded_resources and guarded_resources != refs:
        raise ValueError("missing_conditional_branch")
    resolved_goals = list(goals.values())
    if task.continues_task:
        if not change or len(resolved_goals) != 1 or not plan:
            raise ValueError("revision_contract_unavailable")
        affected = resolved_goals[0]
        if any(step.target_ref == affected.target_ref and step.receipt_id for step in parent.plan):
            raise ValueError("completed_effect_requires_new_goal")
        resolved_goals = [affected if goal.id == affected.id else goal for goal in parent.goals]
        previous = [step.model_copy(update={"status": "skipped", "condition": step.condition | {
            "invalidation_reason": "user_changed_target_stock",
        }}) if step.target_ref == affected.target_ref and step.status != "completed" else step
                    for step in parent.plan]
        plan = [*previous, *plan]
    intent_revision = task.intent_revision + 1
    delta = IntentDelta(revision=intent_revision, added_goals=[] if change else [g.id for g in goals.values()],
                        target_refs=sorted(refs), source="model_structured")
    return task.model_copy(update={
        "goals": resolved_goals, "plan": plan, "intent_revision": intent_revision,
        "plan_revision": task.plan_revision + 1,
        "intent_deltas": [*task.intent_deltas[-5:], delta],
        "progress": derive_progress(plan, resolved_goals, task.pending_questions,
                                    intent_revision=intent_revision, plan_revision=task.plan_revision + 1),
    })


async def prepare_task_decision(provider, registry, principal, task, text, source_id, record, *, parent=None):
    permitted = registry.permitted(principal.role)
    reads = {tool.name for tool in permitted if tool.version is None}
    writes = {tool.name for tool in permitted if tool.version is not None}
    schema = {"type": "function", "function": {
        "name": TOOL, "description": "Propose source-grounded goals and a dependency ordered task plan.",
        "parameters": ContractCandidate.model_json_schema(),
    }}
    context = {
        "message": text, "base_intent_revision": task.intent_revision,
        "operation": "update" if task.continues_task else "new",
        "read_tools": {tool.name: tool.description for tool in permitted if tool.name in reads},
        "write_tools": sorted(writes),
        "hard_constraints": [constraint.model_dump(mode="json") for constraint in task.constraints
                             if constraint.kind == "hard" and constraint.active],
    }
    change = inventory_revision_scope(parent, text)
    limits = change[1:] if change else inventory_intent_limits(text)
    if limits is not None:
        context["explicit_effect_constraint"] = {"action": "manage_inventory",
                                                  "stock_below": limits[0], "target_stock": limits[1]}
    budget = task.budget
    error = None
    async with asyncio.timeout(budget.max_seconds):
        for _ in range(2):
            limit = min(1536, budget.max_output_tokens - budget.output_tokens)
            if budget.rounds >= budget.max_rounds - 1 or limit <= 0:
                break
            call_context = context | ({"repair": error} if error else {})
            budget = budget.model_copy(update={"rounds": budget.rounds + 1})
            request = ModelRequest(
                request_id=f"{task.id}:{task.revision}:contract:{budget.rounds}",
                max_output=limit, context_window=16384, tools=[schema],
                messages=[
                    {"role": "system", "content": "Use only the native propose_task_contract call. "
                     "Use the exact source quotation from the user message. For separate SKU stock lookups, "
                     "create one inventory_stock goal and one get_listings step per named SKU. "
                     "For an explicit conditional restock, add a manage_inventory step per SKU with stock_below "
                     "and target_stock as stated by the user and a dependency on that SKU's get_listings step. "
                     "When explicit_effect_constraint is present, a plan consisting only of reads omits a required goal. "
                     "The contract describes guarded candidates, not executed changes. Include the write action "
                     "even though it will remain disabled until live evidence qualifies that SKU and a human approves. "
                     "Do not invent resource IDs or verified facts."},
                    {"role": "user", "content": json.dumps(call_context, ensure_ascii=False)},
                ],
            )
            response = None
            candidate = None
            try:
                response = await provider.complete(request)
                budget = budget.model_copy(update={
                    "input_tokens": budget.input_tokens + (response.input_tokens or 0),
                    "output_tokens": budget.output_tokens + (response.output_tokens or 0),
                })
                if len(response.calls) != 1 or response.calls[0].name != TOOL:
                    raise ValueError("native_contract_required")
                payload = response.calls[0].arguments
                if len(json.dumps(payload, ensure_ascii=False).encode()) > 16384:
                    raise ValueError("candidate_too_large")
                candidate = ContractCandidate.model_validate(payload, strict=True)
                updated = validate_contract(candidate, task, text, source_id, reads, writes, parent=parent)
            except ProviderError as exc:
                error = exc.code
            except ValueError as exc:
                error = str(exc) if not hasattr(exc, "errors") else ",".join(
                    ".".join(map(str, entry["loc"])) + ":" + entry["type"]
                    for entry in exc.errors(include_input=False)[:8]
                )
            else:
                error = None
            record("decision_candidate", {
                "request_id": request.request_id, "base_intent_revision": task.intent_revision,
                "validation": error or "accepted", "candidate": candidate.model_dump(mode="json") if candidate else None,
                "input_tokens": response.input_tokens if response else None,
                "output_tokens": response.output_tokens if response else None,
            })
            if error is None:
                return updated.model_copy(update={"budget": budget}), None
    return task.model_copy(update={"budget": budget}), error or "decision_budget_exhausted"


def inventory_answer_matches(answer, expected):
    """Require each visible answer entry to associate the exact SKU with its exact integer stock count (same-line or scoped SKU block; rejects swapped/missing counts)."""
    all_lines = answer.splitlines()
    any_sku = re.compile(r"\bAR-\d{4}\b", re.I)
    stock_line = re.compile(r"(?:stock|count|available|库存|现货)\D*(\d+)\b", re.I)
    for sku, count in expected.items():
        pattern = rf"(?<![\w-]){re.escape(sku)}(?![\w-])"
        matched_indices = [i for i, line in enumerate(all_lines) if re.search(pattern, line, re.I)]
        if not matched_indices:
            return False
        sku_ok = False
        for idx in matched_indices:
            line = all_lines[idx]
            nums = re.findall(r"(?<![\w-])\d+(?![\w-])", re.sub(pattern, "", line, flags=re.I))
            if nums:
                if nums != [str(count)]:
                    return False
                sku_ok = True
            else:
                # Multi-line bullet block: scan subsequent lines until blank line or next SKU
                found_counts = []
                for follow in all_lines[idx + 1 : idx + 6]:
                    if not follow.strip() or any_sku.search(follow):
                        break
                    m = stock_line.search(follow)
                    if m:
                        found_counts.append(m.group(1))
                if found_counts != [str(count)]:
                    return False
                sku_ok = True
        if not sku_ok:
            return False
    return bool(expected)


class InventoryAdjustment(Record):
    sku: LocalId
    read_step_id: LocalId
    observed_stock: int = Field(ge=0)
    target_stock: int = Field(ge=1, le=1000)


class InventoryRevision(Record):
    base_plan_revision: int = Field(ge=0)
    adjustments: list[InventoryAdjustment] = Field(max_length=8)


def current_inventory_reads(task, affected_sku=None):
    newest = {}
    for step in task.plan:
        if (step.action_type == "get_listings" and step.status != "skipped"
                and (affected_sku is None or step.target_ref == affected_sku)):
            newest[step.target_ref] = step
    return [step for step in newest.values() if step.status == "completed"
            and type(step.condition.get("verified_stock")) is int]


def apply_inventory_revision(task, candidate, limits, affected_sku=None):
    from .planner import validate_dag
    from .runtime.state import PlanStep

    if task.plan_revision != candidate.base_plan_revision:
        raise ValueError("stale_plan")
    threshold, target = limits
    receipts = {step.target_ref for step in task.plan if step.receipt_id}
    pending_writes = {step.target_ref for step in task.plan if step.action_type == "manage_inventory"
                      and step.status == "pending"}
    eligible = {step.id: step for step in current_inventory_reads(task, affected_sku)
                if step.condition["verified_stock"] < threshold and step.target_ref not in receipts | pending_writes}
    additions = []
    used = set()
    for adjustment in candidate.adjustments:
        read = eligible.get(adjustment.read_step_id)
        if (read is None or read.id in used or read.target_ref != adjustment.sku
                or read.condition["verified_stock"] != adjustment.observed_stock
                or adjustment.target_stock != target):
            raise ValueError("revision_guard")
        used.add(read.id)
        additions.append(PlanStep(
            id=uuid4().hex, goal_ids=read.goal_ids, action_type="manage_inventory",
            target_ref=read.target_ref, dependency_ids=[read.id],
            condition={"predicate": "inventory_stock", "stock_below": threshold, "target_stock": target},
            version=task.plan_revision + 1,
        ))
    if used != set(eligible):
        raise ValueError("revision_omits_qualifying_resources")
    plan = [*task.plan, *additions]
    validate_dag(plan)
    return task.model_copy(update={
        "plan": plan, "plan_revision": task.plan_revision + int(bool(additions)),
        "progress": derive_progress(plan, task.goals, task.pending_questions, intent_revision=task.intent_revision,
                                    plan_revision=task.plan_revision + int(bool(additions))),
    })


async def revise_inventory_plan(provider, task, limits, budget, record, affected_sku=None):
    name = "revise_task_plan"
    request = ModelRequest(
        request_id=f"{task.id}:{task.revision}:{name}:{budget.rounds + 1}",
        context_window=16384, max_output=min(1536, budget.max_output_tokens - budget.output_tokens),
        tools=[{"type": "function", "function": {
            "name": name, "description": "Propose adjustments supported by the just completed inventory reads.",
            "parameters": InventoryRevision.model_json_schema(),
        }}],
        messages=[
            {"role": "system", "content":
             "Use the native revise_task_plan tool. Include only resources with observed_stock below stock_below. "
             "Use the exact read step ID and observed stock from verified facts. The target is final stock, "
             "not the number of units to add. Do not include other resources."},
            {"role": "user", "content": json.dumps({
                "base_plan_revision": task.plan_revision,
                "stock_below": limits[0], "target_stock": limits[1],
                "verified_facts": [
                    {"sku": step.target_ref, "read_step_id": step.id, "observed_stock": step.condition["verified_stock"]}
                    for step in current_inventory_reads(task, affected_sku)
                ],
            })},
        ],
    )
    budget = budget.model_copy(update={"rounds": budget.rounds + 1})
    response = None
    candidate = None
    updated = None
    try:
        response = await provider.complete(request)
        budget = budget.model_copy(update={
            "input_tokens": budget.input_tokens + (response.input_tokens or 0),
            "output_tokens": budget.output_tokens + (response.output_tokens or 0),
        })
        if len(response.calls) != 1 or response.calls[0].name != name:
            raise ValueError("native_revision_required")
        candidate = InventoryRevision.model_validate(response.calls[0].arguments, strict=True)
        updated = apply_inventory_revision(task, candidate, limits, affected_sku)
        reason = "accepted"
    except ProviderError as exc:
        reason = exc.code
    except ValueError as exc:
        reason = "invalid_revision_schema" if hasattr(exc, "errors") else str(exc)
    record("plan_revision_candidate", {
        "request_id": request.request_id, "validation": reason, "before": task.plan_revision,
        "candidate": candidate.model_dump(mode="json") if candidate else None,
        "input_tokens": response.input_tokens if response else None,
        "output_tokens": response.output_tokens if response else None,
    })
    return updated, budget, reason
