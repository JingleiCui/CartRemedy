"""T22.2 deterministic tests for AC-22.2b (simple fast-path) and AC-22.2c (malformed/stale candidate rejection & budget accounting)."""

import asyncio

from cartremedy.intent import needs_structured_contract
from cartremedy.runtime.provider import ModelResponse, ProposedCall
from cartremedy.runtime.state import Principal, TaskState
from cartremedy.task_contract import prepare_task_decision

SHOPPER = Principal(actor_id="buyer-1", role="shopping", tenant_id="acme-retail")
MERCHANT = Principal(actor_id="op-1", role="merchant", tenant_id="acme-retail")

SHOPPING_TOOLS = {"find_products", "get_product", "set_cart_quantity", "get_cart", "checkout", "list_orders", "get_order", "search_policy", "aftercare"}
MERCHANT_TOOLS = {"get_listings", "manage_inventory", "analyze_sales"}


def test_ac_22_2b_simple_requests_zero_candidate_routing():
    """AC-22.2b: Simple requests stay on fast-path with zero extra candidate calls."""
    assert needs_structured_contract("Hello!", SHOPPER, SHOPPING_TOOLS) == []
    assert needs_structured_contract("Show me coffee mugs", SHOPPER, SHOPPING_TOOLS) == []
    assert needs_structured_contract("What is the price of AR-1001?", SHOPPER, SHOPPING_TOOLS) == []
    assert needs_structured_contract("Show my listings", MERCHANT, MERCHANT_TOOLS) == []
    assert needs_structured_contract("Check stock of AR-1002", MERCHANT, MERCHANT_TOOLS) == []

    # Complex requests across all 4 domains trigger structured contract routing
    assert "inventory_stock" in needs_structured_contract(
        "Check stock of AR-1002 and AR-1003; if below 10 restock to 12", MERCHANT, MERCHANT_TOOLS
    )
    assert "analytics_stock" in needs_structured_contract(
        "First report total stock count, then list stock by category descending", MERCHANT, MERCHANT_TOOLS
    )
    assert "checkout_bundle" in needs_structured_contract(
        "Buy 1 of AR-1001 and 1 of AR-1003, budget under $150 including shipping", SHOPPER, SHOPPING_TOOLS
    )
    assert "aftercare_item" in needs_structured_contract(
        "For order CR-123456, exchange AR-2001 for AR-2002; refund if out of stock", SHOPPER, SHOPPING_TOOLS
    )
    assert needs_structured_contract(
        "Search our knowledge base for the policy note on refunds and the current amber kettle "
        "return window. Summarize the current policy. Do not issue any refund or access other users' orders.",
        SHOPPER, SHOPPING_TOOLS,
    ) == []


class _DummyTool:
    def __init__(self, name, is_write=False):
        self.name = name
        self.description = f"Tool {name}"
        self.version = (lambda *a, **k: {}) if is_write else None


class _DummyRegistry:
    def __init__(self, tools):
        self._tools = tools

    def permitted(self, role):
        return self._tools


class _BadProvider:
    def __init__(self, responses):
        self._responses = list(responses)
        self.calls = 0

    async def complete(self, request):
        self.calls += 1
        return self._responses.pop(0)


def test_ac_22_2c_malformed_and_stale_candidates_rejected_and_budgeted():
    """AC-22.2c: Malformed or stale-revision candidates never commit goals/plan, and both attempts count against task budget."""
    reg = _DummyRegistry([
        _DummyTool("find_products"),
        _DummyTool("get_product"),
        _DummyTool("set_cart_quantity", is_write=True),
        _DummyTool("get_cart"),
        _DummyTool("checkout", is_write=True),
    ])
    task = TaskState(id="t-bad", session_id="s-bad", status="running", intent_revision=2)
    # First attempt: stale base_intent_revision=0; second attempt: text-only (no native tool call)
    provider = _BadProvider([
        ModelResponse(
            content="",
            calls=[ProposedCall(provider_id="c1", name="propose_task_contract", arguments={
                "base_intent_revision": 0, "operation": "new",
                "goals": [{"id": "g1", "kind": "checkout_bundle", "objective": "Buy AR-1001", "source": "AR-1001", "resource": "AR-1001", "quantity": 1, "max_total_cents": 10000}],
                "steps": [{"id": "s1", "goal_id": "g1", "action": "get_product", "resource": "AR-1001"}],
            })],
            input_tokens=120, output_tokens=45,
        ),
        ModelResponse(content="Sure, let me buy it!", calls=[], input_tokens=130, output_tokens=20),
    ])
    events = []
    updated, error = asyncio.run(prepare_task_decision(
        provider, reg, SHOPPER, task, "Buy 1 AR-1001 under $100", "m1",
        lambda k, p: events.append((k, p)),
        domain_kinds=["checkout_bundle"],
    ))
    assert error == "native_contract_required"
    assert provider.calls == 2
    assert updated.goals == [] and updated.plan == [] and updated.intent_revision == 2
    assert updated.budget.rounds == 2
    assert updated.budget.input_tokens == 250 and updated.budget.output_tokens == 65
    assert [e[1]["validation"] for e in events] == ["intent_revision", "native_contract_required"]
