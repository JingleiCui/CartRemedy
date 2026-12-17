"""Comprehensive tests for Gates B (Intent), C (Context Compiler), and D (Resource-Strict DAG + Dual Ledgers)."""

import pytest

from cartremedy.context_compiler import ContextBudgetExceeded, compile_request_context, estimate_tokens
from cartremedy.intent import apply_intent_update, detect_complexity, extract_target_refs
from cartremedy.planner import advance_step_on_read, check_dependencies, derive_progress, validate_plan_candidate
from cartremedy.runtime.state import Constraint, Goal, PlanStep, TaskState


def test_intent_multi_resource_budget_steering_and_ambiguity_clarification():
    assert extract_target_refs("Check AR-1002 and also restock AR-1003") == ["AR-1002", "AR-1003"]
    assert detect_complexity("What is AR-1002 price?", "shopping", [], []) == "simple"
    assert detect_complexity("Restock AR-1002 and AR-1003", "merchant", [], []) == "complex"

    base_goal = Goal(id="g1", source_message_id="m1", text="Restock AR-1002 and AR-1003")
    goals, constraints, plan, questions, delta, conflicts, clar = apply_intent_update(
        previous_goals=[], previous_constraints=[], previous_plan=[], previous_questions=[],
        previous_intent_revision=0, text="Restock AR-1002 and AR-1003 under $80",
        user_msg_id="m1", hard_constraints={"region": "US"}, inferred_constraints={},
        role="shopping", base_goal=base_goal,
    )
    assert not conflicts and clar is None
    assert len(goals) == 2 and {g.target_ref for g in goals} == {"AR-1002", "AR-1003"}
    assert delta.revision == 1
    assert any(c.id == "usd_budget" and c.kind == "hard" for c in constraints)

    # Preference MUST NOT override existing hard constraint
    _, constraints2, _, _, _, _, _ = apply_intent_update(
        previous_goals=goals, previous_constraints=constraints, previous_plan=[],
        previous_questions=questions, previous_intent_revision=1,
        text="keep looking", user_msg_id="m2", hard_constraints={},
        inferred_constraints={"region": "EU"}, role="shopping",
        base_goal=Goal(id="g2", source_message_id="m2", text="keep looking"),
    )
    assert next(c for c in constraints2 if c.id == "region").text == "US"

    # Drop AR-1002 preserves AR-1003 goal and completed receipts
    done_step = PlanStep(id="done_1", action_type="manage_inventory", target_ref="AR-1003", status="completed", receipt_id="rcpt-1")
    pending_drop = PlanStep(id="pend_2", action_type="manage_inventory", target_ref="AR-1002", status="pending")
    goals3, _, plan3, _, delta3, _, _ = apply_intent_update(
        previous_goals=goals, previous_constraints=constraints, previous_plan=[done_step, pending_drop],
        previous_questions=questions, previous_intent_revision=1,
        text="Drop AR-1002 please", user_msg_id="m3", hard_constraints={}, inferred_constraints={},
        role="merchant", base_goal=Goal(id="g3", source_message_id="m3", text="Drop AR-1002"),
    )
    assert any(g.target_ref == "AR-1002" and g.status == "rejected" for g in goals3)
    assert any(g.target_ref == "AR-1003" and g.status == "open" for g in goals3)
    assert any(s.id == "done_1" and s.status == "completed" and s.receipt_id == "rcpt-1" for s in plan3)
    assert any(s.id == "pend_2" and s.status == "skipped" for s in plan3)
    assert delta3.removed_goals

    # Ambiguous reference ("restock that item") with 2 prior refs triggers ClarificationQuestion
    _, _, _, qs4, _, _, clar4 = apply_intent_update(
        previous_goals=goals, previous_constraints=constraints, previous_plan=[],
        previous_questions=[], previous_intent_revision=2,
        text="Restock that item now", user_msg_id="m4", hard_constraints={}, inferred_constraints={},
        role="merchant", base_goal=Goal(id="g4", source_message_id="m4", text="Restock that item now"),
    )
    assert clar4 is not None and clar4.status == "open" and "AR-1002" in clar4.options
    assert any(q.status == "open" for q in qs4)


