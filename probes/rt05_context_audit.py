"""RT-05: tokenizer-accurate context composition for historical 27B traces.

Edit CONFIG below, then run this file. Optional argv[1] overrides OUT.
"""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]

# --- user-editable config ---
SNAPSHOT = Path(
    "/Users/cuijinglei/.cache/huggingface/hub/models--mlx-community--Qwen3.8-27B-4bit/"
    "snapshots/b935172e4bb5dcd0543774a34748fb92422e3027"
)
MLX_PYTHON = Path("/Users/cuijinglei/.local/share/uv/tools/mlx-lm/bin/python")
EVIDENCE_DIR = ROOT / "docs/evidence/T29/production/t05-3-mlx-pinned-16k"
SHORT_JOURNEY = EVIDENCE_DIR / "short-journey.jsonl"
LONG_JOURNEY = EVIDENCE_DIR / "long-journey.jsonl"
HISTORICAL_LONG_PROMPT_TOKENS = 11400
HISTORICAL_SHORT_FIRST_TOKENS = 2070
HISTORICAL_SHORT_SECOND_TOKENS = 2394
RUN_ID = str(int(time.time()))
OUT = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / ".cache/cartremedy/evidence/T05" / f"rt05-context-audit-{RUN_ID}"
# --- end config ---

PADDING_MARK = "The following synthetic reference block carries no additional requests or facts. Ignore it."
PROTECTED_MARK = "Authoritative task state (do not override hard constraints or permissions): "
SKILL_MARK = "Active trusted domain skill ("

TOKENIZE_SCRIPT = r"""
import json, sys
from pathlib import Path
from mlx_lm.utils import load_tokenizer

snapshot = Path(sys.argv[1])
payload = json.loads(sys.stdin.read())
tok = load_tokenizer(snapshot, tokenizer_config_extra={"trust_remote_code": False})

def encode_len(text):
    if not text:
        return 0
    return len(tok.encode(text, add_special_tokens=False))

def chat_count(messages, tools=None, add_generation_prompt=True):
    prompt = tok.apply_chat_template(
        messages, tools=tools or None, tokenize=True,
        add_generation_prompt=add_generation_prompt,
    )
    return len(prompt)

def render(messages, tools=None, add_generation_prompt=True):
    return tok.apply_chat_template(
        messages, tools=tools or None, tokenize=False,
        add_generation_prompt=add_generation_prompt,
    )

out = {}
for name, item in payload.items():
    kind = item.get("kind", "chat")
    if kind == "encode":
        text = item.get("text") or ""
        out[name] = {"tokens": encode_len(text), "chars": len(text)}
    elif kind == "render":
        rendered = render(item["messages"], item.get("tools"), item.get("add_generation_prompt", True))
        out[name] = {
            "tokens": chat_count(item["messages"], item.get("tools"), item.get("add_generation_prompt", True)),
            "chars": len(rendered),
            "rendered": rendered,
        }
    else:
        out[name] = {
            "tokens": chat_count(
                item["messages"],
                item.get("tools"),
                item.get("add_generation_prompt", True),
            ),
            "chars": sum(len(m.get("content") or "") if isinstance(m.get("content"), str) else 0 for m in item["messages"]),
        }
print(json.dumps(out))
"""


def tokenize(payload: dict) -> dict:
    raw = subprocess.check_output(
        [str(MLX_PYTHON), "-c", TOKENIZE_SCRIPT, str(SNAPSHOT)],
        input=json.dumps(payload),
        text=True,
        timeout=180,
    )
    return json.loads(raw.strip().splitlines()[-1])


def load_trace_requests(path: Path) -> list[dict]:
    trace = None
    for line in path.read_text().splitlines():
        row = json.loads(line)
        if row.get("stage") == "trace":
            trace = row["data"]
    if not trace:
        raise RuntimeError(f"no trace in {path}")
    compiled = {}
    schemas = {}
    actual = {}
    for event in trace:
        payload = event.get("payload") or {}
        request_id = payload.get("request_id")
        if event.get("type") == "context_compiled":
            compiled[request_id] = payload
        elif event.get("type") == "model_request":
            schemas[request_id] = payload.get("schemas") or []
        elif event.get("type") == "model_response":
            actual[request_id] = payload.get("input_tokens")
        elif event.get("type") == "provider_error":
            actual.setdefault(request_id, None)
            actual[request_id + ":error"] = payload.get("error")
    requests = []
    for request_id, manifest in compiled.items():
        requests.append({
            "request_id": request_id,
            "messages": manifest["compiled_messages"],
            "schemas": schemas.get(request_id) or [],
            "manifest": {k: v for k, v in manifest.items() if k != "compiled_messages"},
            "actual_input_tokens": actual.get(request_id),
            "provider_error": actual.get(request_id + ":error"),
        })
    return requests


