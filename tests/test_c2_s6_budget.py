"""C2: offline S6 context-budget diagnosis from the saved legal-exchange trace."""

import json
from pathlib import Path

from cartremedy.adapters.commerce import Retail
from cartremedy.context_compiler import ContextBudgetExceeded, compile_request_context
from cartremedy.governance import Controller
from cartremedy.runtime.provider import ModelRequest
from cartremedy.runtime.state import Principal
from cartremedy.runtime.tokenizer import count_chat_tokens, count_text_tokens
from cartremedy.storage import Storage
from cartremedy.tool_projection import select_domain_tools

TRACE = Path(".cache/cartremedy/evidence/T28/nl-affected-20261220/s6-continue/s6-exchange-trace.json")
QUERY = (
    "On delivered order CR-19C2D7E7BB2E, exchange the twin mattress AR-1902-TWIN for the queen size "
    "AR-1902-QUEEN. The item is unused and in original condition. Stage the exchange for my approval. Do not refund."
)
ROOT = Path(".cache/upstream/commerce")


def _compiled_events():
    events = json.loads(TRACE.read_text(encoding="utf-8"))
    compiled = [event for event in events if event["type"] == "context_compiled"]
    rejected = [event for event in events if event["type"] == "context_rejected"]
    return events, compiled, rejected


def test_saved_s6_trace_shows_full_schema_and_near_hard_limit():
    _events, compiled, rejected = _compiled_events()
    assert rejected and rejected[-1]["payload"]["code"] == "context_budget"
    last = compiled[-1]["payload"]
    assert last["hard_limit_tokens"] == 5888
    assert last["estimated_input_tokens"] == 5877
    assert last["segments"]["schema_tokens"] == 1956
    assert "checkout" in last["active_tools"]
    assert "set_cart_quantity" in last["active_tools"]
    assert last["segments"]["history_tokens"] > last["segments"]["schema_tokens"]


def test_worker_keeps_domain_projection_for_structured_aftercare():
    source = Path("src/cartremedy/worker.py").read_text(encoding="utf-8")
    assert 'query=text if session.profile == "full" else None' in source
    assert "not structured_contract" not in source.split("controller = Controller(", 1)[1][:240]


def test_structured_aftercare_controller_projects_aftercare_tools(tmp_path):
    retail = Retail(ROOT)
    storage = Storage(tmp_path / "s6-tools.db")
    principal = Principal(actor_id="demo-user", role="shopping", tenant_id="acme-retail")
    session = storage.create_session(principal)
    task = storage.create_task(session.id, principal)
    registry = retail.registry(storage)
    control = Controller(storage, registry, principal, task.id, query=QUERY)
    names = {schema["function"]["name"] for schema in control.schemas}
    assert "aftercare" in names
    assert "get_order" in names
    assert "search_policy" in names
    assert "checkout" not in names
    assert "set_cart_quantity" not in names
    permitted = [tool.name for tool in registry.permitted("shopping")]
    selected = select_domain_tools("shopping", QUERY, permitted, "shopping-aftercare")
    assert "checkout" not in selected


