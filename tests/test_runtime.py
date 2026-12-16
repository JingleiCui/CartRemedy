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
