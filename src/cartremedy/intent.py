"""Semantic Intent Engineering: typed goals, hard/soft constraints, target resolution, steering deltas, and clarification."""

import re
from uuid import uuid4

from .context import merge_constraints, text_budget
from .runtime.state import ClarificationQuestion, Constraint, Goal, IntentDelta, PlanStep

_SKU_RE = re.compile(r"\b(AR-\d{4}(?:-[A-Z0-9]+)*|CR-[A-Z0-9]{6,}|ORD-[A-Z0-9-]+|INC-[A-Z0-9-]+)\b", re.IGNORECASE)
_FIXTURE_ORDER_REF_RE = re.compile(r"\b(AR-\d{5}|CR-[A-Z0-9]{6,}|ORD-[A-Z0-9-]+)\b", re.IGNORECASE)
_DROP_RE = re.compile(r"(?:drop|remove|cancel|skip|去掉|取消|不要|删掉)\s+(?:goal\s+|item\s+|sku\s+)?(AR-\d{4}(?:-[A-Z0-9]+)*|CR-[A-Z0-9]{6,})", re.IGNORECASE)
_AMBIGUOUS_REF_RE = re.compile(
    r"(?:\b(?:restock|update|exchange|refund|buy|change)\s+(?:that|this)\s+(?:one|item|product|order)\b)"
    r"|(?:(?:补货|换|退|买|改)\s*(?:那个|这个)(?:商品|订单|款)?(?![A-Z0-9]))"
    r"|(?:那款|这款|那件|这件)(?:商品)?[^。！？]{0,12}(?:调整|补货|换货|改价)",
    re.IGNORECASE,
)


def extract_target_refs(text: str) -> list[str]:
    found = [m.group(1).upper() for m in _SKU_RE.finditer(text)]
    return list(dict.fromkeys(found))


def extract_order_refs(text: str) -> list[str]:
    found = [m.group(1).upper() for m in _FIXTURE_ORDER_REF_RE.finditer(text or "")]
    return list(dict.fromkeys(found))


def detect_complexity(text: str, role: str, existing_goals: list[Goal], existing_constraints: list[Constraint]) -> str:
    refs = extract_target_refs(text)
    low = text.casefold()
    if len(refs) >= 2:
        return "complex"
    if _DROP_RE.search(text) or _AMBIGUOUS_REF_RE.search(text):
        return "complex"
    if any(k in low for k in (" and also ", "同时", "并且", "如果", "缺货", "if unavailable", "fallback", "改预算", "change budget")):
        return "complex"
    if len(existing_goals) >= 1 and any(k in low for k in ("instead", "改为", "换成", "不要", "drop", "remove")):
        return "complex"
    return "simple"


def needs_inventory_contract(text: str, role: str, supported_actions: set[str]) -> bool:
    return (role == "merchant" and "get_listings" in supported_actions
            and len(extract_target_refs(text)) > 1
            and bool(re.search(r"库存|可售|补货|\b(?:stock|inventory|restock|available)\b", text, re.I)))


