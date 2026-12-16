import pytest

from cartremedy.planner import build_plan, local_replan, ready_steps, validate_dag
from cartremedy.runtime.state import Constraint, Goal, PlanStep
from cartremedy.skills import SkillRegistry


def test_skill_registry_enforces_role_scope_and_selects_one_skill():
    reg = SkillRegistry()
    s1 = reg.select("shopping", "请帮我比较两款办公外设的价格")
    assert s1 is not None and s1["name"] == "shopping-compare" and s1["role"] == "shopping"

    # Shopping cannot load merchant skills even if query mentions restock/shortage
    s2 = reg.select("shopping", "investigate shortage and restock")
    assert s2 is None

    m1 = reg.select("merchant", "调查这次库存短缺并提出补货方案")
    assert m1 is not None and m1["name"] == "merchant-inventory" and m1["role"] == "merchant"

    # Simple lookup loads no skill
    assert reg.select("shopping", "store hours?") is None


def test_dag_validation_and_local_replan_preserves_completed_steps():
    # Cycle detection
    with pytest.raises(ValueError, match="cycle_detected"):
        validate_dag([
            PlanStep(id="a", dependency_ids=["b"], action_type="x"),
            PlanStep(id="b", dependency_ids=["a"], action_type="y"),
        ])

    # Missing dependency detection
    with pytest.raises(ValueError, match="missing_dependency"):
        validate_dag([PlanStep(id="a", dependency_ids=["ghost"], action_type="x")])

    # Ready steps & local_replan preserving completed step + receipt
    existing = [
        PlanStep(id="discover_sku", action_type="find_products", status="completed", receipt_id="rcpt-1"),
        PlanStep(id="stage_cart", dependency_ids=["discover_sku"], action_type="set_cart_quantity", status="failed"),
    ]
    proposed = [
        PlanStep(id="discover_sku", action_type="find_products"),
        PlanStep(id="stage_cart", dependency_ids=["discover_sku"], action_type="set_cart_quantity"),
        PlanStep(id="stage_checkout", dependency_ids=["stage_cart"], action_type="checkout"),
    ]
    merged = local_replan(existing, proposed)
    assert merged[0].status == "completed" and merged[0].receipt_id == "rcpt-1"
    assert [s.id for s in ready_steps(merged)] == ["stage_cart"]

    # When a completed step has a different ID (e.g. proposal_id) matching action_type, skipped step deps are pruned cleanly
    merged2 = local_replan(
        [PlanStep(id="prop-123", action_type="set_cart_quantity", status="completed", receipt_id="r-1")],
        proposed,
    )
    # Two distinct resources with same action_type are preserved as separate steps
    distinct = local_replan(
        [PlanStep(id="r1", action_type="manage_inventory", condition={"target": "AR-1002"}, status="completed", receipt_id="rcpt-a")],
        [
            PlanStep(id="r1_new", action_type="manage_inventory", condition={"target": "AR-1002"}),
            PlanStep(id="r2_new", action_type="manage_inventory", condition={"target": "AR-1508"}),
        ],
    )
    assert [(s.action_type, s.condition.get("target"), s.status) for s in distinct] == [
        ("manage_inventory", "AR-1002", "completed"),
        ("manage_inventory", "AR-1508", "pending"),
    ]


def test_build_plan_skips_simple_lookups_and_plans_conditional_workflows():
    g = [Goal(id="g1", source_message_id="m1", text="test")]
    c = [Constraint(id="usd_budget", source_message_id="m1", text="8000", predicate={"usd_budget_cents": 8000})]

    assert build_plan("shopping", "What are your store hours?", g, []) == []

    aftercare_plan = build_plan("shopping", "换成 King Blush，缺货才退回原支付方式", g, [])
    assert [s.action_type for s in aftercare_plan] == ["list_orders", "get_product", "aftercare"]
    assert aftercare_plan[-1].condition == {"fallback": "refund_if_unavailable"}

    checkout_plan = build_plan("shopping", "买一张瑜伽垫，确认再结账", g, c)
    assert [s.action_type for s in checkout_plan] == ["find_products", "set_cart_quantity", "checkout"]
    assert checkout_plan[-1].condition == {"max_total_cents": 8000}
