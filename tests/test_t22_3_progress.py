"""T22.3 tests for AC-22.3a/b/c/d: resource-bound observe_read, canonical progress signature, and local subgraph revision."""

import pytest

from cartremedy.planner import advance_step_on_read, local_replan, progress_signature, refresh_inventory_subgraph
from cartremedy.runtime.state import Goal, PlanStep, TaskState


def test_ac_22_3a_resource_bound_read_advancement_across_domains():
    """AC-22.3a / N02: Reading A cannot complete B; empty or mismatched results do not advance steps."""
    # Checkout: reading AR-1003 cannot advance AR-1001 step; empty product result cannot advance either
    ck_steps = [
        PlanStep(id="s1", action_type="get_product", target_ref="AR-1001", condition={"predicate": "checkout_bundle"}),
        PlanStep(id="s2", action_type="get_product", target_ref="AR-1003", condition={"predicate": "checkout_bundle"}),
    ]
    # Empty data for AR-1001 -> rejected
    out, done = advance_step_on_read(ck_steps, "get_product", {"product_id": "AR-1001"}, {"status": "ok", "data": {}})
    assert done is None and all(s.status == "pending" for s in out)

    # Mismatched product_id in result body (asked AR-1001, got AR-1003) -> rejected
    out, done = advance_step_on_read(
        ck_steps, "get_product", {"product_id": "AR-1001"},
        {"status": "ok", "data": {"product": {"product_id": "AR-1003", "price": 25.0, "in_stock": True}}},
    )
    assert done is None and all(s.status == "pending" for s in out)

    # Valid read for AR-1001 -> advances ONLY s1, leaves s2 pending
    out, done = advance_step_on_read(
        ck_steps, "get_product", {"product_id": "AR-1001"},
        {"status": "ok", "data": {"product": {"product_id": "AR-1001", "price": 45.0, "in_stock": True}}},
    )
    assert done == "s1"
    assert out[0].status == "completed" and "verified_fact" in out[0].condition
    assert out[1].status == "pending"

    # Aftercare: reading wrong order cannot advance bound order step
    af_steps = [
        PlanStep(id="o1", action_type="get_order", target_ref="CR-ORDER1", condition={"predicate": "aftercare_item"}),
    ]
    out, done = advance_step_on_read(
        af_steps, "get_order", {"order_id": "CR-ORDER1"},
        {"status": "ok", "data": {"order_id": "CR-OTHER9", "status": "delivered"}},
    )
    assert done is None and out[0].status == "pending"

    out, done = advance_step_on_read(
        af_steps, "get_order", {"order_id": "CR-ORDER1"},
        {"status": "ok", "data": {"order_id": "CR-ORDER1", "status": "delivered", "items": [{"product_id": "AR-2001"}]}},
    )
    assert done == "o1" and out[0].status == "completed"

    # Analytics: empty rows cannot advance analyze_sales step
    an_steps = [
        PlanStep(id="a1", action_type="analyze_sales", condition={"predicate": "analytics_stock", "metric": "total_stock"}),
    ]
    out, done = advance_step_on_read(
        an_steps, "analyze_sales", {"sql": "SELECT SUM(stock) FROM listings"},
        {"status": "ok", "data": {"columns": ["total"], "rows": []}},
    )
    assert done is None and out[0].status == "pending"

    out, done = advance_step_on_read(
        an_steps, "analyze_sales", {"sql": "SELECT SUM(stock) FROM listings"},
        {"status": "ok", "data": {"columns": ["total"], "rows": [[120]]}},
    )
    assert done == "a1" and out[0].status == "completed" and out[0].condition["verified_fact"]["row_count"] == 1