def test_context_compiler_progressive_compaction_and_manifest():
    task = TaskState(
        id="t1", session_id="s1", revision=2, intent_revision=1, status="running",
        goals=[Goal(id="g1", source_message_id="m1", text="Compare mats", target_ref="AR-1301")],
        constraints=[Constraint(id="usd_budget", source_message_id="m1", text="Under $80", explicit=True, kind="hard")],
    )
    from cartremedy.runtime.provider import ModelRequest

    digest = ModelRequest(messages=[], tools=[], max_output=1, request_id="r").schema_digest()
    big_tool = "A" * 12000
    history = [
        {"role": "user", "content": "Find mats under $80"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "tc1", "type": "function", "function": {"name": "find_products", "arguments": "{}"}}]},
        {"role": "tool", "tool_name": "find_products", "tool_call_id": "tc1", "_trace_call_id": "original:1", "content": big_tool},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "tc2", "type": "function", "function": {"name": "find_products", "arguments": "{}"}}]},
        {"role": "tool", "tool_name": "find_products", "tool_call_id": "tc2", "_trace_call_id": "original:2", "content": big_tool},
        {"role": "assistant", "content": "Latest step"},
        {"role": "user", "content": "Continue"},
    ]
    compiled, manifest = compile_request_context(
        base_system_prompt="You are CartRemedy.",
        task=task, history=history, schemas=[], request_id="t1:2:1", schema_digest=digest,
        context_window=4096, max_output=512,
    )
    assert manifest.compaction_stage in ("C1", "C2", "C3")
    assert manifest.archived_tool_messages >= 1
    assert manifest.preserved_constraints == 1
    assert "Under $80" in compiled[0]["content"]
    # Tool call pairing preserved
    tool_msgs = [m for m in compiled if m.get("role") == "tool"]
    assert all(m.get("tool_call_id") in ("tc1", "tc2") for m in tool_msgs)
    assert estimate_tokens("hello") >= 1

    # Protected state exceeding tiny hard limit raises ContextBudgetExceeded
    with pytest.raises(ContextBudgetExceeded):
        compile_request_context(
            base_system_prompt="X" * 9000, task=task, history=[{"role": "user", "content": "hi"}],
            schemas=[], request_id="t1:2:2", schema_digest=digest, context_window=1024, max_output=256,
        )


def test_resource_strict_planning_and_dual_ledgers():
    steps = validate_plan_candidate(
        [
            {"id": "read_a", "action_type": "get_listings", "target_ref": "AR-1002"},
            {"id": "write_a", "action_type": "manage_inventory", "target_ref": "AR-1002", "dependency_ids": ["read_a"]},
            {"id": "read_b", "action_type": "get_listings", "target_ref": "AR-1003"},
            {"id": "write_b", "action_type": "manage_inventory", "target_ref": "AR-1003", "dependency_ids": ["read_b"]},
        ],
        allowed_tools={"get_listings", "manage_inventory"},
        goal_ids=["g1"],
    )
    # Reading AR-1002 advances read_a ONLY, NOT read_b
    steps2, done_id = advance_step_on_read(steps, "get_listings", {"sku": "AR-1002"}, {"status": "ok"})
    assert done_id == "read_a"
    assert next(s for s in steps2 if s.id == "read_b").status == "pending"

    # Writing AR-1002 is now allowed, but writing AR-1003 is BLOCKED (read_b still pending!)
    assert check_dependencies(steps2, "manage_inventory", {"sku": "AR-1002"}) is None
    blocked_b = check_dependencies(steps2, "manage_inventory", {"sku": "AR-1003"})
    assert blocked_b is not None and blocked_b["status"] == "prerequisite_unmet"

    # Writing an unplanned resource AR-9999 is ALSO blocked
    blocked_x = check_dependencies(steps2, "manage_inventory", {"sku": "AR-9999"})
    assert blocked_x is not None and blocked_x["status"] == "prerequisite_unmet"

    progress = derive_progress(steps2, [])
    assert "write_a" in progress.ready_step_ids and "write_b" in progress.blocked_step_ids

    # Disallowed tool rejected by validate_plan_candidate
    with pytest.raises(ValueError, match="disallowed_plan_action"):
        validate_plan_candidate([{"id": "bad", "action_type": "exec_shell"}], {"get_listings"}, ["g1"])


