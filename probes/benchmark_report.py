"""Extract the preregistered 24-step development comparison from raw τ-bench runs."""

import json
from pathlib import Path


def main():
    summaries = {}
    for directory in sorted(Path(".cache/benchmarks").glob("retail-0-*")):
        if not (directory / "results.json").is_file():
            continue
        manifest = json.loads((directory / "manifest.json").read_bytes())
        command = manifest["entrypoint"]
        if command[command.index("--max-steps") + 1] != "24":
            continue
        results = json.loads((directory / "results.json").read_bytes())
        simulations = results["simulations"]
        strategy = manifest.get("strategy", "all")
        total = {"assistant": {}, "user": {}}
        for role in total:
            rows = [message["usage"] for run in simulations for message in run["messages"]
                    if message["role"] == role and message.get("usage") is not None]
            for field in ("prompt_tokens", "completion_tokens"):
                values = [row[field] for row in rows if row.get(field) is not None]
                total[role][field] = sum(values) if values else None
        successful = sum(run["reward_info"]["reward"] == 1 for run in simulations)
        summaries[strategy] = {
            "strategy": strategy, "task_id": manifest["task_id"], "successful": successful,
            "cases": len(simulations), "model": manifest["model"]["model"], "model_digest": manifest["model"]["digest"],
            "termination": [run["termination_reason"] for run in simulations],
            "reward": [run["reward_info"]["reward"] for run in simulations],
            "seconds": [round(run["duration"], 3) for run in simulations], "tokens": total,
            "tokens_per_success": None if not successful else sum(
                count or 0 for tokens in total.values() for count in tokens.values()
            ) / successful,
            "source": str(directory / "results.json"),
        }
    for strategy in ("all", "candidate", "full"):
        if strategy not in summaries:
            raise SystemExit(f"Missing raw run for {strategy}")
        print(json.dumps(summaries[strategy]))


if __name__ == "__main__":
    main()
