"""Redacted event export and deterministic offline replay."""

from collections import deque

from .ollama import ProviderError
from .runtime.loop import run_turn
from .runtime.provider import ModelResponse
from .runtime.state import Budget


class Divergence(RuntimeError):
    pass


async def replay_turn(events):
    by_type = {}
    for event in events:
        by_type.setdefault(event["type"], []).append(event["payload"])
    if not all(by_type.get(kind) for kind in ("turn_started", "model_request", "turn_complete")):
        raise Divergence("trace_incomplete")
    start = by_type["turn_started"][0]
    if start.get("image"):
        raise Divergence("image_payload_omitted")
    first_request = by_type["model_request"][0]
    context = by_type.get("turn_context", [{}])[0]
    request_id = first_request["request_id"]
    task_id, revision, _ = request_id.rsplit(":", 2)
    expected_result = by_type["turn_complete"][-1]
    limit = Budget.model_validate(expected_result["budget"]).model_copy(
        update={"rounds": 0, "tools": 0, "input_tokens": 0, "output_tokens": 0},
    )
    requests = deque(by_type["model_request"])
    responses = {item["request_id"]: item for item in by_type.get("model_response", [])}
    failures = {item["request_id"]: item["error"] for item in by_type.get("provider_error", [])}
    calls = deque(by_type.get("tool_call", []))
    outputs = deque(by_type.get("tool_result", []))

    class RecordedModel:
        async def complete(self, request):
            if not requests:
                raise Divergence("model_round")
            previous = requests.popleft()
            if previous["request_id"] != request.request_id:
                raise Divergence("model_request")
            if previous.get("context_digest") and previous["context_digest"] != request.context_digest():
                raise Divergence("model_context")
            if previous.get("schema_digest") != request.schema_digest():
                raise Divergence("tool_schema")
            if request.request_id in failures:
                raise ProviderError(failures.pop(request.request_id))
            reply = responses.pop(request.request_id, None)
            if reply is None:
                raise Divergence("model_response")
            return ModelResponse.model_validate(
                {key: value for key, value in reply.items() if key not in {"request_id", "elapsed_ms"}}
            )

    class RecordedTools:
        @property
        def schemas(self):
            return requests[0]["schemas"] if requests else first_request["schemas"]

        async def invoke(self, call):
            if not calls or calls.popleft() != call.model_dump(mode="json"):
                raise Divergence("tool_call")
            if not outputs:
                raise Divergence("tool_result")
            output = outputs.popleft()
            if output["call_id"] != call.call_id:
                raise Divergence("tool_result")
            return {key: value for key, value in output.items() if key != "call_id"}

    async def recorded_verification(_history):
        return by_type["verification"][-1]["passed"]

    result = await run_turn(RecordedModel(), RecordedTools(), start["text"],
                            task_id=task_id, revision=int(revision), budget=limit,
                            system_prompt=context.get("system_prompt"), prior_messages=context.get("prior_messages"),
                            verify=recorded_verification if by_type.get("verification") else None,
                            nudge_unverified=context.get("nudge_unverified", False))
    if requests or responses or failures or calls or outputs or (
        result.answer, result.status, result.error, result.proposal_id
    ) != (expected_result["answer"], expected_result["status"], expected_result["error"],
          expected_result.get("proposal_id")):
        raise Divergence("terminal_state")
    return result
