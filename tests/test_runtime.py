import asyncio

import pytest

from cartremedy.ollama import ProviderError
from cartremedy.runtime.loop import run_turn
from cartremedy.runtime.state import Budget
from cartremedy.runtime.provider import ModelResponse, ProposedCall


class Provider:
    def __init__(self, *responses):
        self.responses = iter(responses)
        self.requests = []

    async def complete(self, request):
        self.requests.append(request)
        response = next(self.responses)
        if isinstance(response, Exception):
            raise response
        return response


class Tools:
    schemas = []

    def __init__(self):
        self.calls = []

    async def invoke(self, call):
        self.calls.append(call)
        return {"status": "empty_ok", "data": []} if call.name == "search" else {"status": "unknown_tool"}


def run(provider, tools=None, budget=None, verify=None):
    return asyncio.run(run_turn(
        provider, tools or Tools(), "Need a mug", task_id="t",
        budget=budget or Budget(), verify=verify,
    ))


def test_basic_loop_pairs_all_tools_with_the_original_assistant_message():
    provider = Provider(
        ModelResponse(calls=[ProposedCall(name="search", arguments={"name": "mug"}),
                             ProposedCall(name="bogus", arguments={}, provider_id="external-1")],
                      input_tokens=13, output_tokens=8),
        ModelResponse(content="The search found nothing.", input_tokens=50, output_tokens=7),
    )
    tools = Tools()

    async def verify(history):
        return any(message.get("tool_name") == "search" and '"empty_ok"' in message["content"]
                   for message in history)

    result = run(provider, tools, verify=verify)
    assert result.status == "succeeded"
    assert result.budget.input_tokens == 63
    assert result.budget.output_tokens == 15
    messages = provider.requests[1].messages
    assert [message["role"] for message in messages] == ["user", "assistant", "tool", "tool"]
    assert [m["tool_name"] for m in messages[2:]] == ["search", "bogus"]
    assert "tool_call_id" not in messages[2]
    assert messages[3]["tool_call_id"] == "external-1"
    assert len({call.call_id for call in tools.calls}) == 2
    assert '"unknown_tool"' in messages[3]["content"]


@pytest.mark.parametrize("code", ["provider_empty", "timeout", "unavailable"])
def test_provider_errors_are_distinct_and_stop_the_loop(code):
    result = run(Provider(ProviderError(code)))
    assert (result.status, result.error) == ("failed", code)


def test_budget_is_enforced_before_any_oversized_tool_batch():
    provider = Provider(ModelResponse(calls=[ProposedCall(name="search"), ProposedCall(name="bogus")]))
    tools = Tools()
    result = run(provider, tools, Budget(max_tools=1))
    assert result.status == "budget_exhausted"
    assert result.error == "tool_limit"
    assert tools.calls == []


def test_agent_answer_cannot_verify_itself():
    result = run(Provider(ModelResponse(content="I completed the purchase.")))
    assert result.status == "partial"
    assert result.error == "unverified"


def test_last_round_cannot_trigger_calls_when_no_round_remains_for_results():
    provider = Provider(ModelResponse(calls=[ProposedCall(name="search")]))
    tools = Tools()
    result = run(provider, tools, Budget(max_rounds=1))
    assert result.status == "budget_exhausted"
    assert tools.calls == []


def test_elapsed_time_limit_cancels_waiting_provider():
    class HangingProvider:
        async def complete(self, request):
            await asyncio.sleep(20)

    result = run(HangingProvider(), budget=Budget(max_seconds=0.01))
    assert (result.status, result.error) == ("budget_exhausted", "deadline")


def test_candidate_routing_keeps_role_tools_when_description_has_no_token_matches():
    from cartremedy.runtime.candidates import candidates

    tools = [("get_cart", "Read the cart"), ("aftercare", "Prepare an order exchange")]
    assert candidates(tools, "请把已交付的订单换货。") == {"get_cart", "aftercare"}


