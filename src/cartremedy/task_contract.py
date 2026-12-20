"""Side-effect-free model candidates and host validation for complex turns."""

import asyncio
import json
import re
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import Field, StringConstraints

from .intent import extract_order_refs, extract_target_refs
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
    quantity: int | None = Field(default=None, ge=1, le=1000)
    max_total_cents: int | None = Field(default=None, ge=1)
    order_id: LocalId | None = None
    replacement_id: LocalId | None = None
    requested_action: Literal["cancel", "return", "refund", "exchange"] | None = None
    allow_fallback_refund: bool | None = None
    original_condition_confirmed: bool | None = None
    metric: Literal["total_stock", "category_stock"] | None = None
    sort_order: Literal["asc", "desc"] | None = None
    lookup_query: Snippet | None = None


class StepCandidate(Record):
    id: LocalId
    goal_id: LocalId
    action: LocalId
    resource: LocalId | None = None
    depends_on: list[LocalId] = Field(default_factory=list, max_length=16)
    stock_below: int | None = Field(default=None, ge=1, le=1000)
    target_stock: int | None = Field(default=None, ge=1, le=1000)
    quantity: int | None = Field(default=None, ge=1, le=1000)
    max_total_cents: int | None = Field(default=None, ge=1)
    order_id: LocalId | None = None
    product_id: LocalId | None = None
    replacement_id: LocalId | None = None
    requested_action: Literal["cancel", "return", "refund", "exchange"] | None = None
    allow_fallback_refund: bool | None = None
    original_condition_confirmed: bool | None = None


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


def checkout_revision_scope(parent, text):
    """Detect an explicit budget-cap revision on an active checkout_bundle parent task."""
    from .domains.checkout import extract_budget_cap_cents

    if parent is None:
        return None
    has_checkout = any(
        isinstance(g.predicate, dict) and g.predicate.get("kind") == "checkout_bundle" and g.status == "open"
        for g in parent.goals
    )
    if not has_checkout:
        return None
    if not re.search(r"budget|cap|max|under|lower|change|raise|预算|上限|改为|降低|提高|不超过", text or "", re.I):
        return None
    return extract_budget_cap_cents(text)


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


