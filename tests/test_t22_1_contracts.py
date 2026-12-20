"""T22.1 deterministic counterexamples (C01, C02, N01-N03) and AC-22.1a/b/c tests."""

import pytest

from cartremedy.domain_contracts import DOMAIN_REGISTRY
from cartremedy.runtime.state import PlanStep, Principal, TaskState
from cartremedy.task_contract import ContractCandidate, GoalCandidate, StepCandidate, validate_contract

SHOPPER = Principal(actor_id="buyer-1", role="shopping", tenant_id="acme-retail")
MERCHANT = Principal(actor_id="op-1", role="merchant", tenant_id="acme-retail")

SHOPPING_READS = {"find_products", "get_product", "get_cart", "list_orders", "get_order", "search_policy"}
SHOPPING_WRITES = {"set_cart_quantity", "checkout", "aftercare"}
MERCHANT_READS = {"get_listings", "analyze_sales"}
MERCHANT_WRITES = {"manage_inventory"}


def _task(task_id: str = "t-22-1") -> TaskState:
    return TaskState(id=task_id, session_id="s-22-1", status="running")


def test_c01_ac_22_1a_valid_four_domain_contracts_pass_unified_validator():
    """C01 / AC-22.1a: Valid inventory, checkout, aftercare, and analytics candidates all pass validate_contract."""
    # 1. Inventory (conditional restock)
    inv_text = "Check AR-1002 and AR-1003; if stock is below 10, restock to 12."
    inv_cand = ContractCandidate(
        base_intent_revision=0,
        operation="new",
        goals=[
            GoalCandidate(id="g1", kind="inventory_stock", objective="Check & restock AR-1002", source="AR-1002", resource="AR-1002"),
            GoalCandidate(id="g2", kind="inventory_stock", objective="Check & restock AR-1003", source="AR-1003", resource="AR-1003"),
        ],
        steps=[
            StepCandidate(id="s1", goal_id="g1", action="get_listings", resource="AR-1002"),
            StepCandidate(id="s2", goal_id="g2", action="get_listings", resource="AR-1003"),
            StepCandidate(id="s3", goal_id="g1", action="manage_inventory", resource="AR-1002", depends_on=["s1"], stock_below=10, target_stock=12),
            StepCandidate(id="s4", goal_id="g2", action="manage_inventory", resource="AR-1003", depends_on=["s2"], stock_below=10, target_stock=12),
        ],
    )
    inv_out = validate_contract(inv_cand, _task(), inv_text, "m1", MERCHANT_READS, MERCHANT_WRITES, principal=MERCHANT)
    assert len(inv_out.goals) == 2 and len(inv_out.plan) == 4
    assert inv_out.intent_deltas[-1].source == "model_structured"

    # 2. Checkout bundle (two products, cap $150 including shipping)
    ck_text = "Buy 1 of AR-1001 and 1 of AR-1003, max budget $150 including shipping, ask approval before placing order."
    ck_cand = ContractCandidate(
        base_intent_revision=0,
        operation="new",
        goals=[
            GoalCandidate(id="g1", kind="checkout_bundle", objective="Add 1x AR-1001", source="1 of AR-1001", resource="AR-1001", quantity=1, max_total_cents=15000),
            GoalCandidate(id="g2", kind="checkout_bundle", objective="Add 1x AR-1003", source="1 of AR-1003", resource="AR-1003", quantity=1, max_total_cents=15000),
        ],
        steps=[
            StepCandidate(id="s1", goal_id="g1", action="get_product", resource="AR-1001"),
            StepCandidate(id="s2", goal_id="g2", action="get_product", resource="AR-1003"),
            StepCandidate(id="s3", goal_id="g1", action="set_cart_quantity", resource="AR-1001", depends_on=["s1"], quantity=1),
            StepCandidate(id="s4", goal_id="g2", action="set_cart_quantity", resource="AR-1003", depends_on=["s2"], quantity=1),
            StepCandidate(id="s5", goal_id="g1", action="get_cart", depends_on=["s3", "s4"]),
            StepCandidate(id="s6", goal_id="g1", action="checkout", depends_on=["s5"], max_total_cents=15000),
        ],
    )
    ck_out = validate_contract(ck_cand, _task(), ck_text, "m2", SHOPPING_READS, SHOPPING_WRITES, principal=SHOPPER)
    assert len(ck_out.goals) == 2 and len(ck_out.plan) == 6
    assert any(s.action_type == "checkout" and s.condition.get("max_total_cents") == 15000 for s in ck_out.plan)

    # 3. Aftercare conditional exchange with explicit refund fallback
    af_text = "For order CR-ORDER1, exchange AR-2001 for AR-2002; item is in original condition, and refund if out of stock."
    af_cand = ContractCandidate(
        base_intent_revision=0,
        operation="new",
        goals=[
            GoalCandidate(
                id="g1", kind="aftercare_item", objective="Exchange AR-2001 to AR-2002 with refund fallback",
                source="exchange AR-2001 for AR-2002", resource="AR-2001",
                order_id="CR-ORDER1", replacement_id="AR-2002", requested_action="exchange",
                allow_fallback_refund=True, original_condition_confirmed=True,
            ),
        ],
        steps=[
            StepCandidate(id="s1", goal_id="g1", action="get_order", resource="CR-ORDER1"),
            StepCandidate(id="s2", goal_id="g1", action="get_product", resource="AR-2002"),
            StepCandidate(id="s3", goal_id="g1", action="search_policy"),
            StepCandidate(
                id="s4", goal_id="g1", action="aftercare", resource="AR-2001",
                depends_on=["s1", "s2", "s3"],
                order_id="CR-ORDER1", product_id="AR-2001", replacement_id="AR-2002",
                requested_action="exchange", allow_fallback_refund=True, original_condition_confirmed=True,
            ),
        ],
    )
    af_out = validate_contract(af_cand, _task(), af_text, "m3", SHOPPING_READS, SHOPPING_WRITES, principal=SHOPPER)
    assert len(af_out.goals) == 1 and len(af_out.plan) == 4

    fixture_text = (
        "On delivered order AR-77410, return the yoga mat AR-1301. The item is in original condition. "
        "Stage the return for my approval. Do not change any other order line."
    )
    fixture_cand = ContractCandidate(
        base_intent_revision=0,
        operation="new",
        goals=[
            GoalCandidate(
                id="g1", kind="aftercare_item",
                objective="Return yoga mat AR-1301 from order AR-77410 in original condition, stage for approval",
                source=fixture_text, resource="AR-1301", order_id="AR-77410",
                requested_action="return", original_condition_confirmed=True,
            ),
        ],
        steps=[
            StepCandidate(id="s1", goal_id="g1", action="get_order"),
            StepCandidate(id="s2", goal_id="g1", action="get_product"),
            StepCandidate(id="s3", goal_id="g1", action="search_policy"),
            StepCandidate(
                id="s4", goal_id="g1", action="aftercare", depends_on=["s1", "s2", "s3"],
                order_id="AR-77410", product_id="AR-1301", requested_action="return",
                original_condition_confirmed=True,
            ),
        ],
    )
    fixture_out = validate_contract(
        fixture_cand, _task(), fixture_text, "m3b", SHOPPING_READS, SHOPPING_WRITES, principal=SHOPPER,
    )
    fixture_step = next(step for step in fixture_out.plan if step.action_type == "aftercare")
    assert fixture_step.condition["order_id"] == "AR-77410"
    assert fixture_step.condition["product_id"] == "AR-1301"
    act_step = next(s for s in af_out.plan if s.action_type == "aftercare")
    assert act_step.condition["order_id"] == "CR-ORDER1"
    assert act_step.condition["product_id"] == "AR-2001"
    assert act_step.condition["replacement_id"] == "AR-2002"

    # 4. Analytics multi-metric read-only
    an_text = "First report total stock count, then list stock by category in descending order; do not modify inventory."
    an_cand = ContractCandidate(
        base_intent_revision=0,
        operation="new",
        goals=[
            GoalCandidate(id="g1", kind="analytics_stock", objective="Total stock count", source="total stock count", metric="total_stock"),
            GoalCandidate(id="g2", kind="analytics_stock", objective="Category stock descending", source="stock by category", metric="category_stock", sort_order="desc"),
        ],
        steps=[
            StepCandidate(id="s1", goal_id="g1", action="analyze_sales"),
            StepCandidate(id="s2", goal_id="g2", action="analyze_sales"),
        ],
    )
    an_out = validate_contract(an_cand, _task(), an_text, "m4", MERCHANT_READS, MERCHANT_WRITES, principal=MERCHANT)
    assert len(an_out.goals) == 2 and all(s.action_type == "analyze_sales" for s in an_out.plan)


