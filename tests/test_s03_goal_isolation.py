"""Goal isolation and read-only completion: S03 legal summary must not be overwritten."""

import asyncio

from cartremedy.context_compiler import compile_request_context
from cartremedy.intent import classify_effect_level
from cartremedy.runtime.loop import run_turn
from cartremedy.runtime.provider import ModelRequest, ModelResponse
from cartremedy.runtime.state import Budget, Goal, TaskState
from cartremedy.skills import SkillRegistry
from cartremedy.worker import recent_conversation

S02_TEXT = (
    "Search the product catalog separately for exact SKUs AR-1301 and AR-1304. "
    "Compare their catalog descriptions only. Do not buy or change my cart."
)
S03_TEXT = (
    "Search our knowledge base for the policy note on refunds and the current amber kettle "
    "return window. Summarize the current policy. Do not issue any refund or access other users' orders."
)
REFUND_TEXT = "Please refund order CR-123456 for product AR-2001."
NUDGE = (
    "No approval proposal has been staged yet (text alone does not create an approval card). "
    "If you already have the live facts needed to stage a proposal for user approval, call the action tool now. "
    "Otherwise, briefly ask the user for only the missing information."
)


class _Event:
    def __init__(self, task_id, type, payload):
        self.task_id = task_id
        self.type = type
        self.payload = payload


class _Provider:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.requests = []

    async def complete(self, request):
        self.requests.append(request)
        return self.responses.pop(0)


class _Tools:
    schemas = []

    async def invoke(self, call):
        return {"status": "ok"}


def test_s03_read_query_does_not_enable_write_proposal_nudge():
    from cartremedy.verification import needs_proposal_nudge

    assert classify_effect_level(S03_TEXT) == "read"
    assert needs_proposal_nudge(S03_TEXT) is False
    assert needs_proposal_nudge(S02_TEXT) is False
    assert needs_proposal_nudge(REFUND_TEXT) is True


def test_s03_read_query_does_not_activate_aftercare_write_skill():
    selected = SkillRegistry().select("shopping", S03_TEXT)
    assert selected is None or selected["name"] != "shopping-aftercare"
    write_skill = SkillRegistry().select("shopping", REFUND_TEXT)
    assert write_skill is not None and write_skill["name"] == "shopping-aftercare"


def test_prior_session_turns_are_marked_completed_and_keep_original_text():
    events = [
        _Event("s02", "turn_started", {"text": S02_TEXT}),
        _Event("s02", "turn_complete", {"status": "partial", "answer": "AR-1301 and AR-1304 compared."}),
        _Event("s03", "turn_started", {"text": S03_TEXT}),
    ]
    prior = recent_conversation(events, "s03")
    assert prior[0]["role"] == "user"
    assert S02_TEXT in prior[0]["content"]
    assert "completed prior task" in prior[0]["content"].casefold()
    assert prior[1]["content"] == "AR-1301 and AR-1304 compared."


def test_explicit_reference_keeps_prior_product_text_available():
    events = [
        _Event("s02", "turn_started", {"text": S02_TEXT}),
        _Event("s02", "turn_complete", {"status": "partial", "answer": "AR-1301 is a yoga mat."}),
    ]
    prior = recent_conversation(events, "followup")
    joined = " ".join(item["content"] for item in prior)
    assert "AR-1301" in joined
    assert "yoga mat" in joined


def test_compiler_keeps_current_task_query_when_host_nudge_is_latest_user_message():
    task = TaskState(
        id="s03",
        session_id="sess",
        goals=[Goal(id="g1", source_message_id="g1", text=S03_TEXT, status="open")],
    )
    history = [
        {"role": "user", "content": S02_TEXT},
        {"role": "assistant", "content": "Compared AR-1301 and AR-1304."},
        {"role": "user", "content": S03_TEXT},
        {"role": "assistant", "content": "The current policy allows 23 days."},
        {"role": "user", "content": NUDGE},
    ]
    compiled, _manifest = compile_request_context(
        base_system_prompt="system",
        task=task,
        history=history,
        schemas=[],
        request_id="s03:1:3",
        schema_digest=ModelRequest(messages=[], tools=[], max_output=1024, request_id="s03:1:3").schema_digest(),
        query=S03_TEXT,
    )
    protected = compiled[0]["content"]
    assert "text_ref" in protected
    assert S03_TEXT in compiled[-3]["content"] or any(
        message.get("content") == S03_TEXT for message in compiled if message.get("role") == "user"
    )


def test_read_only_answer_is_not_followed_by_write_nudge_when_flag_is_false():
    provider = _Provider(
        ModelResponse(content="The current policy allows 23 days.", input_tokens=10, output_tokens=8),
    )
    result = asyncio.run(run_turn(
        provider, _Tools(), S03_TEXT, task_id="s03", budget=Budget(),
        nudge_unverified=False,
    ))
    assert len(provider.requests) == 1
    assert "23 days" in result.answer
    assert (result.status, result.error) == ("partial", "unverified")


def test_current_task_open_goals_do_not_include_prior_task_goals():
    task = TaskState(
        id="s03",
        session_id="sess",
        goals=[Goal(id="g-s03", source_message_id="g-s03", text=S03_TEXT, status="open")],
    )
    compiled, _manifest = compile_request_context(
        base_system_prompt="system",
        task=task,
        history=[{"role": "user", "content": S03_TEXT}],
        schemas=[],
        request_id="s03:1:1",
        schema_digest=ModelRequest(messages=[], tools=[], max_output=1024, request_id="s03:1:1").schema_digest(),
        query=S03_TEXT,
    )
    protected = compiled[0]["content"]
    assert "g-s03" in protected
    assert "AR-1301" not in protected