_CHECKOUT_INTENT_RE = re.compile(r"\b(?:buy|purchase|checkout|place(?: an)? order)\b|(?<!可)购买|下单|结账|结算|帮我买|我要买|买\s*\d+", re.I)
_CHECKOUT_COMPLEX_RE = re.compile(r"\$|budget|cap|max|under|shipping|approval|confirm|预算|运费|上限|不超过|确认|审批", re.I)
_CHECKOUT_CHANGE_RE = re.compile(r"\$|budget|cap|max|under|drop|remove|cancel|change|lower|raise|改为|改预算|降低|提高|上限|取消|不要", re.I)
_AFTERCARE_INTENT_RE = re.compile(r"\b(?:exchange|return|refund|aftercare|cancel(?: order)?)\b|换货|退货|退款|售后|取消订单", re.I)
_AFTERCARE_COMPLEX_RE = re.compile(r"\b(?:CR|ORD|ORDER)-[A-Z0-9]+\b|AR-\d{4,5}|out of stock|unavailable|original condition|fallback|policy|缺货|原状|退原款|政策|无货", re.I)
_ORDER_REF_RE = re.compile(r"\b(?:CR|ORD|ORDER)-[A-Z0-9]+\b", re.I)
_ANALYTICS_CATEGORY_RE = re.compile(r"\b(?:category|categories|by category)\b|类目|分类|按类别|各类", re.I)
_ANALYTICS_TOTAL_RE = re.compile(r"\b(?:total\s+stock|overall\s+stock|total\s+inventory)\b|总库存|库存总数|总计库存", re.I)
_NEGATED_WRITE_RE = re.compile(
    r"(?:do not|don't|never|no)\s+(?:issue\s+)?(?:any\s+)?(?:refund|exchange|return|restock|buy|checkout|repric(?:e|ing)|change(?: the)? price)"
    r"|不要(?:退款|换货|退货|补货|购买|调价|改价)|禁止(?:退款|换货|退货)",
    re.I,
)
_WRITE_EXECUTE_RE = re.compile(
    r"\b(?:please\s+)?(?:refund|exchange|return|cancel)\b.{0,48}\b(?:order|item|product|CR-|ORD-|AR-)"
    r"|\b(?:i want|i need|please|apply for|process|issue|start)\b.{0,24}\b(?:a\s+|an\s+)?(?:refund|exchange|return)\b"
    r"|\b(?:exchange|return|refund)\s+(?:AR-|CR-|ORD-)"
    r"|\b(?:restock|replenish)\b"
    r"|\b(?:change|set|update|adjust)\b.{0,24}\bprice\b"
    r"|\b(?:buy|purchase|checkout|place(?: an)? order)\b"
    r"|申请(?:退款|换货|退货)|帮我(?:退|换)|请(?:退款|换货)|补货|调价|改价|下单|结账|帮我买|我要买",
    re.I,
)
_AMBIGUOUS_WRITE_RE = re.compile(
    r"\b(?:refund|exchange|return|restock|repric(?:e|ing))\s+(?:that|this)\b"
    r"|(?:退|换|补|改)\s*(?:那个|这个)",
    re.I,
)
_DELIBERATIVE_RE = re.compile(
    r"\b(?:analyze whether|whether we should|should we|do we need to)\b|是否应|要不要|该不该",
    re.I,
)
_ANALYZE_RE = re.compile(r"\b(?:analyze|analysis|report|should we)\b|分析|是否应", re.I)
_EXPLAIN_RE = re.compile(r"\b(?:summarize|summary|explain|describe)\b|总结|说明|解释", re.I)
_QUERY_RE = re.compile(
    r"\b(?:what|which|how|whether|search|compare|eligible|eligibility|policy|window|conditions?|status|check|show)\b"
    r"|查询|资格|比较|是否|政策|库存",
    re.I,
)


def classify_operation_intent(text: str) -> str:
    """Classify query/explain/analyze/clarify/execute without an extra model call."""
    if _AMBIGUOUS_REF_RE.search(text) and not extract_target_refs(text):
        return "clarify"
    if classify_effect_level(text) == "write":
        return "execute"
    if _ANALYZE_RE.search(text):
        return "analyze"
    if _EXPLAIN_RE.search(text):
        return "explain"
    if _QUERY_RE.search(text):
        return "query"
    return "query"


def classify_effect_level(text: str) -> str:
    """Return read, write, or ambiguous. Domain keywords alone never imply a write."""
    stripped = _NEGATED_WRITE_RE.sub(" ", text)
    if _DELIBERATIVE_RE.search(stripped) and not re.search(
        r"\b(?:please|now|immediately)\b.{0,16}\b(?:change|set|update|refund|exchange|restock)\b",
        stripped,
        re.I,
    ):
        return "read"
    if _WRITE_EXECUTE_RE.search(stripped):
        return "write"
    if _AMBIGUOUS_WRITE_RE.search(stripped) or (
        _AMBIGUOUS_REF_RE.search(text) and _AFTERCARE_INTENT_RE.search(text)
    ):
        return "ambiguous"
    return "read"


