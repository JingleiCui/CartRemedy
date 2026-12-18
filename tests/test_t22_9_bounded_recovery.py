"""Deterministic and recovery tests for T22.9 (evidence-driven bounded multi-domain self-recovery)."""

import pytest

from cartremedy.planner import (
    derive_progress,
    progress_signature,
    refresh_domain_subgraph,
)
from cartremedy.runtime.state import Goal, PlanStep


def test_t22_9_progress_signature_ignores_plan_revision_without_new_facts():
    """AC-22.9a: Same facts under a new plan_revision must NOT count as progress."""
    goals = [Goal(id="g1", text="buy item", source_message_id="m1", status="open")]
    steps = [
        PlanStep(
            id="s1",
            goal_ids=["g1"],
            action_type="view_cart",
            target_ref="CART-1",
            status="completed",
            condition={"verified_fact": {"total_cents": 5000}},
        ),
        PlanStep(
            id="s2",
            goal_ids=["g1"],
            dependency_ids=["s1"],
            action_type="checkout",
            target_ref="CART-1",
            status="pending",
        ),
    ]
    sig_rev0 = progress_signature(steps, goals, [], intent_revision=1, plan_revision=0)
    sig_rev1 = progress_signature(steps, goals, [], intent_revision=1, plan_revision=1)
    assert sig_rev0 == sig_rev1, "Incrementing plan_revision without new verified facts must not change progress_signature"

    # Adding a real receipt MUST change progress_signature
    steps_with_receipt = [
        steps[0],
        steps[1].model_copy(update={"status": "completed", "receipt_id": "rcpt-1"}),
    ]
    sig_done = progress_signature(steps_with_receipt, goals, [], intent_revision=1, plan_revision=1)
    assert sig_done != sig_rev0


def test_t22_9_checkout_refresh_preserves_cart_receipt_and_invalidates_pending_checkout():
    """AC-22.9b: Checkout price/quote change refreshes view_cart while preserving completed cart receipts."""
    steps = [
        PlanStep(
            id="add_cart",
            goal_ids=["g1"],
            action_type="set_cart_quantity",
            target_ref="AR-1001",
            status="completed",
            receipt_id="rcpt-cart-1",
        ),
        PlanStep(
            id="read_cart",
            goal_ids=["g1"],
            dependency_ids=["add_cart"],
            action_type="view_cart",
            target_ref="CART-1",
            status="completed",
            condition={"verified_fact": {"total_cents": 4200}},
        ),
        PlanStep(
            id="do_checkout",
            goal_ids=["g1"],
            dependency_ids=["read_cart"],
            action_type="checkout",
            target_ref="CART-1",
            status="pending",
            condition={"max_total_cents": 5000},
        ),
    ]
    updated, invalidated = refresh_domain_subgraph(
        steps,
        reason="checkout_quote_changed",
        read_action="view_cart",
        target_ref="CART-1",
        predicate="checkout_quote",
    )
    assert "do_checkout" in invalidated
    by_id = {s.id: s for s in updated}
    # Completed cart receipt MUST be preserved intact
    assert by_id["add_cart"].status == "completed"
    assert by_id["add_cart"].receipt_id == "rcpt-cart-1"
    # Pending checkout step invalidated
    assert by_id["do_checkout"].status == "skipped"
    assert by_id["do_checkout"].condition.get("invalidation_reason") == "checkout_quote_changed"
    # Fresh view_cart read scheduled
    fresh_reads = [s for s in updated if s.action_type == "view_cart" and s.status == "pending"]
    assert len(fresh_reads) == 1
    assert fresh_reads[0].target_ref == "CART-1"


def test_t22_9_aftercare_refresh_preserves_completed_order_check_and_never_self_authorizes_refund():
    """AC-22.9c: Aftercare stock/policy refresh schedules fresh get_product without adding unauthorized refund write."""
    steps = [
        PlanStep(
            id="read_order",
            goal_ids=["g1"],
            action_type="list_orders",
            target_ref="ORD-1",
            status="completed",
            condition={"verified_fact": {"order_id": "ORD-1"}},
        ),
        PlanStep(
            id="read_prod",
            goal_ids=["g1"],
            dependency_ids=["read_order"],
            action_type="get_product",
            target_ref="AR-2001",
            status="completed",
            condition={"verified_fact": {"stock": 2}},
        ),
        PlanStep(
            id="stage_aftercare",
            goal_ids=["g1"],
            dependency_ids=["read_prod"],
            action_type="aftercare",
            target_ref="ORD-1",
            status="pending",
            condition={"allow_refund_fallback": False},
        ),
    ]
    updated, invalidated = refresh_domain_subgraph(
        steps,
        reason="aftercare_stock_changed",
        read_action="get_product",
        target_ref="AR-2001",
        predicate="aftercare_item",
    )
    assert "stage_aftercare" in invalidated
    # No refund write step was fabricated
    assert not any(s.action_type == "aftercare" and s.status == "pending" for s in updated)
    # Fresh read step added
    assert any(s.action_type == "get_product" and s.target_ref == "AR-2001" and s.status == "pending" for s in updated)