def test_unrelated_clarification_answer_and_pure_goal_deletion():
    from cartremedy.runtime.state import ClarificationQuestion

    goal = Goal(id="a", source_message_id="old", text="Look up stock", target_ref="AR-1002")
    question = ClarificationQuestion(id="q", intent_revision=2, missing_field="target_ref",
                                     prompt="Which item?", options=["AR-1002", "AR-1003"])
    inputs = dict(previous_goals=[goal], previous_constraints=[], previous_plan=[],
                  previous_intent_revision=2, hard_constraints={}, inferred_constraints={},
                  role="merchant", user_msg_id="new", base_goal=goal.model_copy(update={"id": "new"}))
    _, _, _, questions, _, _, waiting = apply_intent_update(
        **inputs, previous_questions=[question], text="Thanks for helping")
    assert waiting.id == "q" and questions[0].status == "open"
    goals, _, _, _, delta, _, _ = apply_intent_update(
        **inputs, previous_questions=[], text="Drop AR-1002")
    assert [g.id for g in goals] == ["a"] and delta.added_goals == []


def test_structured_read_cannot_complete_from_arguments_only():
    step = PlanStep(id="read", action_type="get_listings", target_ref="AR-1002",
                    condition={"predicate": "inventory_stock"})
    wrong = {"status": "ok", "data": {"listing": {"listing_id": "AR-1003", "stock": 17}}}
    assert advance_step_on_read([step], "get_listings", {"listing_id": "AR-1002"}, wrong) == ([step], None)
    assert advance_step_on_read([step], "get_listings", {"listing_id": "AR-1002"}, {"status": "ok"}) == ([step], None)


def test_native_contract_rejects_cross_resource_and_unplanned_write():
    from cartremedy.task_contract import ContractCandidate, validate_contract

    statement = "Read stock for AR-1002 and AR-1003. Do not change anything."
    task = TaskState(id="t", session_id="s", intent_revision=1)
    candidate = {
        "base_intent_revision": 1, "operation": "new",
        "goals": [
            {"id": "a", "kind": "inventory_stock", "objective": "Stock of AR-1002", "source": "AR-1002", "resource": "AR-1002"},
            {"id": "b", "kind": "inventory_stock", "objective": "Stock of AR-1003", "source": "AR-1003", "resource": "AR-1003"},
        ],
        "steps": [
            {"id": "read_a", "goal_id": "a", "action": "get_listings", "resource": "AR-1003"},
            {"id": "read_b", "goal_id": "b", "action": "get_listings", "resource": "AR-1003"},
        ],
    }
    with pytest.raises(ValueError, match="step_resource"):
        validate_contract(ContractCandidate.model_validate(candidate), task, statement, "source",
                          {"get_listings"}, {"manage_inventory"})
    candidate["steps"][0]["resource"] = "AR-1002"
    candidate["steps"].append({"id": "write_a", "goal_id": "a", "action": "manage_inventory", "resource": "AR-1002"})
    with pytest.raises(ValueError, match="write_without_contract"):
        validate_contract(ContractCandidate.model_validate(candidate), task, statement, "source",
                          {"get_listings"}, {"manage_inventory"})
    candidate["steps"].pop()
    validated = validate_contract(ContractCandidate.model_validate(candidate), task, statement, "source",
                                  {"get_listings"}, {"manage_inventory"})
    assert len(validated.goals) == len(validated.plan) == 2
    assert validated.intent_deltas[-1].source == "model_structured"