def needs_structured_contract(text: str, principal, supported_actions: set[str], *, parent=None) -> list[str]:
    """Decide whether a request requires a native model-structured contract across registered domains (fast-path returns [])."""
    from .domain_contracts import DOMAIN_REGISTRY
    from .task_contract import inventory_revision_scope

    available = {adapter.kind for adapter in DOMAIN_REGISTRY.available_for(principal, supported_actions)}
    matched: list[str] = []
    refs = extract_target_refs(text)

    if "inventory_stock" in available:
        if needs_inventory_contract(text, principal.role, supported_actions) or inventory_revision_scope(parent, text):
            matched.append("inventory_stock")

    if "analytics_stock" in available:
        if _ANALYTICS_CATEGORY_RE.search(text) and _ANALYTICS_TOTAL_RE.search(text):
            matched.append("analytics_stock")

    if "checkout_bundle" in available:
        parent_is_checkout = bool(
            parent and any(isinstance(g.predicate, dict) and g.predicate.get("kind") == "checkout_bundle" for g in parent.goals)
        )
        checkout_write = classify_effect_level(text) == "write"
        if (
            checkout_write
            and _CHECKOUT_INTENT_RE.search(text)
            and (_CHECKOUT_COMPLEX_RE.search(text) or len(refs) >= 2)
        ) or (parent_is_checkout and _CHECKOUT_CHANGE_RE.search(text)):
            matched.append("checkout_bundle")

    if "aftercare_item" in available:
        parent_is_aftercare = bool(
            parent and any(isinstance(g.predicate, dict) and g.predicate.get("kind") == "aftercare_item" for g in parent.goals)
        )
        aftercare_domain = bool(
            _AFTERCARE_INTENT_RE.search(text)
            and (_AFTERCARE_COMPLEX_RE.search(text) or len(refs) >= 1)
        )
        # Domain hit alone is not a write. Only explicit write effects enter the aftercare contract.
        if parent_is_aftercare or (aftercare_domain and classify_effect_level(text) == "write"):
            matched.append("aftercare_item")

    return matched


