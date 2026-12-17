"""Per-request Context Compiler with segmented budgets, conservative token estimation, C1-C3 compaction, and ContextManifest."""

import json
import math

from .runtime.provider import ModelRequest
from .runtime.state import ContextManifest, TaskState


def estimate_tokens(value) -> int:
    """Conservative UTF-8/CJK-safe token estimator (never claims UTF-8 bytes == exact tokens)."""
    raw = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    utf8_len = len(raw.encode("utf-8"))
    return max(1, math.ceil(utf8_len / 3.0))


class ContextBudgetExceeded(ValueError):
    pass


def _build_protected_state_block(task: TaskState) -> str:
    hard = [{"id": c.id, "text": c.text, "value": c.predicate, "source": c.source_message_id,
             "target": c.target_ref} for c in {c.id: c for c in task.constraints if c.explicit and c.active}.values()]
    prefs = [c.text for c in task.constraints if not c.explicit and c.active]
    open_goals = [
        {"id": g.id, "target": g.target_ref, "text": g.text, "predicate": g.predicate, "status": g.status}
        for g in task.goals if g.status == "open"
    ]
    ready_steps = [
        {"id": s.id, "action": s.action_type, "target": s.target_ref or s.condition.get("target")}
        for s in task.plan if s.id in task.progress.ready_step_ids
    ]
    completed_steps = [
        {"id": s.id, "action": s.action_type, "target": s.target_ref or s.condition.get("target"), "receipt_id": s.receipt_id}
        for s in task.plan if s.status == "completed" and s.receipt_id
    ]
    payload = {
        "task_revision": task.revision,
        "intent_revision": task.intent_revision,
        "open_goals": open_goals,
        "hard_constraints": hard,
        "preferences": prefs,
        "ready_steps": ready_steps,
        "blocked_steps": task.progress.blocked_step_ids,
        "completed_steps": completed_steps,
        "pending_approval": task.pending_approval,
        "open_questions": [q.prompt for q in task.pending_questions if q.status == "open"],
    }
    return "Authoritative task state (do not override hard constraints or permissions): " + json.dumps(payload, ensure_ascii=False)


def _strip_images(messages: list[dict]) -> list[dict]:
    return [{k: v for k, v in m.items() if k != "images"} for m in messages]


