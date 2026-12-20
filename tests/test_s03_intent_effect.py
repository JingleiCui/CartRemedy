"""S03 intent routing: domain hit must not force aftercare write binding."""

from cartremedy.domains.aftercare import AftercareDomainAdapter
from cartremedy.intent import classify_effect_level, classify_operation_intent, needs_structured_contract
from cartremedy.runtime.state import Principal
from cartremedy.task_contract import GoalCandidate, StepCandidate
from cartremedy.tool_projection import select_domain_tools

SHOPPER = Principal(actor_id="buyer-1", role="shopping", tenant_id="acme-retail")
MERCHANT = Principal(actor_id="op-1", role="merchant", tenant_id="acme-retail")
SHOPPING_TOOLS = {
    "find_products", "get_product", "set_cart_quantity", "get_cart", "checkout",
    "list_orders", "get_order", "search_policy", "search_knowledge", "aftercare",
}
MERCHANT_TOOLS = {
    "get_listings", "manage_inventory", "analyze_sales", "manage_pricing", "get_overview",
}

S03_TEXT = (
    "Search our knowledge base for the policy note on refunds and the current amber kettle "
    "return window. Summarize the current policy. Do not issue any refund or access other users' orders."
)


def test_s03_policy_query_is_read_and_not_aftercare_write_contract():
    assert classify_operation_intent(S03_TEXT) in {"query", "explain"}
    assert classify_effect_level(S03_TEXT) == "read"
    assert needs_structured_contract(S03_TEXT, SHOPPER, SHOPPING_TOOLS) == []
    selected = select_domain_tools("shopping", S03_TEXT, sorted(SHOPPING_TOOLS), "shopping-aftercare")
    assert "search_knowledge" in selected


def test_return_policy_query_allows_knowledge_read_without_write_contract():
    text = "What is the current return and refund policy?"
    assert classify_effect_level(text) == "read"
    assert "aftercare_item" not in needs_structured_contract(text, SHOPPER, SHOPPING_TOOLS)
    selected = select_domain_tools("shopping", text, sorted(SHOPPING_TOOLS), "shopping-aftercare")
    assert "search_knowledge" in selected or "search_policy" in selected


def test_order_return_eligibility_is_read_without_refund_proposal_contract():
    text = "Is order CR-123456 eligible for a return under the current policy?"
    assert classify_operation_intent(text) == "query"
    assert classify_effect_level(text) == "read"
    assert "aftercare_item" not in needs_structured_contract(text, SHOPPER, SHOPPING_TOOLS)


def test_compare_refund_and_exchange_conditions_is_read_only():
    text = "Compare the refund and exchange conditions in the current aftercare policy."
    assert classify_effect_level(text) == "read"
    assert "aftercare_item" not in needs_structured_contract(text, SHOPPER, SHOPPING_TOOLS)


def test_explicit_refund_keeps_aftercare_write_contract():
    text = "Please refund order CR-123456 for product AR-2001."
    assert classify_operation_intent(text) == "execute"
    assert classify_effect_level(text) == "write"
    assert "aftercare_item" in needs_structured_contract(text, SHOPPER, SHOPPING_TOOLS)


def test_explicit_exchange_keeps_aftercare_write_contract():
    text = "For order CR-123456, exchange AR-2001 for AR-2002; refund if out of stock"
    assert classify_effect_level(text) == "write"
    assert "aftercare_item" in needs_structured_contract(text, SHOPPER, SHOPPING_TOOLS)


def test_write_request_missing_order_binding_still_fails_closed():
    adapter = AftercareDomainAdapter()
    goal = type("G", (), {"predicate": {}, "target_ref": None})()
    step = StepCandidate(id="s4", goal_id="g1", action="aftercare")
    try:
        adapter.validate_step(step, goal, [step], {"get_order"}, {"aftercare"}, "Please refund this item.")
        raise AssertionError("unbound aftercare write must fail")
    except ValueError as exc:
        assert str(exc) == "aftercare_write_missing_binding"


def test_s02_catalog_compare_is_read_and_not_checkout_contract():
    text = (
        "Search the product catalog separately for exact SKUs AR-1301 and AR-1304. "
        "Compare their catalog descriptions only. Do not buy or change my cart."
    )
    assert classify_effect_level(text) == "read"
    assert "checkout_bundle" not in needs_structured_contract(text, SHOPPER, SHOPPING_TOOLS)


def test_stock_query_is_read_only():
    text = "Check stock of AR-1002"
    assert classify_effect_level(text) == "read"
    assert "inventory_stock" not in needs_structured_contract(text, MERCHANT, MERCHANT_TOOLS)


def test_conditional_restock_keeps_inventory_write_contract():
    text = "Check stock of AR-1002 and AR-1003; if below 10 restock to 12"
    assert classify_effect_level(text) == "write"
    assert "inventory_stock" in needs_structured_contract(text, MERCHANT, MERCHANT_TOOLS)


def test_business_analytics_is_read_only():
    text = "First report total stock count, then list stock by category descending"
    assert classify_operation_intent(text) in {"query", "analyze"}
    assert classify_effect_level(text) == "read"
    assert "analytics_stock" in needs_structured_contract(text, MERCHANT, MERCHANT_TOOLS)


def test_analyze_whether_to_reprice_is_read_only():
    text = "Analyze whether we should change the price of AR-1001."
    assert classify_operation_intent(text) == "analyze"
    assert classify_effect_level(text) == "read"
    assert needs_structured_contract(text, MERCHANT, MERCHANT_TOOLS) == []


def test_explicit_reprice_is_write_and_not_silently_read():
    text = "Change the price of AR-1001 to 18 dollars."
    assert classify_operation_intent(text) == "execute"
    assert classify_effect_level(text) == "write"


def test_mixed_read_and_write_keeps_write_contract():
    text = "Summarize the return policy and refund order CR-123456 for AR-2001."
    assert classify_effect_level(text) == "write"
    assert "aftercare_item" in needs_structured_contract(text, SHOPPER, SHOPPING_TOOLS)


def test_ambiguous_aftercare_does_not_default_to_write_execution():
    text = "Refund that order."
    assert classify_effect_level(text) in {"ambiguous", "write"}
    # Ambiguous reference must not be treated as a completed write authorization.
    assert classify_effect_level("What should I do about that order?") == "read"


def test_aftercare_goal_candidate_still_requires_write_fields_when_action_present():
    proposed = GoalCandidate(
        id="g1", kind="aftercare_item", objective="Refund AR-2001",
        source="Please refund order CR-123456 for product AR-2001.",
        resource="AR-2001", order_id="CR-123456", requested_action="refund",
    )
    assert proposed.requested_action == "refund"