def validate_contract(candidate, task, text, source_id, allowed_reads, allowed_writes, *, parent=None, principal=None):
    from .domain_contracts import DOMAIN_REGISTRY

    if candidate.base_intent_revision != task.intent_revision:
        raise ValueError("intent_revision")
    if candidate.operation != ("update" if task.continues_task else "new"):
        raise ValueError("operation")
    all_tools = set(allowed_reads) | set(allowed_writes)
    change = inventory_revision_scope(parent, text)
    goals = {}
    goal_adapters = {}
    refs = set(extract_target_refs(text))
    order_refs = set(extract_order_refs(text))
    for proposed in candidate.goals:
        if proposed.id in goals or proposed.source.casefold() not in text.casefold():
            raise ValueError("goal_source")
        source_refs = extract_target_refs(proposed.source)
        if proposed.kind == "unresolved":
            resource = proposed.resource or (source_refs[0] if len(source_refs) == 1 else None)
            if resource and (resource not in refs or resource not in source_refs):
                raise ValueError("goal_resource")
            predicate = {"kind": "unresolved", "source_span": proposed.source}
            adapter = None
        else:
            if principal is not None:
                adapter = DOMAIN_REGISTRY.resolve(proposed.kind, principal, all_tools)
            else:
                adapter = DOMAIN_REGISTRY.get(proposed.kind)
                if adapter is not None and not adapter.required_tools.issubset(all_tools):
                    adapter = None
            if adapter is None:
                raise ValueError(f"domain_not_permitted:{proposed.kind}")
            resource, predicate = adapter.validate_goal(proposed, text, refs, source_refs, parent=parent)
        existing = next((g for g in parent.goals if g.target_ref == resource), None) if (change and resource) else None
        goals[proposed.id] = Goal(
            id=existing.id if existing else uuid4().hex, source_message_id=source_id,
            text=proposed.objective, target_ref=resource, predicate=predicate,
            revision=existing.revision + 1 if existing else 0,
        )
        goal_adapters[proposed.id] = adapter

    # Explicit resource coverage: every explicit ref in user text must be bound on a goal or (for checkout_bundle) a validated step
    covered_refs = set()
    for goal in goals.values():
        if goal.target_ref:
            covered_refs.add(goal.target_ref)
        for key in ("order_id", "replacement_id"):
            val = goal.predicate.get(key)
            if isinstance(val, str) and val:
                covered_refs.add(val)
    for step in candidate.steps:
        goal = goals.get(step.goal_id)
        if goal is not None and goal.predicate.get("kind") == "checkout_bundle":
            sref = (step.resource or step.product_id or "").upper()
            if sref:
                if sref not in refs:
                    raise ValueError("step_resource")
                covered_refs.add(sref)
            elif goal is not None and goal.predicate.get("kind") == "aftercare_item":
                allowed_refs = refs | order_refs
                for raw_ref in (step.resource, step.product_id, step.replacement_id, step.order_id):
                    sref = (raw_ref or "").upper()
                    if sref:
                        if sref not in allowed_refs:
                            raise ValueError("step_resource")
                        covered_refs.add(sref)
    missing_refs = sorted(refs - covered_refs)
    if missing_refs:
        raise ValueError(
            f"omitted_explicit_resource: missing {missing_refs}; set goal.resource for each SKU "
            f"(and goal.order_id / goal.replacement_id for aftercare)"
        )

    ids = {step.id: uuid4().hex for step in candidate.steps}
    if len(ids) != len(candidate.steps):
        raise ValueError("duplicate_step")
    steps = []
    for step in candidate.steps:
        goal = goals.get(step.goal_id)
        if goal is None:
            raise ValueError("step_resource")
        if any(dep not in ids for dep in step.depends_on):
            raise ValueError("missing_dependency")
        adapter = goal_adapters.get(step.goal_id)
        if adapter is not None:
            resource, condition = adapter.validate_step(
                step, goal, candidate.steps, set(allowed_reads), set(allowed_writes), text
            )
        else:
            # unresolved goal: read-only investigation only, never writes
            if step.action in allowed_writes:
                raise ValueError("write_without_contract")
            resource = step.resource or goal.target_ref
            if resource != goal.target_ref:
                raise ValueError("step_resource")
            condition = {"predicate": goal.predicate["kind"]}
        resource_refs = [r for r in [resource, condition.get("order_id"), condition.get("replacement_id")] if isinstance(r, str) and r]
        steps.append({
            "id": ids[step.id], "goal_ids": [goal.id], "action_type": step.action,
            "target_ref": resource, "resource_refs": list(dict.fromkeys(resource_refs)),
            "dependency_ids": [ids[dep] for dep in step.depends_on],
            "condition": condition,
        })
    plan = validate_plan_candidate(steps, all_tools, [goal.id for goal in goals.values()])
    if any(goal.id not in {g for step in plan for g in step.goal_ids} for goal in goals.values()):
        raise ValueError("goal_without_step")
    seen_adapters = {a for a in goal_adapters.values() if a is not None}
    for adapter in seen_adapters:
        adapter.validate_plan_post(list(goals.values()), plan, refs, text)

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
        "contract_schema_version": "v2",
        "intent_deltas": [*task.intent_deltas[-5:], delta],
        "progress": derive_progress(plan, resolved_goals, task.pending_questions,
                                    intent_revision=intent_revision, plan_revision=task.plan_revision + 1),
    })