def test_ac_22_3b_canonical_progress_signature_ignores_random_call_ids():
    """AC-22.3b: Same canonical verified facts with different random evidence/call IDs produce identical progress_signature."""
    g1 = Goal(id="g1", source_message_id="m1", text="Buy AR-1001", target_ref="AR-1001", predicate={"kind": "checkout_bundle"})
    s_a = [
        PlanStep(
            id="s1", goal_ids=["g1"], action_type="get_product", target_ref="AR-1001",
            status="completed", evidence_id="call-random-111",
            condition={"predicate": "checkout_bundle", "verified_fact": {"kind": "product", "resource": "AR-1001", "price_cents": 4500}},
        )
    ]
    s_b = [
        PlanStep(
            id="s1", goal_ids=["g1"], action_type="get_product", target_ref="AR-1001",
            status="completed", evidence_id="call-random-999",
            condition={"predicate": "checkout_bundle", "verified_fact": {"kind": "product", "resource": "AR-1001", "price_cents": 4500}},
        )
    ]
    sig_a = progress_signature(s_a, [g1], [], intent_revision=1, plan_revision=1)
    sig_b = progress_signature(s_b, [g1], [], intent_revision=1, plan_revision=1)
    assert sig_a == sig_b

    # Changing actual verified fact value MUST change the signature
    s_c = [
        PlanStep(
            id="s1", goal_ids=["g1"], action_type="get_product", target_ref="AR-1001",
            status="completed", evidence_id="call-random-999",
            condition={"predicate": "checkout_bundle", "verified_fact": {"kind": "product", "resource": "AR-1001", "price_cents": 5200}},
        )
    ]
    sig_c = progress_signature(s_c, [g1], [], intent_revision=1, plan_revision=1)
    assert sig_c != sig_a


def test_ac_22_3c_3d_local_replan_and_stale_refresh_preserve_receipts():
    """AC-22.3c / 22.3d / N11: Local replan and stale refresh preserve completed steps & receipts while revising only affected subgraph."""
    existing = [
        PlanStep(id="r1", goal_ids=["g1"], action_type="get_product", target_ref="AR-1001", status="completed"),
        PlanStep(id="w1", goal_ids=["g1"], action_type="set_cart_quantity", target_ref="AR-1001", dependency_ids=["r1"], status="completed", receipt_id="rcpt-cart-1"),
        PlanStep(id="r2", goal_ids=["g1"], action_type="get_cart", dependency_ids=["w1"], status="pending"),
        PlanStep(id="w2", goal_ids=["g1"], action_type="checkout", dependency_ids=["r2"], status="pending", condition={"max_total_cents": 15000}),
    ]
    proposed = [
        PlanStep(id="r2_new", goal_ids=["g1"], action_type="get_cart", dependency_ids=["w1"], status="pending"),
        PlanStep(id="w2_new", goal_ids=["g1"], action_type="checkout", dependency_ids=["r2_new"], status="pending", condition={"max_total_cents": 12000}),
    ]
    merged = local_replan(existing, proposed)
    by_id = {s.id: s for s in merged}
    assert "w1" in by_id and by_id["w1"].receipt_id == "rcpt-cart-1" and by_id["w1"].status == "completed"
    assert "w2_new" in by_id and by_id["w2_new"].condition["max_total_cents"] == 12000
    assert "w2" not in by_id

    # AC-22.3d: Inventory stale refresh preserves completed read on other SKU while invalidating only stale SKU descendants
    inv_steps = [
        PlanStep(id="ra", goal_ids=["ga"], action_type="get_listings", target_ref="AR-1002", status="completed", condition={"predicate": "inventory_stock", "verified_stock": 3}),
        PlanStep(id="wa", goal_ids=["ga"], action_type="manage_inventory", target_ref="AR-1002", dependency_ids=["ra"], status="pending"),
        PlanStep(id="rb", goal_ids=["gb"], action_type="get_listings", target_ref="AR-1003", status="completed", condition={"predicate": "inventory_stock", "verified_stock": 17}),
    ]
    refreshed, affected = refresh_inventory_subgraph(inv_steps, "AR-1002")
    assert affected == ["wa"]
    assert next(s for s in refreshed if s.id == "wa").status == "skipped"
    assert next(s for s in refreshed if s.id == "rb").status == "completed"
    assert any(s.action_type == "get_listings" and s.target_ref == "AR-1002" and s.status == "pending" for s in refreshed)
