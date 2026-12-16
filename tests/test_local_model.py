"""Opt-in smoke for the production loop and Ollama transport."""

import asyncio

import pytest

from cartremedy.doctor import LOOKUP, STOCK
from cartremedy.ollama import Ollama
from cartremedy.runtime.loop import run_turn
from cartremedy.runtime.provider import OllamaProvider
from cartremedy.runtime.state import Budget


@pytest.mark.local_model
def test_local_model_uses_sequential_native_tools():
    class Inventory:
        schemas = [LOOKUP, STOCK]

        def __init__(self):
            self.observed = []

        async def invoke(self, call):
            self.observed.append((call.name, call.arguments))
            if call.name == "lookup_sku" and call.arguments == {"name": "mug"}:
                return {"status": "ok", "sku": "MUG-ZQ-71"}
            if call.name == "stock_count" and call.arguments == {"sku": "MUG-ZQ-71"}:
                return {"status": "ok", "quantity": 37}
            return {"status": "invalid_schema"}

    async def verify(history):
        return inventory.observed == [
            ("lookup_sku", {"name": "mug"}), ("stock_count", {"sku": "MUG-ZQ-71"}),
        ] and "37" in history[-1]["content"]

    print(Ollama().metadata()["digest"])
    inventory = Inventory()
    result = asyncio.run(run_turn(
        OllamaProvider(), inventory,
        "How many mugs are in stock? First call lookup_sku for mug. Then pass its sku to stock_count. "
        "Report the quantity from the tool.",
        task_id="smoke", budget=Budget(), verify=verify,
    ))
    print(result.model_dump_json())
    assert result.status == "succeeded"
    assert result.budget.output_tokens > 0