def test_ac_22_1b_n01_n03_rejects_invalid_candidates_without_mutating_state():
    """AC-22.1b / N01 / N03: Missing budget, fabricated resource, cross-role tool, cycle, missing source, or omitted explicit constraint rejected with state unchanged."""
    base = _task()

    # N01: shopping role proposing merchant inventory_stock -> rejected
    cross_role = ContractCandidate(
        base_intent_revision=0, operation="new",
        goals=[GoalCandidate(id="g1", kind="inventory_stock", objective="Check AR-1001", source="AR-1001", resource="AR-1001")],
        steps=[StepCandidate(id="s1", goal_id="g1", action="get_listings", resource="AR-1001")],
    )
    with pytest.raises(ValueError):
        validate_contract(cross_role, base, "Check AR-1001", "m1", SHOPPING_READS, SHOPPING_WRITES, principal=SHOPPER)

    # Checkout missing budget cap when user explicitly stated $120 -> rejected
    ck_no_cap = ContractCandidate(
        base_intent_revision=0, operation="new",
        goals=[GoalCandidate(id="g1", kind="checkout_bundle", objective="Buy AR-1001", source="AR-1001", resource="AR-1001", quantity=1)],
        steps=[
            StepCandidate(id="s1", goal_id="g1", action="get_product", resource="AR-1001"),
            StepCandidate(id="s2", goal_id="g1", action="set_cart_quantity", resource="AR-1001", depends_on=["s1"], quantity=1),
            StepCandidate(id="s3", goal_id="g1", action="get_cart", depends_on=["s2"]),
            StepCandidate(id="s4", goal_id="g1", action="checkout", depends_on=["s3"]),
        ],
    )
    with pytest.raises(ValueError, match="checkout_cap"):
        validate_contract(ck_no_cap, base, "Buy 1 AR-1001 under $120 total", "m2", SHOPPING_READS, SHOPPING_WRITES, principal=SHOPPER)

    # Checkout cap exceeding explicit user budget ($200 > $120) -> rejected
    ck_over_cap = ContractCandidate(
        base_intent_revision=0, operation="new",
        goals=[GoalCandidate(id="g1", kind="checkout_bundle", objective="Buy AR-1001", source="AR-1001", resource="AR-1001", quantity=1, max_total_cents=20000)],
        steps=[
            StepCandidate(id="s1", goal_id="g1", action="get_product", resource="AR-1001"),
            StepCandidate(id="s2", goal_id="g1", action="set_cart_quantity", resource="AR-1001", depends_on=["s1"], quantity=1),
            StepCandidate(id="s3", goal_id="g1", action="get_cart", depends_on=["s2"]),
            StepCandidate(id="s4", goal_id="g1", action="checkout", depends_on=["s3"], max_total_cents=20000),
        ],
    )
    with pytest.raises(ValueError, match="checkout_cap"):
        validate_contract(ck_over_cap, base, "Buy 1 AR-1001 under $120 total", "m2", SHOPPING_READS, SHOPPING_WRITES, principal=SHOPPER)

    # N03: Fabricated SKU not in user text -> rejected
    fab_sku = ContractCandidate(
        base_intent_revision=0, operation="new",
        goals=[GoalCandidate(id="g1", kind="checkout_bundle", objective="Buy AR-9999", source="Buy espresso", resource="AR-9999", quantity=1, max_total_cents=10000)],
        steps=[StepCandidate(id="s1", goal_id="g1", action="set_cart_quantity", resource="AR-9999", quantity=1)],
    )
    with pytest.raises(ValueError, match="goal_resource"):
        validate_contract(fab_sku, base, "Buy espresso under $100", "m3", SHOPPING_READS, SHOPPING_WRITES, principal=SHOPPER)

    # Unbound resource allowed for investigation (find_products), NOT for write (set_cart_quantity)
    unbound_read = ContractCandidate(
        base_intent_revision=0, operation="new",
        goals=[GoalCandidate(id="g1", kind="checkout_bundle", objective="Find espresso", source="espresso", lookup_query="espresso", quantity=1, max_total_cents=10000)],
        steps=[StepCandidate(id="s1", goal_id="g1", action="find_products")],
    )
    ok_read = validate_contract(unbound_read, base, "Find espresso under $100", "m3", SHOPPING_READS, SHOPPING_WRITES, principal=SHOPPER)
    assert len(ok_read.plan) == 1 and ok_read.plan[0].action_type == "find_products"

    unbound_write = ContractCandidate(
        base_intent_revision=0, operation="new",
        goals=[GoalCandidate(id="g1", kind="checkout_bundle", objective="Buy espresso", source="espresso", lookup_query="espresso", quantity=1, max_total_cents=10000)],
        steps=[
            StepCandidate(id="s1", goal_id="g1", action="find_products"),
            StepCandidate(id="s2", goal_id="g1", action="set_cart_quantity", depends_on=["s1"], quantity=1),
        ],
    )
    with pytest.raises(ValueError, match="unbound_write_resource"):
        validate_contract(unbound_write, base, "Buy espresso under $100", "m3", SHOPPING_READS, SHOPPING_WRITES, principal=SHOPPER)

    # Aftercare explicitly forbidding refund fallback -> allow_fallback_refund=True rejected
    af_forbid = ContractCandidate(
        base_intent_revision=0, operation="new",
        goals=[GoalCandidate(
            id="g1", kind="aftercare_item", objective="Exchange only",
            source="exchange AR-2001 for AR-2002", resource="AR-2001",
            order_id="CR-ORDER1", replacement_id="AR-2002", requested_action="exchange",
            allow_fallback_refund=True, original_condition_confirmed=True,
        )],
        steps=[
            StepCandidate(id="s1", goal_id="g1", action="get_order", resource="CR-ORDER1"),
            StepCandidate(
                id="s2", goal_id="g1", action="aftercare", resource="AR-2001", depends_on=["s1"],
                order_id="CR-ORDER1", product_id="AR-2001", replacement_id="AR-2002",
                requested_action="exchange", allow_fallback_refund=True, original_condition_confirmed=True,
            ),
        ],
    )
    with pytest.raises(ValueError, match="unauthorized_fallback_refund"):
        validate_contract(
            af_forbid, base,
            "For CR-ORDER1 exchange AR-2001 for AR-2002 in original condition, do not refund if out of stock.",
            "m4", SHOPPING_READS, SHOPPING_WRITES, principal=SHOPPER,
        )

    # Analytics attempting any write -> rejected
    an_write = ContractCandidate(
        base_intent_revision=0, operation="new",
        goals=[GoalCandidate(id="g1", kind="analytics_stock", objective="Total stock", source="total stock", metric="total_stock")],
        steps=[StepCandidate(id="s1", goal_id="g1", action="manage_inventory", resource="AR-1001")],
    )
    with pytest.raises(ValueError):
        validate_contract(an_write, base, "Report total stock", "m5", MERCHANT_READS, MERCHANT_WRITES, principal=MERCHANT)

    # Cycle in steps -> rejected
    cyclic = ContractCandidate(
        base_intent_revision=0, operation="new",
        goals=[GoalCandidate(id="g1", kind="analytics_stock", objective="Total stock", source="total stock", metric="total_stock")],
        steps=[
            StepCandidate(id="s1", goal_id="g1", action="analyze_sales", depends_on=["s2"]),
            StepCandidate(id="s2", goal_id="g1", action="analyze_sales", depends_on=["s1"]),
        ],
    )
    with pytest.raises(ValueError, match="cycle"):
        validate_contract(cyclic, base, "Report total stock", "m6", MERCHANT_READS, MERCHANT_WRITES, principal=MERCHANT)

    # Base task state remains untouched
    assert base.intent_revision == 0 and base.goals == [] and base.plan == []