_COMMON_GOAL_FIELDS = {"id", "kind", "objective", "source", "resource"}
_COMMON_STEP_FIELDS = {"id", "goal_id", "action", "resource", "depends_on"}
_DOMAIN_GOAL_FIELDS = {
    "inventory_stock": {"lookup_query"},
    "checkout_bundle": {"quantity", "max_total_cents", "lookup_query"},
    "aftercare_item": {"order_id", "replacement_id", "requested_action", "allow_fallback_refund", "original_condition_confirmed"},
    "analytics_stock": {"metric", "sort_order"},
}
_DOMAIN_STEP_FIELDS = {
    "inventory_stock": {"stock_below", "target_stock"},
    "checkout_bundle": {"quantity", "max_total_cents"},
    "aftercare_item": {"order_id", "product_id", "replacement_id", "requested_action", "allow_fallback_refund", "original_condition_confirmed"},
    "analytics_stock": set(),
}


def domain_candidate_schema(active_kinds: list[str]) -> dict:
    """Expose only registered, active domain fields in the native propose_task_contract JSON schema."""
    raw = ContractCandidate.model_json_schema()
    if not active_kinds:
        return raw
    goal_keep = set(_COMMON_GOAL_FIELDS)
    step_keep = set(_COMMON_STEP_FIELDS)
    for kind in active_kinds:
        goal_keep |= _DOMAIN_GOAL_FIELDS.get(kind, set())
        step_keep |= _DOMAIN_STEP_FIELDS.get(kind, set())
    defs = raw.get("$defs", {})
    if "GoalCandidate" in defs:
        props = defs["GoalCandidate"].get("properties", {})
        defs["GoalCandidate"]["properties"] = {k: v for k, v in props.items() if k in goal_keep}
        if "kind" in defs["GoalCandidate"]["properties"]:
            defs["GoalCandidate"]["properties"]["kind"] = {"enum": [*active_kinds, "unresolved"], "type": "string"}
    if "StepCandidate" in defs:
        props = defs["StepCandidate"].get("properties", {})
        defs["StepCandidate"]["properties"] = {k: v for k, v in props.items() if k in step_keep}
    return raw