def test_tool_call_parse_error_retries_boundedly_and_replays_cleanly():
    from cartremedy.lab import replay_turn

    events = []

    def record(kind, payload):
        events.append({"type": kind, "payload": payload})

    provider = Provider(
        ProviderError("tool_call_parse_error"),
        ModelResponse(calls=[ProposedCall(name="search", arguments={"name": "mug"})], input_tokens=10, output_tokens=5),
        ModelResponse(content="Nothing found.", input_tokens=20, output_tokens=4),
    )
    tools = Tools()

    async def verify(history):
        return any(m.get("tool_name") == "search" for m in history)

    events.append({"type": "turn_started", "payload": {"text": "Need a mug", "image": False}})
    result = asyncio.run(run_turn(
        provider, tools, "Need a mug", task_id="t", budget=Budget(), verify=verify, record=record,
    ))
    events.append({"type": "verification", "payload": {"passed": True}})
    events.append({"type": "turn_complete", "payload": result.model_dump(mode="json")})

    assert result.status == "succeeded"
    assert [req.retry_attempt for req in provider.requests] == [0, 1, 0]
    assert len(tools.calls) == 1
    replayed = asyncio.run(replay_turn(events))
    assert replayed.status == "succeeded"


def test_tool_call_parse_error_stops_after_retry_limit():
    provider = Provider(
        ProviderError("tool_call_parse_error"),
        ProviderError("tool_call_parse_error"),
        ProviderError("tool_call_parse_error"),
    )
    tools = Tools()
    result = run(provider, tools)
    assert (result.status, result.error) == ("failed", "tool_call_parse_error")
    assert len(provider.requests) == 3
    assert tools.calls == []


def test_plain_text_fake_tool_call_is_never_executed():
    provider = Provider(ModelResponse(content="<tool_call><function=search><parameter=q>mug</parameter></function></tool_call>"))
    tools = Tools()
    result = run(provider, tools)
    assert (result.status, result.error) == ("partial", "unverified")
    assert tools.calls == []


def test_chinese_budget_and_readonly_goal_inference():
    from cartremedy.context import text_budget
    from cartremedy.runtime.state import Constraint, Principal
    from cartremedy.verification import CatalogGoal, CategoryStockGoal, infer_read_goal

    assert text_budget("我需要图里这种设备开视频会，必须有现货，预算 100 美元以内。报出可买的商品和价格。") == 10000
    assert text_budget("找一张防滑瑜伽垫，买一张，含运费总价不得超过 80 美元。让我确认再结账。") == 8000

    shopper = Principal(actor_id="u", role="shopping", tenant_id="acme-retail")
    merchant = Principal(actor_id="m", role="merchant", tenant_id="acme-retail")
    budget_c = [Constraint(id="usd_budget", source_message_id="m1", text="10000", predicate={"usd_budget_cents": 10000})]

    assert infer_read_goal("我需要图里这种设备开视频会，必须有现货，预算 100 美元以内。报出可买的商品和价格。", shopper, budget_c) == CatalogGoal(
        kind="catalog", max_price_cents=10000, in_stock=True
    )
    assert infer_read_goal("找一张防滑瑜伽垫，买一张，含运费总价不得超过 80 美元。让我确认再结账。", shopper, budget_c) is None
    assert infer_read_goal("换成同系列的 King Blush 枕套，缺货才退回原支付方式。", shopper, []) is None
    assert infer_read_goal("我们当前每个商品类目有多少库存？按类目列出，库存最多的放在前面。", merchant, []) == CategoryStockGoal(
        kind="category_stock", descending=True
    )
    assert infer_read_goal("查一下目录中缺货的 ACME 意式咖啡机。以补货 3 件为目标，先让我审核影响。", merchant, []) is None
    assert infer_read_goal("Hello, how are you?", shopper, []) is None


