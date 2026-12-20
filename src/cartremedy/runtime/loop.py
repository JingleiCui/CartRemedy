"""Bounded, provider-independent ReAct loop."""

import asyncio
import json
import time
from typing import Awaitable, Callable, Protocol

from pydantic import JsonValue

from cartremedy.ollama import ProviderError
from .provider import ModelRequest, ModelResponse, Provider
from .state import Budget, Record, Status


class ToolCall(Record):
    call_id: str
    name: str
    arguments: dict[str, JsonValue]
    task_id: str
    revision: int


class Tools(Protocol):
    schemas: list[dict[str, JsonValue]]

    async def invoke(self, call: ToolCall) -> dict[str, JsonValue]: ...


class TurnResult(Record):
    status: Status
    error: str | None
    answer: str
    budget: Budget
    proposal_id: str | None = None


def _assistant_message(response: ModelResponse) -> dict:
    message = {"role": "assistant", "content": response.content}
    if response.calls:
        message["tool_calls"] = [
            {"type": "function", "function": {"name": call.name, "arguments": call.arguments},
             **({"id": call.provider_id} if call.provider_id is not None else {})}
            for call in response.calls
        ]
    return message


async def run_turn(
    provider: Provider, tools: Tools, user_text: str, *, task_id: str, budget: Budget,
    verify: Callable[[list[dict]], Awaitable[bool]] | None = None,
    record: Callable[[str, dict], None] | None = None,
    system_prompt: str | None = None,
    revision: int = 0,
    image: str | None = None,
    prior_messages: list[dict] | None = None,
    context_window: int | None = None,
    max_parse_retries: int = 2,
    nudge_unverified: bool = False,
    after_results: Callable | None = None,
    compile_context: Callable[[list[dict], str, list[dict], int], tuple[list[dict], dict]] | None = None,
    request_max_output: int = 1024,
) -> TurnResult:
    history = [*(prior_messages or []), {"role": "user", "content": user_text}]
    if image:
        history[-1]["images"] = [image]
    if system_prompt:
        history.insert(0, {"role": "system", "content": system_prompt})
    response_text = ""
    last_batch = None
    parse_retries = 0
    nudged = False

    def finish(status, error=None):
        return TurnResult(status=status, error=error, answer=response_text, budget=budget)

    def emit(kind, payload):
        if record is not None:
            record(kind, payload)

    emit("turn_context", {"system_prompt": system_prompt, "prior_messages": prior_messages or [],
                          "nudge_unverified": nudge_unverified})
    request_id = None
    try:
        async with asyncio.timeout(budget.max_seconds):
            while budget.rounds < budget.max_rounds:
                remaining_tokens = budget.max_output_tokens - budget.output_tokens
                if remaining_tokens <= 0:
                    return finish("budget_exhausted", "output_token_limit")
                request_id = f"{task_id}:{revision}:{budget.rounds + 1}"
                retry_cap = max(request_max_output, 1536) if parse_retries else request_max_output
                max_out = min(retry_cap, remaining_tokens)
                schemas = tools.schemas
                request_messages = history
                manifest_payload = None
                if compile_context is not None:
                    try:
                        request_messages, manifest_payload = compile_context(history, request_id, schemas, max_out)
                    except ValueError as exc:
                        code = "context_integrity" if str(exc).startswith("context_integrity") else "context_budget"
                        emit("context_rejected", {"request_id": request_id, "code": code, "detail": str(exc)})
                        return finish("failed" if code == "context_integrity" else "budget_exhausted", code)
                    manifest_event = dict(manifest_payload)
                    manifest_event["compiled_messages"] = request_messages
                    emit("context_compiled", manifest_event)
                    if manifest_payload.get("compaction_stage", "C0") != "C0":
                        emit("context_compacted", {
                            "request_id": request_id,
                            "stage": manifest_payload["compaction_stage"],
                            "archived_tool_messages": manifest_payload.get("archived_tool_messages", 0),
                            "estimated_input_tokens": manifest_payload.get("estimated_input_tokens", 0),
                        })
                else:
                    # Legacy byte-budget path (preserved for basic and legacy_full comparison)
                    budget_limit = 21000 if image else 26000
                    textual = [{key: value for key, value in message.items() if key != "images"} for message in history]
                    size = len(json.dumps([textual, tools.schemas], ensure_ascii=False).encode())
                    if size > budget_limit:
                        history = _compact_history(history, budget_limit, tools.schemas)
                        textual = [{key: value for key, value in message.items() if key != "images"} for message in history]
                        size = len(json.dumps([textual, tools.schemas], ensure_ascii=False).encode())
                        if size > budget_limit:
                            return finish("budget_exhausted", "context_budget")
                request = ModelRequest(
                    messages=request_messages if compile_context else history, tools=schemas, request_id=request_id,
                    max_output=max_out,
                    retry_attempt=parse_retries, context_window=context_window,
                )
                budget = budget.model_copy(update={"rounds": budget.rounds + 1})
                emit("model_request", {"request_id": request_id, "schemas": schemas,
                                       "schema_digest": request.schema_digest(), "context_digest": request.context_digest(),
                                       "max_output": request.max_output})
                started = time.monotonic()
                try:
                    response = await provider.complete(request)
                except ProviderError as exc:
                    if (exc.code == "tool_call_parse_error" and parse_retries < max_parse_retries
                            and budget.rounds < budget.max_rounds):
                        emit("provider_error", {"request_id": request_id, "error": exc.code})
                        parse_retries += 1
                        continue
                    raise
                parse_retries = 0
                if not (response.content or response.calls):
                    return finish("failed", "provider_empty")
                response_text = response.content
                budget = budget.model_copy(update={
                    "input_tokens": budget.input_tokens + (response.input_tokens or 0),
                    "output_tokens": budget.output_tokens + (response.output_tokens or 0),
                })
                emit("model_response", {"request_id": request_id, "elapsed_ms": round((time.monotonic() - started) * 1000),
                                        **response.model_dump(mode="json")})
                if manifest_payload is not None:
                    emit("context_usage", {
                        "request_id": request_id,
                        "estimated_input_tokens": manifest_payload.get("estimated_input_tokens"),
                        "actual_input_tokens": response.input_tokens,
                        "actual_output_tokens": response.output_tokens,
                        "compaction_stage": manifest_payload.get("compaction_stage", "C0"),
                    })
                history.append(_assistant_message(response))
                if not response.calls:
                    if response.stop_reason == "length":
                        return finish("budget_exhausted", "output_token_limit")
                    if (verify is None and nudge_unverified and not nudged
                            and budget.tools > 0 and budget.rounds < budget.max_rounds):
                        nudged = True
                        history.append({
                            "role": "user",
                            "content": (
                                "No approval proposal has been staged yet (text alone does not create an approval card). "
                                "If you already have the live facts needed to stage a proposal for user approval, call the action tool now. "
                                "Otherwise, briefly ask the user for only the missing information."
                            ),
                        })
                        continue
                    completed = verify is not None and await verify(history)
                    return finish("succeeded" if completed else "partial", None if completed else "unverified")
                if budget.rounds == budget.max_rounds:
                    return finish("budget_exhausted", "round_limit")
                if len(response.calls) > budget.max_tools - budget.tools:
                    return finish("budget_exhausted", "tool_limit")
                if budget.output_tokens >= budget.max_output_tokens:
                    return finish("budget_exhausted", "output_token_limit")

                fingerprint = json.dumps([call.model_dump(exclude={"provider_id"}) for call in response.calls],
                                         sort_keys=True, ensure_ascii=False)
                if fingerprint == last_batch and after_results is None:
                    return finish("partial", "stagnation")
                last_batch = fingerprint
                invocations = [
                    ToolCall(call_id=f"{request_id}:{index}", name=call.name, arguments=call.arguments,
                             task_id=task_id, revision=revision)
                    for index, call in enumerate(response.calls)
                ]
                batch = getattr(tools, "invoke_read_batch", None)
                parallel_results = await batch(invocations) if batch is not None else None
                batch_results = []
                for index, (call, invocation) in enumerate(zip(response.calls, invocations)):
                    budget = budget.model_copy(update={"tools": budget.tools + 1})
                    emit("tool_call", invocation.model_dump(mode="json"))
                    result = parallel_results[index] if parallel_results is not None else await tools.invoke(invocation)
                    emit("tool_result", {"call_id": invocation.call_id, **result})
                    batch_results.append(result)
                    if result.get("status") == "unknown_tool" and hasattr(tools, "expand") and tools.expand():
                        emit("tool_candidates_expanded", {"reason": "unknown_tool"})
                    if result.get("status") == "waiting_approval":
                        return finish("waiting_approval").model_copy(update={"proposal_id": result.get("proposal_id")})
                    content = json.dumps(result, ensure_ascii=False, allow_nan=False)
                    if compile_context is None and len(content.encode()) > 6500:
                        content = json.dumps({"status": result.get("status"), "ref": invocation.call_id,
                                              "message": "Result archived in trace. Call read_tool_page(ref=..., query='<product name or SKU>') to look up items across the full catalog in one call, or pass offset.",
                                              "preview": content[:1200]}, ensure_ascii=False)
                    message = {"role": "tool", "tool_name": call.name, "content": content}
                    if call.provider_id is not None:
                        message["tool_call_id"] = call.provider_id
                    if compile_context is not None:
                        message["_trace_call_id"] = invocation.call_id
                    history.append(message)
                if after_results is not None:
                    budget, revision, guidance, stop = await after_results(invocations, batch_results, budget, revision)
                    if stop:
                        return finish("partial", stop)
                    if guidance:
                        history.append({"role": "system", "content": guidance})
            return finish("budget_exhausted", "round_limit")
    except ProviderError as exc:
        emit("provider_error", {"request_id": request_id, "error": exc.code})
        return finish("failed", exc.code)
    except TimeoutError:
        return finish("budget_exhausted", "deadline")


def _compact_history(history: list[dict], limit_bytes: int, schemas: list[dict]) -> list[dict]:
    """Deterministically archive older tool outputs while preserving system prompt, user request, and assistant/tool pairing."""
    compacted = [dict(msg) for msg in history]
    # Keep system (0), initial user (1), and the last 4 messages intact; shrink older tool results first.
    protected_tail = max(2, len(compacted) - 4)
    for idx in range(2, protected_tail):
        msg = compacted[idx]
        if msg.get("role") == "tool" and isinstance(msg.get("content"), str) and len(msg["content"]) > 300:
            stub = {
                "status": "archived",
                "tool_name": msg.get("tool_name"),
                "preview": msg["content"][:200],
            }
            compacted[idx] = {**msg, "content": json.dumps(stub, ensure_ascii=False)}
            textual = [{k: v for k, v in m.items() if k != "images"} for m in compacted]
            if len(json.dumps([textual, schemas], ensure_ascii=False).encode()) <= limit_bytes:
                return compacted
    return compacted
