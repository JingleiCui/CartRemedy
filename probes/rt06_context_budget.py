"""RT-06: compare historical long restock request tokens before/after compiler changes."""

from __future__ import annotations

import json
from pathlib import Path
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from cartremedy.context_compiler import compile_request_context
from cartremedy.runtime.provider import ModelRequest
from cartremedy.runtime.state import Goal, TaskState
from cartremedy.runtime.tokenizer import count_chat_tokens

LONG_JOURNEY = ROOT / "docs/evidence/T29/production/t05-3-mlx-pinned-16k/long-journey.jsonl"
BASELINE = ROOT / "docs/evidence/T05/production/rt05-context-audit-1797753846/audit.json"
RUN_ID = str(int(time.time()))
OUT = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / ".cache/cartremedy/evidence/T05" / f"rt06-context-budget-{RUN_ID}"


def load_long_request() -> dict:
    for line in LONG_JOURNEY.read_text().splitlines():
        row = json.loads(line)
        if row.get("stage") != "trace":
            continue
        compiled = schemas = None
        user = None
        for event in row["data"]:
            if event["type"] == "context_compiled":
                compiled = event["payload"]
            elif event["type"] == "model_request":
                schemas = event["payload"]["schemas"]
            elif event["type"] == "turn_started":
                user = event["payload"]["text"]
        return {"compiled": compiled, "schemas": schemas, "user": user}
    raise RuntimeError("missing long trace")


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=False)
    req = load_long_request()
    before_messages = req["compiled"]["compiled_messages"]
    schemas = req["schemas"]
    before = count_chat_tokens(before_messages, schemas)
    task = TaskState(
        id="rt06", session_id="rt06", revision=1, intent_revision=1, status="running",
        goals=[Goal(id="g1", source_message_id="m1", text=req["user"], target_ref="AR-1301")],
    )
    digest = ModelRequest(messages=[], tools=schemas, max_output=1024, request_id="rt06").schema_digest()
    after_messages, manifest = compile_request_context(
        base_system_prompt=before_messages[0]["content"].split("\nAuthoritative task state", 1)[0],
        task=task,
        history=[{"role": "user", "content": req["user"]}],
        schemas=schemas,
        request_id="rt06:1:1",
        schema_digest=digest,
        context_window=8192,
        max_output=1024,
        capabilities="\n".join(
            part for part in before_messages[0]["content"].split("\n")
            if part.startswith("Active trusted domain skill") or part.startswith("# ") or part.startswith("- ")
        ),
        query=req["user"],
    )
    after = count_chat_tokens(after_messages, schemas)
    report = {
        "baseline_audit": str(BASELINE.relative_to(ROOT)),
        "before_tokens": before,
        "after_tokens": after,
        "delta": after - before,
        "after_fits_8k_with_1024_reserve": after + 1024 + 256 <= 8192,
        "protected_repeats_padding": "🧩" in after_messages[0]["content"],
        "user_keeps_padding": "🧩" in after_messages[1]["content"],
        "hard_goal_target_kept": "AR-1301" in after_messages[0]["content"],
        "manifest": manifest.model_dump(mode="json"),
        "oracle_changed": False,
        "note": "Compiler-only comparison on the historical long restock request. No model generation and no Oracle change.",
    }
    (OUT / "compare.json").write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n")
    print(json.dumps({k: report[k] for k in report if k != "manifest"}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