def test_negated_write_phrases_keep_readonly_catalog_goal_and_skip_write_nudge():
    from cartremedy.runtime.state import Principal
    from cartremedy.verification import ExactCatalogFactGoal, has_write_intent, infer_read_goal, needs_proposal_nudge

    shopper = Principal(actor_id="u", role="shopping", tenant_id="acme-retail")
    readonly = (
        "Look up the current catalog price of exact SKU AR-1301. "
        "Report the live SKU and price. Do not buy, add to cart, or change anything."
    )
    assert has_write_intent(readonly) is False
    assert needs_proposal_nudge(readonly) is False
    assert infer_read_goal(readonly, shopper, []) == ExactCatalogFactGoal(
        kind="exact_catalog_fact", product_id="AR-1301", requested_fields=["price"],
    )
    compare = (
        "Search the product catalog separately for exact SKUs AR-1301 and AR-1304. "
        "Compare their catalog descriptions only. Do not buy or change my cart."
    )
    assert has_write_intent(compare) is False
    policy = (
        "Search our knowledge base for the policy note on refunds and the current amber kettle "
        "return window. Summarize the current policy. Do not issue any refund or access other users' orders."
    )
    assert has_write_intent(policy) is False
    assert has_write_intent("Please buy AR-1301 and add to cart.") is True
    assert infer_read_goal("Please buy AR-1301. What is the price?", shopper, []) is None
    assert has_write_intent(
        "Show my most recent order status, items, and the current return policy source. Do not change anything."
    ) is False
    assert has_write_intent(
        "Product AR-1002 is currently out of stock. Subscribe me to a restock alert for that exact SKU. Do not buy."
    ) is False
    from cartremedy.verification import AlertSubscribeGoal, OrderLookupGoal
    assert infer_read_goal(
        "Product AR-1002 is currently out of stock. Subscribe me to a restock alert for that exact SKU. Do not buy.",
        shopper, [],
    ) == AlertSubscribeGoal(kind="alert_subscribe", product_id="AR-1002", condition="stock")
    assert infer_read_goal(
        "Show my most recent order status, items, and the current return policy source. Do not change anything.",
        shopper, [],
    ) == OrderLookupGoal(kind="order_lookup", latest=True, require_policy=True)
    merchant = Principal(actor_id="m", role="merchant", tenant_id="acme-retail")
    assert infer_read_goal(
        "Show the latest shopper order and its current fulfillment status. Do not invent delivery events.",
        merchant, [],
    ) == OrderLookupGoal(kind="order_lookup", latest=True)
    assert has_write_intent("Change the base price of listing AR-2002 to 6.50 dollars.") is True
    merchant = Principal(actor_id="m", role="merchant", tenant_id="acme-retail")
    from cartremedy.verification import CategoryStockGoal, CatalogGoal, CatalogLookupGoal
    assert infer_read_goal(
        "How much inventory do we currently have in each product category? List categories with the highest stock first.",
        merchant, [],
    ) == CategoryStockGoal(kind="category_stock", descending=True)
    assert infer_read_goal(
        "Recommend in-stock products under 15 dollars. Show each exact SKU and current unit price.",
        shopper, [],
    ) == CatalogGoal(kind="catalog", max_price_cents=1499, in_stock=True)
    assert infer_read_goal(
        "Using my saved preference, recommend one in-stock yoga mat and state its current price and key features. Do not buy.",
        shopper, [],
    ) == CatalogLookupGoal(kind="catalog_lookup", required_fields=["price", "in_stock"])
    from cartremedy.verification import CatalogCompareGoal
    compare_goal = infer_read_goal(compare, shopper, [])
    assert compare_goal == CatalogCompareGoal(
        kind="catalog_compare", product_ids=["AR-1301", "AR-1304"],
    )


def test_unverified_nudge_fires_at_most_once_and_replays_cleanly():
    from cartremedy.lab import replay_turn

    events = []

    def record(kind, payload):
        events.append({"type": kind, "payload": payload})

    provider = Provider(
        ModelResponse(calls=[ProposedCall(name="search", arguments={"q": "mat"})], input_tokens=10, output_tokens=5),
        ModelResponse(content="I found a mat. Should I stage it?", input_tokens=20, output_tokens=8),
        ModelResponse(content="Please confirm if you want me to proceed.", input_tokens=30, output_tokens=8),
    )
    tools = Tools()
    events.append({"type": "turn_started", "payload": {"text": "Find and buy a mat", "image": False}})
    result = asyncio.run(run_turn(
        provider, tools, "Find and buy a mat", task_id="t", budget=Budget(),
        record=record, nudge_unverified=True,
    ))
    events.append({"type": "turn_complete", "payload": result.model_dump(mode="json")})
    assert (result.status, result.error) == ("partial", "unverified")
    assert len(provider.requests) == 3
    replayed = asyncio.run(replay_turn(events))
    assert (replayed.status, replayed.error) == ("partial", "unverified")


def test_aftercare_ineligible_status_is_terminal():
    from types import SimpleNamespace
    from cartremedy.worker import aftercare_ineligible_status

    call = SimpleNamespace(name="aftercare")
    assert aftercare_ineligible_status([call], [{"status": "delivery_date_unverified"}]) == "delivery_date_unverified"
    assert aftercare_ineligible_status([call], [{"status": "outside_policy"}]) == "outside_policy"
    assert aftercare_ineligible_status([call], [{"status": "waiting_approval"}]) is None
    assert aftercare_ineligible_status([SimpleNamespace(name="get_order")], [{"status": "outside_policy"}]) is None