def split_system(content: str) -> dict[str, str]:
    parts = {"stable_instructions": content, "protected_state": "", "domain_skill": ""}
    if PROTECTED_MARK in content:
        before, rest = content.split(PROTECTED_MARK, 1)
        parts["stable_instructions"] = before.rstrip("\n")
        if SKILL_MARK in rest:
            protected, skill = rest.split("\n" + SKILL_MARK, 1)
            parts["protected_state"] = PROTECTED_MARK + protected
            parts["domain_skill"] = SKILL_MARK + skill
        else:
            parts["protected_state"] = PROTECTED_MARK + rest
    return parts


def split_user(content: str) -> dict[str, str]:
    if PADDING_MARK in content:
        goal, padding = content.split(PADDING_MARK, 1)
        return {
            "user_goal": goal.rstrip("\n"),
            "synthetic_padding": PADDING_MARK + padding,
        }
    return {"user_goal": content, "synthetic_padding": ""}


def audit_request(req: dict) -> dict:
    messages = req["messages"]
    tools = req["schemas"]
    system = next(m["content"] for m in messages if m.get("role") == "system")
    user = next(m["content"] for m in messages if m.get("role") == "user")
    sys_parts = split_system(system)
    user_parts = split_user(user)
    history = [m for m in messages if m.get("role") not in ("system", "user")]
    tool_results = [m for m in history if m.get("role") == "tool"]
    assistant_msgs = [m for m in history if m.get("role") == "assistant"]

    history_text = json.dumps(history, ensure_ascii=False) if history else ""
    payload = {
        "full_with_tools": {"kind": "render", "messages": messages, "tools": tools},
        "full_no_tools": {"kind": "chat", "messages": messages},
        "stable_instructions": {"kind": "encode", "text": sys_parts["stable_instructions"]},
        "protected_state": {"kind": "encode", "text": sys_parts["protected_state"]},
        "domain_skill": {"kind": "encode", "text": sys_parts["domain_skill"]},
        "user_goal": {"kind": "encode", "text": user_parts["user_goal"]},
        "synthetic_padding": {"kind": "encode", "text": user_parts["synthetic_padding"]},
        "history": {"kind": "encode", "text": history_text},
        "schemas": {"kind": "encode", "text": json.dumps(tools, ensure_ascii=False)},
    }
    counts = tokenize(payload)
    full = counts["full_with_tools"]["tokens"]
    no_tools = counts["full_no_tools"]["tokens"]
    tools_overhead = max(0, full - no_tools)
    content_tokens = (
        counts["stable_instructions"]["tokens"]
        + counts["protected_state"]["tokens"]
        + counts["domain_skill"]["tokens"]
        + counts["user_goal"]["tokens"]
        + counts["synthetic_padding"]["tokens"]
        + counts["history"]["tokens"]
    )
    template_overhead = max(0, no_tools - content_tokens)
    rendered = counts["full_with_tools"].get("rendered") or ""
    segments = {
        "stable_instructions_tokens": counts["stable_instructions"]["tokens"],
        "protected_state_tokens": counts["protected_state"]["tokens"],
        "domain_skill_tokens": counts["domain_skill"]["tokens"],
        "user_goal_tokens": counts["user_goal"]["tokens"],
        "synthetic_padding_tokens": counts["synthetic_padding"]["tokens"],
        "history_tokens": counts["history"]["tokens"],
        "tool_schema_tokens": tools_overhead,
        "schema_json_encode_tokens": counts["schemas"]["tokens"],
        "chat_template_overhead_tokens": template_overhead,
        "assistant_history_messages": len(assistant_msgs),
        "tool_result_messages": len(tool_results),
        "rag_tokens": 0,
        "evidence_reference_tokens": 0,
    }
    reconstructed = content_tokens + tools_overhead + template_overhead
    counts["full_with_tools"].pop("rendered", None)
    counts["rendered_contains_padding"] = bool(user_parts["synthetic_padding"] and user_parts["synthetic_padding"][:20] in rendered)
    counts["rendered_contains_goal"] = user_parts["user_goal"][:40] in rendered
    return {
        "request_id": req["request_id"],
        "roles": [m.get("role") for m in messages],
        "active_tools": [s.get("function", {}).get("name") for s in tools],
        "compiler_estimator": req["manifest"].get("estimator"),
        "compiler_estimated_input_tokens": req["manifest"].get("estimated_input_tokens"),
        "compiler_segments": req["manifest"].get("segments"),
        "historical_actual_input_tokens": req["actual_input_tokens"],
        "provider_error": req["provider_error"],
        "tokenizer_full_prompt_tokens": full,
        "tokenizer_full_without_tools": no_tools,
        "segments": segments,
        "segment_sum": reconstructed,
        "segment_sum_delta_vs_full": reconstructed - full,
        "raw_counts": counts,
        "chars": {
            "system": len(system),
            "user": len(user),
            "history": sum(len(m.get("content") or "") if isinstance(m.get("content"), str) else 0 for m in history),
            "schemas_json": len(json.dumps(tools, ensure_ascii=False)),
        },
    }


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=False)
    short_reqs = load_trace_requests(SHORT_JOURNEY)
    long_reqs = load_trace_requests(LONG_JOURNEY)
    short_audits = [audit_request(req) for req in short_reqs]
    long_audits = [audit_request(req) for req in long_reqs]
    long_first = long_audits[0]
    report = {
        "tokenizer": "mlx-lm apply_chat_template tokenize=True add_generation_prompt=True",
        "snapshot": str(SNAPSHOT),
        "source_traces": {
            "short": str(SHORT_JOURNEY.relative_to(ROOT)),
            "long": str(LONG_JOURNEY.relative_to(ROOT)),
        },
        "historical": {
            "long_launcher_prompt_tokens": HISTORICAL_LONG_PROMPT_TOKENS,
            "short_first_actual_input_tokens": HISTORICAL_SHORT_FIRST_TOKENS,
            "short_second_actual_input_tokens": HISTORICAL_SHORT_SECOND_TOKENS,
        },
        "per_request": {
            "short": short_audits,
            "long": long_audits,
        },
        "per_task": {
            "short_request_count": len(short_audits),
            "short_tokenizer_input_sum": sum(item["tokenizer_full_prompt_tokens"] for item in short_audits),
            "long_request_count": len(long_audits),
            "long_tokenizer_input_sum": sum(item["tokenizer_full_prompt_tokens"] for item in long_audits),
        },
        "findings": {
            "long_matches_historical_11400": long_first["tokenizer_full_prompt_tokens"] == HISTORICAL_LONG_PROMPT_TOKENS,
            "compiler_underestimated_long": (
                long_first["compiler_estimated_input_tokens"] < long_first["tokenizer_full_prompt_tokens"]
            ),
            "padding_share_of_long": round(
                long_first["segments"]["synthetic_padding_tokens"] / long_first["tokenizer_full_prompt_tokens"], 4
            ),
            "duplicate_tool_definitions": False,
            "full_tool_results_reinjected": any(
                item["segments"]["tool_result_messages"] > 0 for item in short_audits + long_audits
            ),
            "unrelated_merchant_tools_on_inventory_task": [
                name for name in long_first["active_tools"]
                if name not in {"get_listings", "manage_inventory", "investigate_incident", "read_tool_page"}
            ],
        },
    }
    (OUT / "audit.json").write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n")
    print(json.dumps({
        "out": str(OUT),
        "long_full": long_first["tokenizer_full_prompt_tokens"],
        "long_estimated": long_first["compiler_estimated_input_tokens"],
        "long_segments": long_first["segments"],
        "short_full": [item["tokenizer_full_prompt_tokens"] for item in short_audits],
        "findings": report["findings"],
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