def test_conditional_inventory_write_requires_exact_resource_and_delta():
    from cartremedy.planner import guarded_inventory_step

    read = PlanStep(id="read", action_type="get_listings", target_ref="AR-1002",
                    status="completed", condition={"verified_stock": 3})
    write = PlanStep(id="write", action_type="manage_inventory", target_ref="AR-1002",
                     dependency_ids=["read"], condition={"stock_below": 10, "target_stock": 12})
    steps = [read, write]
    for arguments in ({}, {"items": [{"listing_id": "AR-1003", "action": "restock", "quantity": 9}]},
                      {"items": [{"listing_id": "AR-1002", "action": "restock", "quantity": 8}]}):
        assert guarded_inventory_step(steps, arguments) is None
    correct = {"items": [{"listing_id": "AR-1002", "action": "restock", "quantity": 9}]}
    assert guarded_inventory_step(steps, correct) == write
    assert guarded_inventory_step([read.model_copy(update={"condition": {"verified_stock": 17}}), write], correct) is None


def test_inventory_answer_requires_sku_count_pairing():
    from cartremedy.task_contract import inventory_answer_matches

    expected = {"AR-1002": 3, "AR-1003": 17}
    assert inventory_answer_matches("AR-1002: 3\nAR-1003: 17", expected)
    assert not inventory_answer_matches("AR-1002: 17\nAR-1003: 3", expected)
    assert not inventory_answer_matches("AR-1002: 3", expected)


def test_local_revision_leaves_completed_receipts_and_unrelated_steps():
    from cartremedy.task_contract import InventoryRevision, apply_inventory_revision

    done = PlanStep(id="a", goal_ids=["ga"], action_type="get_listings", target_ref="AR-1002",
                    status="completed", condition={"verified_stock": 3})
    other = PlanStep(id="b", goal_ids=["gb"], action_type="get_listings", target_ref="AR-1003",
                     status="completed", condition={"verified_stock": 17})
    receipt = PlanStep(id="receipt", action_type="manage_inventory", receipt_id="existing", status="completed")
    task = TaskState(id="task", session_id="session", plan_revision=1, plan=[done, other, receipt])
    wrong = InventoryRevision(base_plan_revision=1, adjustments=[{
        "sku": "AR-1003", "read_step_id": "b", "observed_stock": 17, "target_stock": 12,
    }])
    with pytest.raises(ValueError, match="revision_guard"):
        apply_inventory_revision(task, wrong, (10, 12))
    candidate = InventoryRevision(base_plan_revision=1, adjustments=[{
        "sku": "AR-1002", "read_step_id": "a", "observed_stock": 3, "target_stock": 12,
    }])
    changed = apply_inventory_revision(task, candidate, (10, 12))
    assert changed.plan[:3] == task.plan
    assert changed.plan[-1].dependency_ids == ["a"] and changed.plan[-1].target_ref == "AR-1002"


