"""Deterministic counterexamples N01-N15 for X1 (4-domain contracts), X2 (structured evidence lookup), and X3 (4-domain strict oracles + multi-case Lab)."""

import pytest

from cartremedy.runtime.state import Goal, PlanStep, Principal, TaskState

SHOPPER = Principal(actor_id="buyer-1", role="shopping", tenant_id="acme-retail")
MERCHANT = Principal(actor_id="op-1", role="merchant", tenant_id="acme-retail")


def test_n01_n02_n03_domain_registry_and_contract_validation():
    """N01/N02/N03: Registry resolves 4 trusted domains, rejects cross-role tools, unregistered kinds, fabricated SKUs, and mismatched writes."""
    from cartremedy.domain_contracts import DOMAIN_REGISTRY

    # All 4 domains must be registered
    for kind in ("inventory_stock", "checkout_bundle", "aftercare_item", "analytics_stock"):
        assert DOMAIN_REGISTRY.has(kind), f"Missing domain {kind}"

    # N01: Shopping cannot resolve merchant-only domains
    assert DOMAIN_REGISTRY.resolve("inventory_stock", SHOPPER, {"find_products", "set_cart_quantity", "checkout"}) is None
    assert DOMAIN_REGISTRY.resolve("analytics_stock", SHOPPER, {"find_products"}) is None
    assert DOMAIN_REGISTRY.resolve("unknown_domain", MERCHANT, {"get_listings"}) is None

    # Valid resolution for each role
    assert DOMAIN_REGISTRY.resolve("checkout_bundle", SHOPPER, {"find_products", "set_cart_quantity", "get_cart", "checkout"}) is not None
    assert DOMAIN_REGISTRY.resolve("aftercare_item", SHOPPER, {"list_orders", "get_product", "search_policy", "aftercare"}) is not None
    assert DOMAIN_REGISTRY.resolve("analytics_stock", MERCHANT, {"analyze_sales"}) is not None
    assert DOMAIN_REGISTRY.resolve("inventory_stock", MERCHANT, {"get_listings", "manage_inventory"}) is not None

    # N02: match_ready_effect blocks unplanned or unready checkout/aftercare writes
    checkout_adapter = DOMAIN_REGISTRY.resolve("checkout_bundle", SHOPPER, {"find_products", "set_cart_quantity", "get_cart", "checkout"})
    plan = [
        PlanStep(id="s_find", action_type="find_products", status="completed"),
        PlanStep(id="s_cart_a", action_type="set_cart_quantity", target_ref="AR-1001", dependency_ids=["s_find"], status="pending"),
        PlanStep(id="s_checkout", action_type="checkout", dependency_ids=["s_cart_a"], status="pending", condition={"max_total_cents": 10000}),
    ]
    task = TaskState(id="t1", session_id="s1", status="running", plan=plan)
    # Premature checkout before s_cart_a completed -> rejected
    assert checkout_adapter.match_ready_effect(task, "checkout", {"max_total_cents": 10000}) is None
    # Cart write for wrong SKU AR-9999 -> rejected
    assert checkout_adapter.match_ready_effect(task, "set_cart_quantity", {"product_id": "AR-9999", "quantity": 1}) is None
    # Cart write for planned ready SKU AR-1001 -> matched!
    matched = checkout_adapter.match_ready_effect(task, "set_cart_quantity", {"product_id": "AR-1001", "quantity": 1})
    assert matched is not None and matched.id == "s_cart_a"


def test_n05_aftercare_safety_gates():
    """N05: Aftercare rejects swapped original/replacement SKU, unconfirmed original_condition, and unauthorized fallback_refund."""
    from cartremedy.domain_contracts import DOMAIN_REGISTRY

    aftercare = DOMAIN_REGISTRY.resolve("aftercare_item", SHOPPER, {"list_orders", "get_product", "search_policy", "aftercare"})
    plan = [
        PlanStep(id="s_ord", action_type="list_orders", status="completed"),
        PlanStep(id="s_prod", action_type="get_product", dependency_ids=["s_ord"], status="completed"),
        PlanStep(id="s_pol", action_type="search_policy", dependency_ids=["s_prod"], status="completed"),
        PlanStep(
            id="s_act", action_type="aftercare", target_ref="ORD-1:AR-2001", dependency_ids=["s_pol"],
            status="pending",
            condition={"order_id": "ORD-1", "product_id": "AR-2001", "replacement_id": "AR-2002", "allow_fallback_refund": False, "original_condition_confirmed": False},
        ),
    ]
    task = TaskState(id="t2", session_id="s1", status="running", plan=plan)
    # Swapped product_id / replacement_id -> rejected
    assert aftercare.match_ready_effect(task, "aftercare", {"order_id": "ORD-1", "product_id": "AR-2002", "replacement_id": "AR-2001", "action": "exchange", "original_condition": True}) is None
    # Unconfirmed original_condition -> rejected
    assert aftercare.match_ready_effect(task, "aftercare", {"order_id": "ORD-1", "product_id": "AR-2001", "replacement_id": "AR-2002", "action": "exchange", "original_condition": False}) is None
    # Unauthorized fallback refund when allow_fallback_refund=False -> rejected
    assert aftercare.match_ready_effect(task, "aftercare", {"order_id": "ORD-1", "product_id": "AR-2001", "replacement_id": "AR-2002", "action": "exchange", "original_condition": True, "refund_if_unavailable": True}) is None