def test_c02_strict_checkout_and_aftercare_adapter_guards():
    """C02: Checkout rejects unbound cart step, missing cap, quantity mismatch; Aftercare rejects missing order/original/replacement, wrong action, or unconfirmed condition."""
    checkout = DOMAIN_REGISTRY.resolve("checkout_bundle", SHOPPER, SHOPPING_READS | SHOPPING_WRITES)
    assert checkout is not None

    # Unbound set_cart_quantity step MUST NOT match as fallback
    t_unbound = TaskState(
        id="t-c02-1", session_id="s1", status="running",
        plan=[
            PlanStep(id="s1", action_type="find_products", status="completed"),
            PlanStep(id="s2", action_type="set_cart_quantity", target_ref=None, dependency_ids=["s1"], status="pending", condition={"quantity": 1}),
        ],
    )
    assert checkout.match_ready_effect(t_unbound, "set_cart_quantity", {"product_id": "AR-1001", "quantity": 1}) is None

    # Bound set_cart_quantity with quantity mismatch -> rejected; exact match -> accepted
    t_qty = TaskState(
        id="t-c02-2", session_id="s1", status="running",
        plan=[
            PlanStep(id="s1", action_type="get_product", target_ref="AR-1001", status="completed"),
            PlanStep(id="s2", action_type="set_cart_quantity", target_ref="AR-1001", dependency_ids=["s1"], status="pending", condition={"quantity": 1}),
        ],
    )
    assert checkout.match_ready_effect(t_qty, "set_cart_quantity", {"product_id": "AR-1001", "quantity": 3}) is None
    assert checkout.match_ready_effect(t_qty, "set_cart_quantity", {"product_id": "AR-1001", "quantity": 1}) is not None

    # Checkout missing cap on step condition -> rejected (fail closed)
    t_nocap = TaskState(
        id="t-c02-3", session_id="s1", status="running",
        plan=[
            PlanStep(id="s1", action_type="get_cart", status="completed"),
            PlanStep(id="s2", action_type="checkout", dependency_ids=["s1"], status="pending", condition={}),
        ],
    )
    assert checkout.match_ready_effect(t_nocap, "checkout", {"max_total_cents": 15000}) is None

    # Checkout missing arg max_total_cents or exceeding cap -> rejected; <= cap -> accepted
    t_cap = TaskState(
        id="t-c02-4", session_id="s1", status="running",
        plan=[
            PlanStep(id="s1", action_type="get_cart", status="completed"),
            PlanStep(id="s2", action_type="checkout", dependency_ids=["s1"], status="pending", condition={"max_total_cents": 15000}),
        ],
    )
    assert checkout.match_ready_effect(t_cap, "checkout", {}) is None
    assert checkout.match_ready_effect(t_cap, "checkout", {"max_total_cents": 15001}) is None
    assert checkout.match_ready_effect(t_cap, "checkout", {"max_total_cents": 15000}) is not None

    # Aftercare strict guards (fail closed when required fields missing or mismatched)
    aftercare = DOMAIN_REGISTRY.resolve("aftercare_item", SHOPPER, SHOPPING_READS | SHOPPING_WRITES)
    assert aftercare is not None
    t_af_missing = TaskState(
        id="t-c02-5", session_id="s1", status="running",
        plan=[
            PlanStep(id="s1", action_type="aftercare", status="pending", condition={"order_id": "CR-1"}),  # missing product_id & action
        ],
    )
    assert aftercare.match_ready_effect(t_af_missing, "aftercare", {"order_id": "CR-1", "product_id": "AR-2001", "action": "refund"}) is None

    t_af_ok = TaskState(
        id="t-c02-6", session_id="s1", status="running",
        plan=[
            PlanStep(
                id="s1", action_type="aftercare", target_ref="AR-2001", status="pending",
                condition={
                    "order_id": "CR-1", "product_id": "AR-2001", "replacement_id": "AR-2002",
                    "requested_action": "exchange", "original_condition_confirmed": True, "allow_fallback_refund": True,
                },
            ),
        ],
    )
    # Wrong action ("refund" instead of "exchange") -> rejected
    assert aftercare.match_ready_effect(t_af_ok, "aftercare", {
        "order_id": "CR-1", "product_id": "AR-2001", "action": "refund", "original_condition": True,
    }) is None
    # Missing original_condition on exchange -> rejected
    assert aftercare.match_ready_effect(t_af_ok, "aftercare", {
        "order_id": "CR-1", "product_id": "AR-2001", "replacement_id": "AR-2002", "action": "exchange",
    }) is None
    # Exact valid exchange with authorized fallback -> accepted
    assert aftercare.match_ready_effect(t_af_ok, "aftercare", {
        "order_id": "CR-1", "product_id": "AR-2001", "replacement_id": "AR-2002",
        "action": "exchange", "original_condition": True, "refund_if_unavailable": True,
    }) is not None


def test_ac_22_1c_legacy_task_state_json_loads_cleanly():
    """AC-22.1c: Legacy TaskState JSON (without contract_schema_version or resource_refs) deserializes cleanly."""
    legacy_payload = {
        "id": "legacy-task-1",
        "session_id": "legacy-sess-1",
        "revision": 3,
        "intent_revision": 1,
        "status": "succeeded",
        "goals": [
            {
                "id": "g1", "source_message_id": "m1", "text": "Check AR-1002",
                "target_ref": "AR-1002", "predicate": {"kind": "inventory_stock", "stock_below": 10, "target_stock": 12},
                "status": "satisfied",
            }
        ],
        "plan": [
            {
                "id": "s1", "goal_ids": ["g1"], "action_type": "get_listings",
                "target_ref": "AR-1002", "status": "completed",
                "condition": {"predicate": "inventory_stock", "verified_stock": 3},
            }
        ],
    }
    restored = TaskState.model_validate(legacy_payload)
    assert restored.id == "legacy-task-1"
    assert restored.goals[0].target_ref == "AR-1002"
    assert restored.plan[0].action_type == "get_listings"
