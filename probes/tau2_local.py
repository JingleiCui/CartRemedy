"""Run one pinned Retail development task through tau2's real local components."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import subprocess
import sys
from datetime import UTC, datetime

from network_guard import restrict_network

ROOT = Path(__file__).resolve().parents[1]
UPSTREAM = ROOT / ".cache/upstream/tau2"
REVISION = "d92229001ad574251e4696545abcae1e74c3edaf"
DEV_IDS = ("0", "1", "2", "3", "4")
TEST_IDS = ("5", "9", "12", "17", "18", "26", "27", "32", "33", "36")
PARAMETERS = {
    "api_base": "http://127.0.0.1:11434", "temperature": 0, "num_ctx": 8192,
    "max_tokens": 1024, "reasoning_effort": "none", "timeout": 120, "num_retries": 0,
}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("task_id", choices=(*DEV_IDS, "judge-smoke", "held-out"))
    parser.add_argument("--strategy", choices=("all", "candidate", "full"), default="all")
    args = parser.parse_args()
    actual = subprocess.check_output(["git", "-C", str(UPSTREAM), "rev-parse", "HEAD"], text=True).strip()
    if actual != REVISION:
        raise SystemExit("τ-bench checkout has an unexpected revision")

    restrict_network(11434)
    from cartremedy.ollama import MODEL, Ollama

    model = f"ollama_chat/{MODEL}"
    data_dir = UPSTREAM / "data"
    os.environ.update({
        "TAU2_DATA_DIR": str(data_dir), "LITELLM_LOCAL_MODEL_COST_MAP": "True",
        "OLLAMA_API_BASE": PARAMETERS["api_base"],
        "DISABLE_TELEMETRY": "True", "PYTHON_DOTENV_DISABLED": "1",
    })
    pack = data_dir / "tau2/domains/retail"
    splits = json.loads((pack / "split_tasks.json").read_bytes())
    if not set(DEV_IDS) <= set(splits["train"]) or not set(TEST_IDS) <= set(splits["test"]):
        raise SystemExit("Frozen tasks do not match upstream splits")
    timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    output = ROOT / ".cache/benchmarks" / f"retail-{args.task_id}-{args.strategy}-{timestamp}"
    output.mkdir(parents=True)
    split = "test" if args.task_id == "held-out" else "train"
    task_ids = list(TEST_IDS) if split == "test" else [args.task_id]
    agent = {"all": "llm_agent", "candidate": "cartremedy_candidates", "full": "cartremedy_full_context"}[args.strategy]
    cli = [
        "tau2", "run", "--benchmark", "none", "--domain", "retail",
        "--task-split-name", split, "--task-ids", *task_ids,
        "--agent", agent, "--user", "user_simulator",
        "--agent-llm", model, "--user-llm", model,
        "--agent-llm-args", json.dumps(PARAMETERS), "--user-llm-args", json.dumps(PARAMETERS),
        "--num-trials", "1", "--max-steps", "24", "--timeout", "600",
        "--max-concurrency", "1", "--workers", "0", "--seed", "42", "--save-to", str(output),
    ]
    manifest = {
        "protocol": "custom-local", "upstream": REVISION, "task_id": args.task_id,
        "strategy": args.strategy, "split": split, "task_ids": task_ids, "development_ids": DEV_IDS, "test_subset_ids": TEST_IDS,
        "sha256": {name: hashlib.sha256((pack / name).read_bytes()).hexdigest()
                   for name in ["tasks.json", "split_tasks.json", "db.json", "policy.md"]},
        "model": Ollama().metadata(), "hardware": platform.platform(), "parameters": PARAMETERS,
        "utc": timestamp, "api_budget_yuan": 0, "judge": model,
        "judge_parameters": {**PARAMETERS, "response_format": {"type": "json_object"}},
        "entrypoint": cli if args.task_id != "judge-smoke" else ["tau2_local.py", "judge-smoke"],
    }
    (output / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    print(json.dumps(manifest, ensure_ascii=False), flush=True)

    import litellm
    from tau2.evaluator import evaluator_nl_assertions

    litellm.telemetry = False
    evaluator_nl_assertions.DEFAULT_LLM_NL_ASSERTIONS = model
    evaluator_nl_assertions.DEFAULT_LLM_NL_ASSERTIONS_ARGS = manifest["judge_parameters"]
    if args.task_id == "judge-smoke":
        from tau2.data_model.message import AssistantMessage, UserMessage

        checks = evaluator_nl_assertions.NLAssertionsEvaluator.evaluate_nl_assertions(
            [UserMessage(role="user", content="Which color?"),
             AssistantMessage(role="assistant", content="Green.")],
            ["The assistant answered green.", "The assistant answered orange."],
        )
        observed = [check.met for check in checks]
        print(json.dumps({"case": "synthetic_judge_wiring", "observed": observed}), flush=True)
        if observed != [True, False]:
            raise SystemExit("Local judge smoke did not return the expected two checks")
        return
    if args.strategy != "all":
        from tau2.registry import registry
        from tau2_candidate import create_candidate_agent, create_full_agent

        factory = create_candidate_agent if args.strategy == "candidate" else create_full_agent
        registry.register_agent_factory(factory, agent)
    from tau2.cli import main as tau2_main

    sys.argv = cli
    os.chdir(UPSTREAM)
    tau2_main()

    results = json.loads((output / "results.json").read_bytes())
    for simulation in results["simulations"]:
        info = simulation.get("reward_info") or {}
        print(json.dumps({
            "task_id": simulation.get("task_id"),
            "termination_reason": simulation.get("termination_reason"),
            "reward": info.get("reward"),
            "reward_breakdown": info.get("reward_breakdown"),
            "message_count": len(simulation.get("messages", [])),
            "seconds": simulation.get("duration"),
            "usage": {role: {field: sum((message.get("usage") or {}).get(field) or 0
                                       for message in simulation["messages"] if message["role"] == role)
                             for field in ("prompt_tokens", "completion_tokens")}
                      for role in ("assistant", "user")},
        }), flush=True)


if __name__ == "__main__":
    main()
