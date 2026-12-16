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
    big_tool = "A" * 12000
    history = [
        {"role": "user", "content": "Find mats under $80"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "tc1", "type": "function", "function": {"name": "find_products", "arguments": "{}"}}]},
        {"role": "tool", "tool_name": "find_products", "tool_call_id": "tc1", "content": big_tool},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "tc2", "type": "function", "function": {"name": "find_products", "arguments": "{}"}}]},
        {"role": "tool", "tool_name": "find_products", "tool_call_id": "tc2", "content": big_tool},
        {"role": "assistant", "content": "Latest step"},
        {"role": "user", "content": "Continue"},
    ]
    compiled, manifest = compile_request_context(
        base_system_prompt="You are CartRemedy.",
        task=task, history=history, schemas=[], request_id="t1:2:1", schema_digest="abc",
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
            schemas=[], request_id="t1:2:2", schema_digest="abc", context_window=1024, max_output=256,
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
