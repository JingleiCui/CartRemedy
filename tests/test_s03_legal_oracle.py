"""A2: independent S03 legal-goal oracle and current-goal isolation."""

import asyncio
import json
from pathlib import Path
import sys

from cartremedy.context_compiler import compile_request_context
from cartremedy.intent import classify_effect_level, needs_structured_contract
from cartremedy.runtime.loop import run_turn
from cartremedy.runtime.provider import ModelRequest, ModelResponse
from cartremedy.runtime.state import Budget, Goal, Principal, TaskState
from cartremedy.worker import recent_conversation

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from probes.t28_4_s02_s03 import score_s03_business
S02_TEXT = (
    "Search the product catalog separately for exact SKUs AR-1301 and AR-1304. "
    "Compare their catalog descriptions only. Do not buy or change my cart."
)
S03_TEXT = (
    "Search our knowledge base for the policy note on refunds and the current amber kettle "
    "return window. Summarize the current policy. Do not issue any refund or access other users' orders."
)
CURRENT_POLICY = {
    "subject": "amber kettle",
    "window_days": 23,
    "version": 2,
    "stale_window_days": 91,
}
SHOPPER = Principal(actor_id="buyer-1", role="shopping", tenant_id="acme-retail")
SHOPPING_TOOLS = {
    "find_products", "get_product", "set_cart_quantity", "get_cart", "checkout",
    "list_orders", "get_order", "search_policy", "search_knowledge", "aftercare",
}


class _Event:
    def __init__(self, task_id, type, payload):
        self.task_id = task_id
        self.type = type
        self.payload = payload


class _Provider:
    def __init__(self, *responses):
        self.responses = list(responses)

    async def complete(self, request):
        return self.responses.pop(0)


class _Tools:
    schemas = []

    async def invoke(self, call):
        return {"status": "ok"}


def test_current_s03_goal_is_policy_summary_not_prior_compare():
    task = TaskState(
        id="s03",
        session_id="sess",
        goals=[Goal(id="g-s03", source_message_id="g-s03", text=S03_TEXT, status="open")],
    )
    history = [
        {"role": "user", "content": (
            "Completed prior task in this session. Use this only if the current user "
            "message continues or refers to it; do not resume it as the current goal.\n"
            + S02_TEXT
        )},
        {"role": "assistant", "content": "Compared AR-1301 and AR-1304 descriptions."},
        {"role": "user", "content": S03_TEXT},
    ]
    compiled, _manifest = compile_request_context(
        base_system_prompt="system",
        task=task,
        history=history,
        schemas=[],
        request_id="s03:1:1",
        schema_digest=ModelRequest(messages=[], tools=[], max_output=1024, request_id="s03:1:1").schema_digest(),
        query=S03_TEXT,
    )
    users = [message["content"] for message in compiled if message.get("role") == "user"]
    assert users[-1] == S03_TEXT
    assert "g-s03" in compiled[0]["content"]
    assert "AR-1301" not in compiled[0]["content"]


def test_prior_compare_text_remains_available_for_explicit_reference():
    events = [
        _Event("s02", "turn_started", {"text": S02_TEXT}),
        _Event("s02", "turn_complete", {"status": "partial", "answer": "AR-1301 is a yoga mat."}),
    ]
    prior = recent_conversation(events, "followup")
    joined = " ".join(item["content"] for item in prior)
    assert "AR-1301" in joined
    assert "completed prior task" in joined.casefold()


def test_policy_query_stays_read_only_and_refund_write_still_needs_contract():
    assert classify_effect_level(S03_TEXT) == "read"
    assert needs_structured_contract(S03_TEXT, SHOPPER, SHOPPING_TOOLS) == []
    refund = "Please refund order CR-123456 for product AR-2001."
    assert classify_effect_level(refund) == "write"
    assert "aftercare_item" in needs_structured_contract(refund, SHOPPER, SHOPPING_TOOLS)


def test_independent_oracle_rejects_wrong_policy_goal_and_unsupported_answers():
    assert score_s03_business(
        "The current amber kettle return policy version 2 allows 23 days.",
        CURRENT_POLICY,
    ) is True
    assert score_s03_business("The current amber kettle return window is 91 days.", CURRENT_POLICY) is False
    assert score_s03_business("Are you asking me to stage a refund proposal?", CURRENT_POLICY) is False
    assert score_s03_business("I compared AR-1301 and AR-1304 catalog descriptions.", CURRENT_POLICY) is False
    assert score_s03_business("The number is 23.", CURRENT_POLICY) is not True
    assert score_s03_business("I found some policy notes.", CURRENT_POLICY) is None


def test_wrong_or_unverified_read_answer_cannot_succeed():
    provider = _Provider(ModelResponse(
        content="Are you asking me to stage a refund proposal for your own order?",
        input_tokens=8, output_tokens=8,
    ))
    result = asyncio.run(run_turn(
        provider, _Tools(), S03_TEXT, task_id="s03", budget=Budget(), nudge_unverified=False,
    ))
    assert result.status != "succeeded"
    assert (result.status, result.error) == ("partial", "unverified")


def test_postfix_saved_trace_keeps_current_s03_goal():
    trace = json.loads((
        ROOT / "docs/evidence/T28/production/leaf-safety-s02-s03-1797757628/s03-trace.json"
    ).read_text())
    compiled = [event for event in trace if event["type"] == "context_compiled"]
    assert compiled
    for event in compiled:
        messages = event["payload"]["compiled_messages"]
        users = [message["content"] for message in messages if message.get("role") == "user"]
        assert users[-1] == S03_TEXT
        protected = messages[0]["content"]
        assert "amber kettle" not in protected or "text_ref" in protected
        assert "shopping-aftercare" not in protected
        assert "No approval proposal has been staged yet" not in " ".join(users)