def compile_request_context(
    *,
    base_system_prompt: str,
    task: TaskState,
    history: list[dict],
    schemas: list[dict],
    request_id: str,
    schema_digest: str,
    context_window: int = 16384,
    max_output: int = 1024,
    has_image: bool = False,
    soft_ratio: float = 0.75,
    capabilities: str = "",
    evidence_scope: str | None = None,
) -> tuple[list[dict], ContextManifest]:
    """Rebuild model request view from authoritative TaskState and apply C1-C3 progressive compaction if needed."""
    protected_block = _build_protected_state_block(task)
    system_content = "\n".join(part for part in (base_system_prompt, protected_block, capabilities) if part)
    system_msg = {"role": "system", "content": system_content}

    # Drop any old system message from history and prepend freshly compiled authoritative system view
    body = [dict(m) for m in history if m.get("role") != "system"]
    compiled = [system_msg, *body]

    schema_tokens = estimate_tokens(schemas)
    reserve_tokens = max_output + 256 + (1024 if has_image else 0)
    hard_limit = context_window - reserve_tokens - math.ceil(schema_tokens * 1.2)
    if hard_limit <= 0:
        raise ContextBudgetExceeded("protected_context_budget")
    soft_limit = int(hard_limit * soft_ratio)
    def estimate(messages):
        return math.ceil(estimate_tokens(_strip_images(messages)) * 1.2)

    est = estimate(compiled)
    stage = "C0"
    archived_count = 0
    call_refs = []

    # C1: Deduplicate identical repeated older tool outputs
    if est > soft_limit:
        seen_digests: set[str] = set()
        protected_tail = max(2, len(compiled) - 4)
        changed = False
        for idx in range(1, protected_tail):
            msg = compiled[idx]
            if msg.get("role") == "tool" and isinstance(msg.get("content"), str):
                key = f"{msg.get('tool_name')}:{msg['content']}"
                ref = msg.get("_trace_call_id")
                if key in seen_digests and ref and len(msg["content"]) > 200:
                    compiled[idx] = {
                        **msg,
                        "content": json.dumps({"status": "deduplicated", "tool_name": msg.get("tool_name"),
                                               "ref": ref, "source": {"task_id": evidence_scope}, "next_offset": 0}, ensure_ascii=False),
                    }
                    archived_count += 1
                    call_refs.append(ref)
                    changed = True
                else:
                    seen_digests.add(key)
        if changed:
            stage = "C1"
            est = estimate(compiled)

    # C2: Archive oversized older tool outputs while strictly preserving assistant<->tool pairing
    if est > soft_limit:
        protected_tail = len(compiled) if est > hard_limit else max(2, len(compiled) - 4)
        changed = False
        for idx in range(1, protected_tail):
            msg = compiled[idx]
            ref = msg.get("_trace_call_id")
            if ref and msg.get("role") == "tool" and isinstance(msg.get("content"), str) and len(msg["content"]) > 280:
                stub = {
                    "status": "archived",
                    "tool_name": msg.get("tool_name"),
                    "preview": msg["content"][:180],
                    "ref": ref, "source": {"task_id": evidence_scope}, "next_offset": 0,
                    "note": "Use read_tool_page with the complete ref (including colons) and query='<product name or SKU>' to look up matching catalog entries in one call, or pass next_offset for raw paging. The source task ID is not the ref.",
                }
                compiled[idx] = {**msg, "content": json.dumps(stub, ensure_ascii=False)}
                archived_count += 1
                call_refs.append(ref)
                changed = True
                est = estimate(compiled)
                if est <= soft_limit:
                    break
        if changed:
            stage = "C2"

    # C3: Drop oldest closed prior turns (never system[0], never latest user turn or unclosed tool group)
    if est > hard_limit:
        # Group body into complete user turns so we never split an assistant+tool group
        turns: list[list[dict]] = []
        for msg in compiled[1:]:
            if msg.get("role") == "user" or not turns:
                turns.append([])
            turns[-1].append(msg)
        while len(turns) > 1 and estimate([compiled[0], *[m for t in turns for m in t]]) > hard_limit:
            turns.pop(0)
            stage = "C3"
        compiled = [compiled[0], *[m for t in turns for m in t]]
        est = estimate(compiled)

    if est > hard_limit:
        raise ContextBudgetExceeded("protected_context_budget")

    compiled = [{key: value for key, value in message.items() if not key.startswith("_")} for message in compiled]
    expected_calls = []
    for message in compiled:
        role = message.get("role")
        if role == "tool":
            if not expected_calls:
                raise ValueError("context_integrity:orphan_tool_result")
            index = next((i for i, call in enumerate(expected_calls)
                          if (call.get("id") == message.get("tool_call_id") if call.get("id") else
                              call["function"]["name"] == message.get("tool_name"))), None)
            if index is None:
                raise ValueError("context_integrity:tool_pair_mismatch")
            expected_calls.pop(index)
        else:
            if expected_calls:
                raise ValueError("context_integrity:missing_tool_result")
            expected_calls = list(message.get("tool_calls", []))
    if expected_calls or not any(message.get("role") == "user" for message in compiled):
        raise ValueError("context_integrity:incomplete_turn")
    snapshot = ModelRequest(messages=compiled, tools=schemas, max_output=max_output, request_id=request_id)
    if snapshot.schema_digest() != schema_digest:
        raise ValueError("context_integrity:schema_digest")
    segments = {
        "stable_instructions_tokens": estimate_tokens(base_system_prompt),
        "protected_state_tokens": estimate_tokens(protected_block),
        "history_tokens": estimate_tokens(_strip_images(compiled[1:])),
        "schema_tokens": schema_tokens,
        "capabilities_tokens": estimate_tokens(capabilities) if capabilities else 0,
    }
    manifest = ContextManifest(
        request_id=request_id,
        task_revision=task.revision,
        intent_revision=task.intent_revision,
        strategy_version=task.strategy_mode,
        context_window=context_window,
        estimated_input_tokens=est + math.ceil(schema_tokens * 1.2),
        plan_revision=task.plan_revision, context_digest=snapshot.context_digest(),
        archived_call_refs=call_refs, output_reserve=max_output,
        protocol_reserve=256, visual_reserve=1024 if has_image else 0,
        protected_constraint_ids=list(dict.fromkeys(c.id for c in task.constraints if c.explicit and c.active)),
        active_tools=[s["function"]["name"] for s in schemas],
        soft_limit_tokens=soft_limit,
        hard_limit_tokens=hard_limit,
        compaction_stage=stage,
        schema_digest=schema_digest,
        preserved_constraints=sum(1 for c in task.constraints if c.explicit and c.active),
        archived_tool_messages=archived_count,
        segments=segments,
    )
    return compiled, manifest