def test_aftercare_schema_projection_reduces_saved_s6_schema_tokens():
    events, compiled, rejected = _compiled_events()
    last = compiled[-1]["payload"]
    request = next(
        event["payload"] for event in events
        if event["type"] == "model_request" and event["payload"]["request_id"] == last["request_id"]
    )
    response = next(
        event["payload"] for event in events
        if event["type"] == "model_response" and event["payload"]["request_id"] == last["request_id"]
    )
    tool_result = next(
        event["payload"] for event in events
        if event["type"] == "tool_result" and event["payload"]["call_id"].startswith(last["request_id"])
    )
    history = list(last["compiled_messages"])
    history.append({
        "role": "assistant",
        "content": response.get("content") or "",
        "tool_calls": [{
            "id": call.get("provider_id") or f"call_{index}",
            "type": "function",
            "function": {"name": call["name"], "arguments": call.get("arguments") or {}},
        } for index, call in enumerate(response.get("calls") or [])],
    })
    history.append({
        "role": "tool",
        "tool_name": "search_policy",
        "tool_call_id": (response.get("calls") or [{}])[0].get("provider_id") or "call_0",
        "content": json.dumps({"status": tool_result.get("status"), "data": tool_result.get("data")}, ensure_ascii=False),
    })
    full_schemas = request["schemas"]
    selected = select_domain_tools(
        "shopping", QUERY, [schema["function"]["name"] for schema in full_schemas], "shopping-aftercare",
    )
    narrowed = [schema for schema in full_schemas if schema["function"]["name"] in selected]
    full_est = count_chat_tokens(history, full_schemas)
    narrow_est = count_chat_tokens(history, narrowed)
    assert rejected[-1]["payload"]["detail"] == "protected_context_budget"
    assert full_est > last["hard_limit_tokens"]
    assert count_text_tokens(narrowed) < count_text_tokens(full_schemas)
    assert narrow_est <= last["hard_limit_tokens"]


def test_narrowed_aftercare_schema_compiles_saved_s6_round_within_8k(tmp_path):
    events, compiled, _rejected = _compiled_events()
    last = compiled[-1]["payload"]
    request = next(
        event["payload"] for event in events
        if event["type"] == "model_request" and event["payload"]["request_id"] == last["request_id"]
    )
    response = next(
        event["payload"] for event in events
        if event["type"] == "model_response" and event["payload"]["request_id"] == last["request_id"]
    )
    tool_result = next(
        event["payload"] for event in events
        if event["type"] == "tool_result" and event["payload"]["call_id"].startswith(last["request_id"])
    )
    history = list(last["compiled_messages"])
    history.append({
        "role": "assistant",
        "content": response.get("content") or "",
        "tool_calls": [{
            "id": call.get("provider_id") or f"call_{index}",
            "type": "function",
            "function": {"name": call["name"], "arguments": call.get("arguments") or {}},
        } for index, call in enumerate(response.get("calls") or [])],
    })
    history.append({
        "role": "tool",
        "tool_name": "search_policy",
        "tool_call_id": (response.get("calls") or [{}])[0].get("provider_id") or "call_0",
        "content": json.dumps({"status": tool_result.get("status"), "data": tool_result.get("data")}, ensure_ascii=False),
    })
    retail = Retail(ROOT)
    storage = Storage(tmp_path / "s6-compile.db")
    principal = Principal(actor_id="demo-user", role="shopping", tenant_id="acme-retail")
    session = storage.create_session(principal)
    task = storage.create_task(session.id, principal)
    control = Controller(storage, retail.registry(storage), principal, task.id, query=QUERY)
    narrowed = control.schemas
    full_request = ModelRequest(messages=history, tools=request["schemas"], max_output=2048, request_id="replay-full")
    narrow_request = ModelRequest(messages=history, tools=narrowed, max_output=2048, request_id="replay-narrow")
    try:
        compile_request_context(
            base_system_prompt=history[0]["content"],
            task=task, history=history, schemas=request["schemas"], request_id="replay-full",
            schema_digest=full_request.schema_digest(), context_window=8192, max_output=2048, query=QUERY,
        )
        raise AssertionError("full shopping schema must still exceed the original 8K hard limit")
    except ContextBudgetExceeded as exc:
        assert "protected_context_budget" in str(exc)
    _messages, manifest = compile_request_context(
        base_system_prompt=history[0]["content"],
        task=task, history=history, schemas=narrowed, request_id="replay-narrow",
        schema_digest=narrow_request.schema_digest(), context_window=8192, max_output=2048, query=QUERY,
    )
    assert manifest.hard_limit_tokens == 5888
    assert manifest.estimated_input_tokens <= manifest.hard_limit_tokens
    assert "checkout" not in manifest.active_tools
    assert "aftercare" in manifest.active_tools
    assert "search_policy" in manifest.active_tools
