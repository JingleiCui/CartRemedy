import asyncio

import pytest

from cartremedy.lab import Divergence, replay_turn
from cartremedy.privacy import redact
from cartremedy.runtime.loop import run_turn
from cartremedy.runtime.provider import ModelResponse, ProposedCall
from cartremedy.runtime.state import Budget


def capture():
    class Provider:
        responses = iter([
            ModelResponse(calls=[ProposedCall(name="lookup", arguments={"item": "mug"})]),
            ModelResponse(content="Out of stock."),
        ])

        async def complete(self, request):
            return next(self.responses)

    class Tool:
        schemas = [{"type": "function", "function": {"name": "lookup"}}]

        async def invoke(self, call):
            return {"status": "ok", "data": {"count": 0}}

    events = [{"type": "turn_started", "payload": {"text": "Find a mug"}}]
    result = asyncio.run(run_turn(Provider(), Tool(), "Find a mug", task_id="replay", budget=Budget(),
                                  record=lambda kind, payload: events.append({"type": kind, "payload": payload})))
    events.append({"type": "turn_complete", "payload": result.model_dump(mode="json")})
    return events


def test_recorded_turn_replays_and_changed_tool_args_diverge():
    events = capture()
    assert asyncio.run(replay_turn(events)).answer == "Out of stock."
    next(event for event in events if event["type"] == "tool_call")["payload"]["arguments"]["item"] = "shoe"
    with pytest.raises(Divergence, match="tool_call"):
        asyncio.run(replay_turn(events))


def test_redaction_keeps_public_structure_but_drops_hidden_values():
    assert redact({"content": "Bearer private-key", "thinking": "hidden", "sku": "AR-1301"}) == {
        "content": "Bearer [redacted]", "sku": "AR-1301",
    }


def test_replay_can_reproduce_a_recorded_provider_timeout():
    from cartremedy.ollama import ProviderError

    class Interrupted:
        async def complete(self, request):
            raise ProviderError("timeout")

    class NoTool:
        schemas = []

        async def invoke(self, call):
            raise AssertionError("Tool must not be invoked")

    events = [{"type": "turn_started", "payload": {"text": "Find a mug"}}]
    result = asyncio.run(run_turn(Interrupted(), NoTool(), "Find a mug", task_id="failed", budget=Budget(),
                                  record=lambda kind, payload: events.append({"type": kind, "payload": payload})))
    events.append({"type": "turn_complete", "payload": result.model_dump(mode="json")})
    assert result.error == "timeout"
    assert asyncio.run(replay_turn(events)) == result
