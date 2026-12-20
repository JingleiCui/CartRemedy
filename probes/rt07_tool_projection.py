"""RT-07: compare historical restock schemas/results before and after projection + domain tool selection."""

from __future__ import annotations

import json
from pathlib import Path
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from cartremedy.runtime.tokenizer import count_chat_tokens, count_text_tokens
from cartremedy.tool_projection import project_tool_payload, select_domain_tools

SHORT_JOURNEY = ROOT / "docs/evidence/T29/production/t05-3-mlx-pinned-16k/short-journey.jsonl"
RUN_ID = str(int(time.time()))
OUT = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / ".cache/cartremedy/evidence/T05" / f"rt07-tool-projection-{RUN_ID}"


def load_short() -> dict:
    for line in SHORT_JOURNEY.read_text().splitlines():
        row = json.loads(line)
        if row.get("stage") != "trace":
            continue
        schemas = None
        listing = None
        compiled = None
        user = None
        for event in row["data"]:
            if event["type"] == "model_request" and schemas is None:
                schemas = event["payload"]["schemas"]
            elif event["type"] == "tool_result" and listing is None:
                listing = event["payload"]
            elif event["type"] == "context_compiled" and compiled is None:
                compiled = event["payload"]["compiled_messages"]
            elif event["type"] == "turn_started":
                user = event["payload"]["text"]
        return {"schemas": schemas, "listing": listing, "compiled": compiled, "user": user}
    raise RuntimeError("missing short trace")


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=False)
    data = load_short()
    permitted = [s["function"]["name"] for s in data["schemas"] if s["function"]["name"] != "read_tool_page"]
    selected = sorted(select_domain_tools("merchant", data["user"], permitted, "merchant-inventory"))
    selected_schemas = [s for s in data["schemas"] if s["function"]["name"] in set(selected) | {"read_tool_page"}]
    before_schema_tokens = count_text_tokens(data["schemas"])
    after_schema_tokens = count_text_tokens(selected_schemas)
    listing_payload = {"status": data["listing"].get("status"), "data": data["listing"].get("data")}
    projected = project_tool_payload("get_listings", listing_payload, query=data["user"])
    before_result_tokens = count_text_tokens(listing_payload)
    after_result_tokens = count_text_tokens(projected)
    before_prompt = count_chat_tokens(data["compiled"], data["schemas"])
    after_prompt = count_chat_tokens(data["compiled"], selected_schemas)
    report = {
        "user": data["user"],
        "before_tools": [s["function"]["name"] for s in data["schemas"]],
        "after_tools": [s["function"]["name"] for s in selected_schemas],
        "before_schema_tokens": before_schema_tokens,
        "after_schema_tokens": after_schema_tokens,
        "before_listing_tokens": before_result_tokens,
        "after_listing_tokens": after_result_tokens,
        "listing_keeps_stock": projected.get("data", {}).get("listing", {}).get("stock") == 40,
        "listing_keeps_price": projected.get("data", {}).get("listing", {}).get("price") == 42.0,
        "before_first_prompt_tokens": before_prompt,
        "after_first_prompt_tokens_same_messages_selected_tools": after_prompt,
        "full_artifact_source": "short-journey tool_result event remains complete",
        "s02_s03": "not_run_this_probe",
    }
    (OUT / "compare.json").write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