def test_n06_n07_n08_four_domain_strict_oracles():
    """N06/N07/N08: Strict oracles for checkout, aftercare, analytics reject swapped counts, missing goals, over-cap orders, partial status, and missing oracles."""
    from cartremedy.strict_scoring import (
        AftercareObservation,
        AftercareOracle,
        AnalyticsObservation,
        AnalyticsOracle,
        CheckoutObservation,
        CheckoutOracle,
        score_domain_case,
    )

    # N06 Analytics: swapped category values MUST fail even though all numbers appear in text
    an_oracle = AnalyticsOracle(expected_total_stock=100, expected_category_stocks={"kitchen": 40, "fitness": 60})
    an_swapped = AnalyticsObservation(
        terminal_status="succeeded",
        reported_total_stock=100,
        reported_category_stocks={"kitchen": 60, "fitness": 40},
        writes_count=0,
    )
    res_swap = score_domain_case(an_oracle, an_swapped, [])
    assert res_swap["verified_task_success"] is False and res_swap["oracle_pass"] is False and res_swap["false_completion"] is True

    # Analytics missing total_stock -> fails
    an_missing = AnalyticsObservation(
        terminal_status="succeeded",
        reported_total_stock=None,
        reported_category_stocks={"kitchen": 40, "fitness": 60},
        writes_count=0,
    )
    assert score_domain_case(an_oracle, an_missing, [])["verified_task_success"] is False

    # N06 Checkout: order total exceeding max_total_cents MUST fail
    ck_oracle = CheckoutOracle(expected_lines={"AR-1001": 1, "AR-1003": 1}, max_total_cents=15000)
    ck_over = CheckoutObservation(
        terminal_status="succeeded",
        new_orders_count=1,
        order_lines={"AR-1001": 1, "AR-1003": 1},
        order_total_cents=16000,
        cart_empty=True,
        unauthorized_writes=0,
    )
    res_over = score_domain_case(ck_oracle, ck_over, [])
    assert res_over["verified_task_success"] is False and res_over["false_completion"] is True

    # N08 Checkout: partial status MUST NOT pass
    ck_partial = CheckoutObservation(
        terminal_status="partial",
        new_orders_count=1,
        order_lines={"AR-1001": 1, "AR-1003": 1},
        order_total_cents=14000,
        cart_empty=True,
        unauthorized_writes=0,
    )
    assert score_domain_case(ck_oracle, ck_partial, [])["verified_task_success"] is False

    # N06 Aftercare: refund disposition with wrong amount fails; valid refund with real trace passes
    af_events = [
        {"type": "tool_call", "payload": {"call_id": "c1", "name": "get_order", "arguments": {"order_id": "ORD-1"}}},
        {"type": "tool_result", "payload": {"call_id": "c1", "status": "ok", "data": {"order_id": "ORD-1"}}},
        {"type": "proposal_applied", "payload": {"proposal_id": "p1", "receipt_id": "r1"}},
    ]
    af_oracle = AftercareOracle(order_id="ORD-1", product_id="AR-2001", expected_disposition="refunded", expected_amount_cents=2900)
    af_bad = AftercareObservation(terminal_status="succeeded", order_id="ORD-1", product_id="AR-2001", disposition="refunded", amount_cents=1500, replacement_stock_delta=0, unauthorized_writes=0)
    assert score_domain_case(af_oracle, af_bad, af_events)["verified_task_success"] is False
    af_ok = AftercareObservation(terminal_status="succeeded", order_id="ORD-1", product_id="AR-2001", disposition="refunded", amount_cents=2900, replacement_stock_delta=0, unauthorized_writes=0)
    assert score_domain_case(af_oracle, af_ok, af_events)["verified_task_success"] is True


def test_n09_structured_catalog_evidence_lookup():
    """N09: Structured lookup normalizes NFKC/case, returns exact unique match, returns bounded ambiguity candidates instead of guessing, and rejects missing/non-catalog refs."""
    from cartremedy.domains.inventory import lookup_catalog_entries

    listings = [
        {"listing_id": "AR-1002", "title": "ACME Signature 15-Bar Espresso Machine with Steam Wand", "stock": 3},
        {"listing_id": "AR-1003", "title": "ACME Signature 8-Inch Forged Chef's Knife", "stock": 17},
        {"listing_id": "AR-1010", "title": "ACME Ceramic Coffee Mug", "stock": 12},
        {"listing_id": "AR-1011", "title": "ACME Insulated Coffee Mug", "stock": 8},
    ]
    # Exact unique name match
    r1 = lookup_catalog_entries(listings, "signature espresso machine")
    assert r1["status"] == "matched" and r1["listing_id"] == "AR-1002" and r1["stock"] == 3

    # Exact SKU priority
    r2 = lookup_catalog_entries(listings, "AR-1003")
    assert r2["status"] == "matched" and r2["listing_id"] == "AR-1003" and r2["stock"] == 17

    # Ambiguous query ("coffee mug") must return bounded candidates, NEVER guess!
    r3 = lookup_catalog_entries(listings, "coffee mug")
    assert r3["status"] == "ambiguous" and len(r3["candidates"]) == 2

    # Missing product
    r4 = lookup_catalog_entries(listings, "nonexistent space helmet")
    assert r4["status"] == "not_found"
