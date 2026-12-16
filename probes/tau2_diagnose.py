"""Summarize Retail traces by phase without exporting conversations or tool arguments."""
from collections import Counter
import argparse
import json
from pathlib import Path

PHASES = {
    "find_user_id_by_email": "identity",
    "find_user_id_by_name_zip": "identity",
    "get_user_details": "order_discovery",
    "get_order_details": "order_discovery",
    "get_product_details": "product_lookup",
    "list_all_product_types": "product_lookup",
    "transfer_to_human_agents": "transfer",
}


def phase(name):
    if name.startswith(("cancel_", "modify_", "return_", "exchange_")):
        return "write"
    return PHASES.get(name, "other")


def summarize(simulation):
    pending = {}
    successes = Counter()
    errors = Counter()
    mixed = multiple = unmatched = 0
    for message in simulation["messages"]:
        calls = message.get("tool_calls") or []
        if message["role"] == "assistant":
            mixed += bool(calls and (message.get("content") or "").strip())
            multiple += len(calls) > 1
            pending.update((call["id"], phase(call["name"])) for call in calls)
        elif message["role"] == "tool" and message.get("requestor", "assistant") == "assistant":
            stage = pending.pop(message["id"], None)
            if stage is None:
                unmatched += 1
            elif message.get("error"):
                errors[stage] += 1
            else:
                successes[stage] += 1
    info = simulation.get("reward_info") or {}
    return {
        "task_id": simulation["task_id"], "stop": simulation["termination_reason"],
        "reward": info.get("reward"), "done": successes, "tool_errors": errors,
        "mixed_text_tools": mixed, "multiple_tool_turns": multiple,
        "unmatched_tool_results": unmatched, "unanswered_calls": len(pending),
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("results", nargs="+", type=Path)
    args = parser.parse_args()
    for path in args.results:
        rows = [summarize(simulation) for simulation in json.loads(path.read_text())["simulations"]]
        print(json.dumps({
            "run": path.parent.name, "attempts": len(rows),
            "reached_phase": {stage: sum(stage in row["done"] for row in rows)
                              for stage in ("identity", "order_discovery", "product_lookup", "write", "transfer")},
            "mixed_turns": sum(row["mixed_text_tools"] for row in rows),
            "multiple_turns": sum(row["multiple_tool_turns"] for row in rows),
            "unmatched_results": sum(row["unmatched_tool_results"] for row in rows),
            "unanswered_calls": sum(row["unanswered_calls"] for row in rows),
            **({"trials": rows} if "held-out" not in path.parent.name else {}),
        }))


if __name__ == "__main__":
    main()
