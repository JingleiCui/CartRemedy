"""Extract only metrics from the completed sealed Retail test-subset run."""

from collections import Counter
import json
from pathlib import Path


def main():
    runs = sorted(Path(".cache/benchmarks").glob("retail-held-out-full-*"))
    if not runs:
        raise SystemExit("No held-out run")
    directory = runs[-1]
    manifest = json.loads((directory / "manifest.json").read_bytes())
    snapshot = json.loads((directory / "results.json").read_bytes())
    expected = manifest["task_ids"]
    records = {}
    for item in snapshot["simulations"]:
        task_id = item["task_id"]
        reward = item.get("reward_info") or {}
        records[task_id] = {
            "id": task_id, "reward": reward.get("reward"), "termination": item["termination_reason"],
            "db_checked": reward.get("db_check") is not None,
            "nl_checks": len(reward.get("nl_assertions") or []), "seconds": round(item["duration"], 3),
            "invalid_tools": sum(bool(msg.get("error")) for msg in item["messages"] if msg["role"] == "tool"),
        }
    for task_id in expected:
        if task_id in records:
            print(json.dumps(records[task_id]))
    stats = Counter(record["termination"] for record in records.values())
    print(json.dumps({
        "protocol": "custom-local", "expected": len(expected), "completed": len(records),
        "successes": sum(record["reward"] == 1 for record in records.values()),
        "db_checks": sum(record["db_checked"] for record in records.values()),
        "nl_checks": sum(record["nl_checks"] for record in records.values()),
        "termination": dict(stats), "result_path": str(directory / "results.json"),
    }))
    return int(set(records) != set(expected))


if __name__ == "__main__":
    raise SystemExit(main())