def test_model_revision_preserves_unaffected_goal_and_invalidates_only_changed_write():
    from cartremedy.task_contract import ContractCandidate, validate_contract

    a = Goal(id="a", source_message_id="old", text="Check stock A", target_ref="AR-1002",
             predicate={"kind": "inventory_stock", "stock_below": 10, "target_stock": 12})
    b = Goal(id="b", source_message_id="old", text="Check stock B", target_ref="AR-1003",
             predicate={"kind": "inventory_stock", "stock_below": 10, "target_stock": 12})
    read = PlanStep(id="old-read-a", goal_ids=["a"], action_type="get_listings",
                    target_ref=a.target_ref, status="completed")
    pending = PlanStep(id="old-write-a", goal_ids=["a"], action_type="manage_inventory",
                       target_ref=a.target_ref, dependency_ids=[read.id])
    unrelated = PlanStep(id="old-read-b", goal_ids=["b"], action_type="get_listings",
                         target_ref=b.target_ref, status="completed")
    parent = TaskState(id="parent", session_id="session", goals=[a, b], plan=[read, pending, unrelated],
                       plan_revision=2, intent_revision=2)
    task = parent.model_copy(update={"id": "next", "continues_task": parent.id, "plan": []})
    candidate = ContractCandidate.model_validate({
        "base_intent_revision": 2, "operation": "update",
        "goals": [{"id": "update_a", "kind": "inventory_stock", "objective": "Change stock target", "source": "AR-1002"}],
        "steps": [{"id": "refresh", "goal_id": "update_a", "action": "get_listings"}],
    })
    result = validate_contract(candidate, task, "Change the target for AR-1002 to 10 units.", "change",
                               {"get_listings"}, {"manage_inventory"}, parent=parent)
    assert result.goals[0].id == a.id and result.goals[0].predicate["target_stock"] == 10
    assert result.goals[1] == b
    assert result.plan[0] == read and result.plan[1].status == "skipped" and result.plan[2] == unrelated
    assert result.plan[-1].status == "pending" and result.plan[-1].goal_ids == ["a"]


def test_clarification_binds_only_current_question_and_source():
    from cartremedy.runtime.state import ClarificationQuestion

    open_q = ClarificationQuestion(id="q", missing_field="target_ref", prompt="Which product?",
                                    intent_revision=2, options=["AR-1002", "AR-1003"])
    kwargs = dict(previous_goals=[], previous_constraints=[], previous_plan=[], previous_questions=[open_q],
                  previous_intent_revision=2, text="AR-1003", user_msg_id="reply", hard_constraints={},
                  inferred_constraints={}, role="merchant",
                  base_goal=Goal(id="new", source_message_id="reply", text="AR-1003"))
    for wrong in ({"question_id": "wrong", "question_revision": 2}, {"question_id": "q", "question_revision": 1}):
        assert apply_intent_update(**kwargs, **wrong)[-1] == open_q
    _, _, _, questions, delta, _, waiting = apply_intent_update(**kwargs, question_id="q", question_revision=2)
    assert waiting is None and questions[0].answer_source_message_id == "reply" and delta.revision == 3


def test_compiler_rejects_impossible_window_and_orphan_tool_result():
    from cartremedy.runtime.provider import ModelRequest

    empty_digest = ModelRequest(messages=[], tools=[], max_output=1, request_id="r").schema_digest()
    common = dict(base_system_prompt="Stable", task=TaskState(id="t", session_id="s"),
                  schemas=[], request_id="r", schema_digest=empty_digest)
    with pytest.raises(ContextBudgetExceeded):
        compile_request_context(**common, history=[{"role": "user", "content": "Hello"}],
                                context_window=1024, max_output=900)
    with pytest.raises(ValueError, match="context_integrity"):
        compile_request_context(**common, history=[{"role": "user", "content": "Hello"},
                                                   {"role": "tool", "content": "{}"}])


def test_stale_evidence_invalidates_only_pending_descendants():
    from cartremedy.planner import refresh_inventory_subgraph

    read = PlanStep(id="read-a", action_type="get_listings", target_ref="A", status="completed")
    write = PlanStep(id="write-a", action_type="manage_inventory", target_ref="A", dependency_ids=[read.id])
    downstream = PlanStep(id="dependent", action_type="verify", target_ref="A", dependency_ids=[write.id])
    other = PlanStep(id="read-b", action_type="get_listings", target_ref="B")
    receipt = PlanStep(id="effect-c", action_type="manage_inventory", target_ref="C",
                       status="completed", receipt_id="receipt-c")
    updated, invalidated = refresh_inventory_subgraph([read, write, downstream, other, receipt], "A")
    assert set(invalidated) == {write.id, downstream.id}
    assert updated[0] == read and updated[3] == other and updated[4] == receipt
    assert updated[-1].action_type == "get_listings" and updated[-1].target_ref == "A"