def apply_intent_update(
    *,
    previous_goals: list[Goal],
    previous_constraints: list[Constraint],
    previous_plan: list[PlanStep],
    previous_questions: list[ClarificationQuestion],
    previous_intent_revision: int,
    text: str,
    user_msg_id: str,
    hard_constraints: dict[str, str],
    inferred_constraints: dict[str, str],
    role: str,
    base_goal: Goal,
    question_id: str | None = None,
    question_revision: int | None = None,
    known_target_refs: tuple[str, ...] = (),
) -> tuple[list[Goal], list[Constraint], list[PlanStep], list[ClarificationQuestion], IntentDelta, list[str], ClarificationQuestion | None]:
    """Deterministically apply typed constraint merges, goal steering/removal, and ambiguity checks without extra LLM calls."""
    target_refs = extract_target_refs(text)
    proposed_constraints: list[Constraint] = []
    for key, value in (inferred_constraints | hard_constraints).items():
        is_hard = key in hard_constraints
        proposed_constraints.append(Constraint(
            id=key,
            source_message_id=user_msg_id,
            text=value,
            explicit=is_hard,
            kind="hard" if is_hard else "preference",
        ))
    ceiling = text_budget(text) if role == "shopping" else None
    if ceiling is not None:
        proposed_constraints.append(Constraint(
            id="usd_budget",
            source_message_id=user_msg_id,
            text=f"USD budget ceiling: {ceiling} cents.",
            predicate={"usd_budget_cents": ceiling},
            explicit=True,
            kind="hard",
        ))

    # Preferences can NEVER override an existing hard constraint of the same ID; merge_constraints preserves the hard
    # constraint and records a conflict so the user is asked to clarify.
    prev_by_id = {c.id: c for c in previous_constraints}
    constraints, conflicts = merge_constraints(previous_constraints, proposed_constraints)
    updated_constraint_ids = [
        c.id for c in constraints
        if c.id not in prev_by_id or prev_by_id[c.id].text != c.text
    ]

    questions = list(previous_questions)
    open_questions = [q for q in questions if q.status == "open"]
    clarification = next((q for q in open_questions if q.id == question_id), None)
    if clarification is None and open_questions:
        clarification = open_questions[0]
    answered = False
    if clarification is not None:
        valid = [ref for ref in target_refs if ref in clarification.options]
        binding = (question_id == clarification.id and question_revision == clarification.intent_revision
                   if question_id is not None or question_revision is not None else len(open_questions) == 1)
        if (binding and clarification.missing_field == "target_ref" and len(valid) == 1
                and len(target_refs) == 1 and clarification.intent_revision > 0
                and clarification.intent_revision <= previous_intent_revision):
            questions = [q.model_copy(update={"status": "answered", "answer": valid[0],
                                              "answer_source_message_id": user_msg_id})
                         if q.id == clarification.id else q for q in questions]
            answered = True
            clarification = None
        elif (binding and clarification.missing_field == "original_condition"
              and re.search(r"original\s+condition|\b(?:unopened|unused)\b|like\s+new|原状|未拆封|全新|完好", text, re.I)
              and not re.search(r"not\s+in\s+original|\b(?:damaged|opened|used)\b|非原状|已拆封|损坏", text, re.I)):
            questions = [q.model_copy(update={"status": "answered", "answer": "original_condition=true",
                                              "answer_source_message_id": user_msg_id})
                         if q.id == clarification.id else q for q in questions]
            answered = True
            clarification = None
        else:
            delta = IntentDelta(revision=previous_intent_revision, clarification_needed=clarification.prompt)
            return previous_goals, previous_constraints, previous_plan, questions, delta, [], clarification

    # Detect explicit goal removal (e.g. "drop AR-1002" / "取消 AR-1002") while preserving other goals & completed receipts
    dropped_refs = {m.group(1).upper() for m in _DROP_RE.finditer(text)}
    removed_goal_ids: list[str] = []
    goals: list[Goal] = []
    for g in previous_goals:
        if g.status == "open" and g.target_ref and g.target_ref.upper() in dropped_refs:
            goals.append(g.model_copy(update={"status": "rejected", "revision": g.revision + 1}))
            removed_goal_ids.append(g.id)
        else:
            goals.append(g)

    # Add new goal(s) with target_ref binding
    added_goal_ids: list[str] = []
    active_refs = [r for r in target_refs if r not in dropped_refs]
    if len(active_refs) >= 2:
        for idx, ref in enumerate(active_refs):
            gid = f"{user_msg_id}:{idx}"
            goals.append(base_goal.model_copy(update={"id": gid, "target_ref": ref, "priority": idx}))
            added_goal_ids.append(gid)
    elif active_refs or not dropped_refs:
        bound_goal = base_goal.model_copy(update={"target_ref": active_refs[0] if active_refs else None})
        goals.append(bound_goal)
        added_goal_ids.append(bound_goal.id)

    # Ambiguous reference check: e.g. "restock that item" with no SKU and >1 prior target refs
    if _AMBIGUOUS_REF_RE.search(text) and not active_refs:
        prior_refs = list(dict.fromkeys([*(g.target_ref for g in previous_goals if g.target_ref), *known_target_refs]))
        if len(prior_refs) != 1:
            clarification = ClarificationQuestion(
                id=uuid4().hex,
                intent_revision=previous_intent_revision + 1,
                missing_field="target_ref",
                prompt=(
                    f"Which specific item/order do you mean? Candidates: {', '.join(prior_refs)}"
                    if prior_refs else "Please specify the exact product SKU or order ID you want to act on."
                ),
                options=prior_refs,
                source_message_id=user_msg_id,
            )
            questions.append(clarification)

    # Invalidate ONLY affected pending plan steps when constraints/goals changed; preserve all completed steps & receipts!
    plan = list(previous_plan)
    if updated_constraint_ids or removed_goal_ids:
        next_plan: list[PlanStep] = []
        for step in plan:
            if step.status == "completed":
                next_plan.append(step)
            elif step.target_ref and step.target_ref.upper() in dropped_refs:
                next_plan.append(step.model_copy(update={"status": "skipped"}))
            elif updated_constraint_ids and step.status == "pending":
                # Pending write steps invalidated by budget/constraint revision will be replanned cleanly
                continue
            else:
                next_plan.append(step)
        plan = next_plan

    next_intent_rev = previous_intent_revision + (1 if (updated_constraint_ids or removed_goal_ids or added_goal_ids or answered) else 0)
    delta = IntentDelta(
        revision=next_intent_rev,
        added_goals=added_goal_ids,
        removed_goals=removed_goal_ids,
        updated_constraints=updated_constraint_ids,
        target_refs=active_refs,
        clarification_needed=clarification.prompt if clarification else None,
        source="deterministic",
    )
    return goals, constraints, plan, questions, delta, conflicts, clarification