async def prepare_task_decision(provider, registry, principal, task, text, source_id, record, *, parent=None, domain_kinds=None):
    from .domain_contracts import DOMAIN_REGISTRY

    permitted = registry.permitted(principal.role)
    reads = {tool.name for tool in permitted if tool.version is None}
    writes = {tool.name for tool in permitted if tool.version is not None}
    all_tools = reads | writes
    adapters = DOMAIN_REGISTRY.available_for(principal, all_tools)
    if domain_kinds:
        adapters = [a for a in adapters if a.kind in set(domain_kinds)]
    active_kinds = [a.kind for a in adapters]
    schema = {"type": "function", "function": {
        "name": TOOL, "description": "Propose source-grounded goals and a dependency ordered task plan.",
        "parameters": domain_candidate_schema(active_kinds),
    }}
    context = {
        "message": text, "base_intent_revision": task.intent_revision,
        "operation": "update" if task.continues_task else "new",
        "available_domains": [
            {"kind": a.kind, "allowed_tools": sorted(a.allowed_tools & all_tools)}
            for a in adapters
        ],
        "read_tools": {tool.name: tool.description for tool in permitted if tool.name in reads},
        "write_tools": sorted(writes),
        "hard_constraints": [constraint.model_dump(mode="json") for constraint in task.constraints
                             if constraint.kind == "hard" and constraint.active],
    }
    change = inventory_revision_scope(parent, text)
    limits = change[1:] if change else inventory_intent_limits(text)
    if limits is not None and "inventory_stock" in active_kinds:
        context["explicit_effect_constraint"] = {"action": "manage_inventory",
                                                  "stock_below": limits[0], "target_stock": limits[1]}
    guidance_parts = [
        "Use only the native propose_task_contract call. "
        "Every goal.source MUST be an exact verbatim substring copied from the user message. "
        "Do not invent resource IDs or verified facts; use lookup_query when a SKU is not yet known."
    ]
    if "inventory_stock" in active_kinds:
        guidance_parts.append(
            "For inventory_stock: create one goal and one get_listings step per named SKU. "
            "When explicit_effect_constraint is present, include a guarded manage_inventory step per SKU with "
            "stock_below and target_stock depending on that SKU's get_listings step."
        )
    if "checkout_bundle" in active_kinds:
        guidance_parts.append(
            "For checkout_bundle: create ONE goal per explicit SKU (set goal.resource=SKU, goal.quantity, goal.max_total_cents in integer cents). "
            "Set step.depends_on using step IDs: get_product(s1,s2) -> set_cart_quantity(s3 depends_on [s1], s4 depends_on [s2], with resource=SKU and quantity) "
            "-> get_cart(s5 depends_on [s3,s4]) -> checkout(s6 depends_on [s5], with max_total_cents). "
            "If SKUs are not explicit, plan find_products first (no unbound write steps)."
        )
    if "aftercare_item" in active_kinds:
        guidance_parts.append(
            "For aftercare_item: set goal.order_id, goal.resource (original product SKU), goal.replacement_id (replacement SKU if exchange), "
            "goal.requested_action, goal.allow_fallback_refund (true ONLY if user explicitly allows refund when out of stock), "
            "and goal.original_condition_confirmed. "
            "Set step.depends_on using step IDs: get_order(s1), get_product(s2), search_policy(s3), and aftercare(s4 depends_on [s1,s2,s3] with order_id, product_id, replacement_id, requested_action, allow_fallback_refund, original_condition_confirmed)."
        )
    if "analytics_stock" in active_kinds:
        guidance_parts.append(
            "For analytics_stock: create one goal per requested metric (metric='total_stock' and/or metric='category_stock' with sort_order='desc') "
            "and read-only analyze_sales steps. Never include any write tool."
        )
    system_prompt = " ".join(guidance_parts)

    budget = task.budget
    error = None
    prev_candidate = None
    async with asyncio.timeout(budget.max_seconds):
        for _ in range(2):
            limit = min(1536, budget.max_output_tokens - budget.output_tokens)
            if budget.rounds >= budget.max_rounds - 1 or limit <= 0:
                break
            repair_ctx = {"repair": error} if error else {}
            if error and prev_candidate is not None:
                repair_ctx["previous_candidate"] = prev_candidate
            call_context = context | repair_ctx
            budget = budget.model_copy(update={"rounds": budget.rounds + 1})
            prov_prof = getattr(provider, "profile", None)
            request = ModelRequest(
                request_id=f"{task.id}:{task.revision}:contract:{budget.rounds}",
                max_output=limit,
                context_window=prov_prof.context_window if prov_prof is not None else 16384,
                profile_digest=prov_prof.profile_digest if prov_prof is not None else None,
                tools=[schema],
                messages=[
                    {"role": "system", "content": system_prompt},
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
                updated = validate_contract(
                    candidate, task, text, source_id, reads, writes, parent=parent, principal=principal,
                )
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
                "source": "model_structured", "domain_kinds": active_kinds,
                "validation": error or "accepted", "candidate": candidate.model_dump(mode="json") if candidate else None,
                "input_tokens": response.input_tokens if response else None,
                "output_tokens": response.output_tokens if response else None,
            })
            if error is None:
                return updated.model_copy(update={"budget": budget}), None
            if candidate is not None:
                prev_candidate = candidate.model_dump(mode="json", exclude_none=True)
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
    prov_prof = getattr(provider, "profile", None)
    request = ModelRequest(
        request_id=f"{task.id}:{task.revision}:{name}:{budget.rounds + 1}",
        context_window=prov_prof.context_window if prov_prof is not None else 16384,
        profile_digest=prov_prof.profile_digest if prov_prof is not None else None,
        max_output=min(1536, budget.max_output_tokens - budget.output_tokens),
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
