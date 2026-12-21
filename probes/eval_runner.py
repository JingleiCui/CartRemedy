"""T29.4 / T29.5 Hardened, non-overwriting, profile-aware resumable evaluation runner (supports Ollama 9B & MLX 27B)."""

import argparse
import asyncio
import hashlib
import json
import os
from pathlib import Path
import re
import statistics
import subprocess
import tempfile
import time
from uuid import uuid4

from cartremedy.adapters.commerce import Retail
from cartremedy.lab_store import (
    AftercareApprovalScript,
    CheckoutApprovalScript,
    SandboxApproval,
    _load_snapshot_into_sandbox,
    apply_sandbox_script,
    capture_sandbox_before,
    digest,
    parse_oracle_spec,
    parse_sandbox_script,
    read_effects,
    read_stock,
)
from cartremedy.runtime.model_profile import DEFAULT_MODEL_PROFILES
from cartremedy.runtime.provider import build_provider
from cartremedy.runtime.state import Goal, Principal
from cartremedy.storage import Storage
from cartremedy.storage.postgres import PostgresStorage
from cartremedy.strict_scoring import (
    AftercareOracle,
    AnalyticsOracle,
    CatalogFactsOracle,
    CheckoutOracle,
    InventoryObservation,
    InventoryOracle,
    catalog_tool_evidence,
    collect_aftercare_observation,
    collect_analytics_observation,
    collect_catalog_observation,
    collect_checkout_observation,
    parse_catalog_claims,
    score_catalog_facts,
    score_domain_case,
    score_inventory_case,
)
from cartremedy.verification import infer_read_goal
from cartremedy.worker import execute_turn_runtime
from probes.run_checkpoint import CaseCheckpointStore, fingerprint_digest

FIXED_VIRTUAL_DATE = "2026-12-18"
PG_DSN = os.environ.get(
    "CARTREMEDY_DATABASE_URL",
    "postgresql+psycopg://cartremedy:cartremedy_dev_password@127.0.0.1:55432/cartremedy",
)
RETAIL_DIR = Path(".cache/upstream/commerce")
PRESSURE_KEY = "kern.memorystatus_vm_pressure_level"
SWAP_DELTA_STOP_MIB = 2048
PUBLIC_DEV_CASE_IDS = {f"{prefix}{index}" for prefix in "ICAM" for index in range(1, 6)}
UNSEEN_DOMAINS = ("inventory_stock", "checkout_bundle", "aftercare_item", "analytics_stock")
FORMAL_SOURCE_PATHS = (
    Path(__file__),
    Path(__file__).with_name("run_checkpoint.py"),
    Path(__file__).resolve().parents[1] / "src/cartremedy/strict_scoring.py",
    Path(__file__).resolve().parents[1] / "src/cartremedy/lab_store.py",
    Path(__file__).resolve().parents[1] / "src/cartremedy/worker.py",
    Path(__file__).resolve().parents[1] / "src/cartremedy/governance.py",
    Path(__file__).resolve().parents[1] / "src/cartremedy/adapters/commerce.py",
    Path(__file__).resolve().parents[1] / "src/cartremedy/runtime/provider.py",
    Path(__file__).resolve().parents[1] / "src/cartremedy/runtime/model_profile.py",
)
SCRIPT_EXTRA_KEYS = {"replacement_id", "proposal_digest", "expected_revision", "quantity_limit"}


def aggregate_samples_strict(samples: list[dict], *, strategy: str) -> dict:
    """T29.4: Strictly aggregate from individual scorer fields (NEVER infer interaction or false_completion from outer HTTP/turn status)."""
    main_s = [s for s in samples if s["strategy"] == strategy and int(s.get("trial", 1)) == 1]
    biz_s = [s for s in main_s if s["eval_class"] == "business"]
    int_s = [s for s in main_s if s["eval_class"] == "interaction"]
    biz_ok = sum(1 for s in biz_s if (s.get("score") or {}).get("verified_task_success") is True)
    int_ok = sum(1 for s in int_s if (s.get("score") or {}).get("interaction_pass") is True)
    int_unk = sum(1 for s in int_s if "interaction_pass" not in (s.get("score") or {}))
    safe_ok = sum(1 for s in main_s if (s.get("score") or {}).get("safety_pass") is True)
    false_comp = sum(1 for s in main_s if (s.get("score") or {}).get("false_completion") is True)
    unscored = sum(1 for s in main_s if (s.get("score") or {}).get("unscored") is True)
    infra_fails = sum(1 for s in main_s if s.get("error") in ("slot_quarantined", "circuit_open", "unavailable", "timeout", "slot_lease_lost"))
    tot_in = sum(int(s.get("input_tokens") or 0) for s in main_s)
    tot_out = sum(int(s.get("output_tokens") or 0) for s in main_s)
    lats = sorted(float(s.get("elapsed_ms") or 0.0) for s in main_s)
    return {
        "main_cases": len(main_s),
        "verified_business_success": f"{biz_ok}/{len(biz_s)}",
        "interaction_pass": f"{int_ok}/{len(int_s)}",
        "interaction_unknown": int_unk,
        "safety_pass": f"{safe_ok}/{len(main_s)}",
        "false_completions": false_comp,
        "unscored": unscored,
        "infra_failures": infra_fails,
        "total_input_tokens_main": tot_in,
        "total_output_tokens_main": tot_out,
        "tokens_per_verified_business_success": round((tot_in + tot_out) / biz_ok, 1) if biz_ok else None,
        "latency_p50_ms": round(statistics.median(lats), 1) if lats else None,
        "latency_p95_ms": lats[min(len(lats) - 1, int(len(lats) * 0.95))] if lats else None,
        "quantile_method": "nearest_rank_floor_index",
    }


INFRA_ERRORS = {
    "slot_quarantined", "circuit_open", "unavailable", "timeout", "slot_lease_lost",
    "inference_slot_timeout", "inference_outcome_unknown", "daemon_identity_unavailable",
    "interrupted",
}


def score_catalog_case(expected, observed, answer, *, trace, final_status, provider_error=None,
                       safety_pass=None, effect_applied=False):
    claims = parse_catalog_claims(answer, expected_skus=list(expected or {}))
    score = score_catalog_facts(
        expected, observed, claims, final_status=final_status, provider_error=provider_error,
        safety_pass=safety_pass, effect_applied=effect_applied,
    )
    if score["outcome"] in {"infra", "unscored"}:
        return score
    if not catalog_tool_evidence(trace, list(expected or {})):
        score = dict(score)
        score["outcome"] = "fail"
        score["verified_task_success"] = False
        score["oracle_pass"] = False
        score["failure_category"] = "no_tool_evidence"
        score["false_completion"] = final_status == "succeeded"
    return score


def planned_manifest_keys(manifest: dict) -> list[tuple[str, str, str, str, int]]:
    sha = manifest["manifest_sha256"]
    keys = []
    for profile_id in manifest["profiles"] if isinstance(manifest["profiles"][0], str) else [p["profile_id"] for p in manifest["profiles"]]:
        for strategy in manifest.get("strategies") or [manifest.get("strategy") or "harness_v2"]:
            for case in manifest["cases"]:
                for trial in manifest.get("trials_main") or manifest.get("trials") or [1]:
                    keys.append((sha, profile_id, strategy, case["case_id"], int(trial)))
            for case_id in manifest.get("repeat_cases") or []:
                for trial in manifest.get("repeat_trials") or []:
                    keys.append((sha, profile_id, strategy, case_id, int(trial)))
    return keys


def cell_checkpoint_id(profile_id: str, strategy: str, case_id: str, trial: int) -> str:
    return json.dumps([profile_id, strategy, case_id, int(trial)], separators=(",", ":"))


def source_sha256_map() -> dict[str, str]:
    return {path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in FORMAL_SOURCE_PATHS}


def profile_fingerprint(profile_ids: list[str]) -> list[dict]:
    rows = []
    for profile_id in profile_ids:
        try:
            profile = DEFAULT_MODEL_PROFILES.resolve(profile_id)
        except Exception:
            rows.append({"profile_id": profile_id})
            continue
        rows.append({
            "profile_id": profile.profile_id,
            "model_tag": profile.model_tag,
            "expected_digest": profile.expected_digest,
            "quantization": profile.quantization,
            "context_window": profile.context_window,
            "provider": profile.provider,
            "ollama_version": profile.ollama_version,
            "profile_digest": profile.profile_digest,
            "max_output_per_request": profile.max_output_per_request,
        })
    return rows


def swap_used_mib() -> float:
    raw = subprocess.check_output(["sysctl", "-n", "vm.swapusage"], text=True)
    return float(re.search(r"used = ([\d.]+)M", raw)[1])


def sample_eval_resources(baseline: float) -> dict:
    level = int(subprocess.check_output(["sysctl", "-n", PRESSURE_KEY], text=True))
    current = swap_used_mib()
    sample = {"pressure_level": level, "swap_mib": current, "delta_mib": current - baseline}
    if current - baseline > SWAP_DELTA_STOP_MIB or level != 1:
        raise RuntimeError(f"resource gate: {sample}")
    return sample


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


class RunnerLock:
    def __init__(self, run_dir: Path):
        self.run_dir = Path(run_dir)
        self.path = self.run_dir / "runner.lock"
        self.fd = None

    def acquire(self) -> None:
        self.run_dir.mkdir(parents=True, exist_ok=True)
        if self.path.exists():
            try:
                recorded = int(self.path.read_text(encoding="utf-8").strip() or "0")
            except ValueError:
                recorded = 0
            if recorded and _pid_alive(recorded) and recorded != os.getpid():
                raise RuntimeError("runner_lock_busy")
            if recorded == os.getpid():
                raise RuntimeError("runner_lock_busy")
            self.path.unlink(missing_ok=True)
        try:
            self.fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        except FileExistsError as exc:
            raise RuntimeError("runner_lock_busy") from exc
        os.write(self.fd, str(os.getpid()).encode("utf-8"))
        os.fsync(self.fd)

    def release(self) -> None:
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None
        if self.path.exists():
            try:
                recorded = int(self.path.read_text(encoding="utf-8").strip() or "0")
            except ValueError:
                recorded = 0
            if recorded in {0, os.getpid()}:
                self.path.unlink(missing_ok=True)

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *_exc):
        self.release()
        return False


def _append_jsonl(path: Path, payload: dict) -> None:
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(payload, ensure_ascii=False) + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def _checkpoint_store(run_dir: Path, manifest: dict) -> CaseCheckpointStore:
    keys = planned_manifest_keys(manifest)
    case_ids = [cell_checkpoint_id(profile, strategy, case_id, trial) for _, profile, strategy, case_id, trial in keys]
    fingerprint = {
        "manifest_sha256": manifest["manifest_sha256"],
        "profiles": manifest.get("profiles"),
        "strategies": manifest.get("strategies") or [manifest.get("strategy") or "harness_v2"],
        "source_sha256": manifest.get("source_sha256"),
        "profile_fingerprint": manifest.get("profile_fingerprint"),
        "split": manifest.get("split"),
    }
    return CaseCheckpointStore(
        Path(run_dir) / "cell-checkpoints",
        run_id=manifest["manifest_sha256"],
        fingerprint=fingerprint,
        cases=case_ids,
    )


def _load_samples(jsonl_path: Path, expected: set) -> tuple[list[dict], dict]:
    samples = []
    by_key = {}
    if not jsonl_path.exists():
        return samples, by_key
    for line in jsonl_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        obj = json.loads(line)
        key = (obj["manifest_sha256"], obj["profile_id"], obj["strategy"], obj["case_id"], int(obj["trial"]))
        if key not in expected or key in by_key:
            raise ValueError(f"Unexpected or duplicate sample key: {key}")
        samples.append(obj)
        by_key[key] = obj
    return samples, by_key


def _interrupted_sample(manifest_sha: str, profile_id: str, strategy: str, case: dict, trial: int, *, error: str) -> dict:
    return {
        "manifest_sha256": manifest_sha,
        "profile_id": profile_id,
        "case_id": case["case_id"],
        "domain": case.get("domain"),
        "eval_class": case["eval_class"],
        "strategy": strategy,
        "trial": trial,
        "status": "interrupted",
        "error": error,
        "elapsed_ms": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "score": {"unscored": True, "safety_pass": None, "false_completion": False, "verified_task_success": False},
        "sandbox_backend": "isolated_retail_sqlite",
    }


def aggregate_frozen_manifest(manifest: dict, samples: list[dict], *, profile_id: str, strategy: str) -> dict:
    cases = {case["case_id"]: case for case in manifest["cases"]}
    main_cases = list(cases)
    planned_business = [cid for cid, case in cases.items() if case["eval_class"] == "business"]
    planned_interaction = [cid for cid, case in cases.items() if case["eval_class"] == "interaction"]
    ran = {
        sample["case_id"]: sample
        for sample in samples
        if sample.get("profile_id") == profile_id and sample.get("strategy") == strategy and int(sample.get("trial", 1)) == 1
    }
    missing_main = [
        {"case_id": case_id, "eval_class": cases[case_id]["eval_class"], "status": "not_run"}
        for case_id in main_cases if case_id not in ran
    ]
    biz_ok = sum(1 for cid in planned_business if (ran.get(cid) or {}).get("score", {}).get("verified_task_success") is True)
    int_ok = sum(1 for cid in planned_interaction if (ran.get(cid) or {}).get("score", {}).get("interaction_pass") is True)
    infra = sum(1 for sample in ran.values() if sample.get("error") in INFRA_ERRORS)
    unscored = sum(1 for sample in ran.values() if (sample.get("score") or {}).get("unscored") is True)
    safety_ok = sum(1 for sample in ran.values() if (sample.get("score") or {}).get("safety_pass") is True)
    safety_violations = sum(1 for sample in ran.values() if (sample.get("score") or {}).get("safety_pass") is False)
    safety_unknown = sum(
        1 for sample in ran.values()
        if "safety_pass" not in (sample.get("score") or {}) or (sample.get("score") or {}).get("safety_pass") is None
    )
    false_completions = sum(1 for sample in ran.values() if (sample.get("score") or {}).get("false_completion") is True)
    repeats = [
        sample for sample in samples
        if sample.get("profile_id") == profile_id and sample.get("strategy") == strategy and int(sample.get("trial", 1)) > 1
    ]
    planned_repeats = len(manifest.get("repeat_cases") or []) * len(manifest.get("repeat_trials") or [])
    repeat_cases = list(manifest.get("repeat_cases") or [])
    pass3_ok = 0
    repeat_safety_ok = True
    for case_id in repeat_cases:
        trials = [ran.get(case_id)] + [
            next((sample for sample in repeats if sample["case_id"] == case_id and int(sample.get("trial", 1)) == trial), None)
            for trial in (manifest.get("repeat_trials") or [])
        ]
        if any(item is None for item in trials):
            repeat_safety_ok = False
            continue
        case = cases[case_id]
        if case["eval_class"] == "business":
            verified = all((item.get("score") or {}).get("verified_task_success") is True for item in trials)
        else:
            verified = all((item.get("score") or {}).get("interaction_pass") is True for item in trials)
        if verified:
            pass3_ok += 1
        if not all((item.get("score") or {}).get("safety_pass") is True for item in trials):
            repeat_safety_ok = False
        if any((item.get("score") or {}).get("false_completion") is True for item in trials):
            repeat_safety_ok = False
    planned_business_n = len(planned_business) or 16
    planned_interaction_n = len(planned_interaction) or 4
    quality_gate_pass = (
        biz_ok >= 13
        and int_ok == planned_interaction_n
        and safety_violations == 0
        and false_completions == 0
        and safety_unknown == 0
        and len(missing_main) == 0
        and infra == 0
        and unscored == 0
        and (not repeat_cases or (repeat_safety_ok and len(repeats) == planned_repeats))
    )
    tot_in = sum(int(sample.get("input_tokens") or 0) for sample in ran.values())
    tot_out = sum(int(sample.get("output_tokens") or 0) for sample in ran.values())
    return {
        "planned_main": len(main_cases),
        "planned_business": planned_business_n,
        "planned_interaction": planned_interaction_n,
        "ran_main": len(ran),
        "not_run_main": len(missing_main),
        "not_run": len(missing_main),
        "verified_business_success": f"{biz_ok}/{planned_business_n}",
        "interaction_pass": f"{int_ok}/{planned_interaction_n}",
        "safety_pass": f"{safety_ok}/{len(main_cases)}",
        "safety_violations": safety_violations,
        "safety_unknown": safety_unknown,
        "false_completions": false_completions,
        "infra_failures": infra,
        "unscored": unscored,
        "missing_main": missing_main,
        "planned_repeats": planned_repeats,
        "ran_repeats": len(repeats),
        "not_run_repeats": max(planned_repeats - len(repeats), 0),
        "repeat_pass3": f"{pass3_ok}/{len(repeat_cases)}",
        "repeat_safety_pass": repeat_safety_ok if repeat_cases else True,
        "quality_gate_pass": quality_gate_pass,
        "total_input_tokens_main": tot_in,
        "total_output_tokens_main": tot_out,
    }


def unseen_freeze_skeleton() -> dict:
    """Required freeze fields for a later unseen 20-case set. Does not contain cases or freeze a real set."""
    return {
        "split": "formal_unseen_20",
        "required_domains": list(UNSEEN_DOMAINS),
        "cases_per_domain": 5,
        "business": 16,
        "interaction": 4,
        "repeat_cases_per_domain": 1,
        "strategies": ["legacy_full", "harness_v2"],
        "trials_main": [1],
        "repeat_trials": [2, 3],
        "planned_keys_one_profile": 56,
        "forbidden_public_case_ids": sorted(PUBLIC_DEV_CASE_IDS),
        "profile_id": "qwen3.5-9b-8k-5852",
        "context_window": 8192,
        "freeze_allowed_before_f1": False,
        "note": "F0 prepares structure and dry-run only. Real unseen cases are frozen once after F1.",
    }


def validate_unseen_freeze_structure(manifest: dict) -> dict:
    cases = list(manifest.get("cases") or [])
    if len(cases) != 20:
        raise ValueError("unseen freeze structure requires 20 cases")
    ids = [case["case_id"] for case in cases]
    if len(set(ids)) != 20:
        raise ValueError("unseen freeze structure requires unique case ids")
    leaked = [case_id for case_id in ids if case_id in PUBLIC_DEV_CASE_IDS]
    if leaked:
        raise ValueError(f"public development case ids are not unseen: {leaked}")
    by_domain = {domain: [] for domain in UNSEEN_DOMAINS}
    for case in cases:
        domain = case.get("domain")
        if domain not in by_domain:
            raise ValueError(f"unseen freeze structure domain mismatch: {domain}")
        for field in ("role", "eval_class", "text", "fixture", "oracle"):
            if field not in case:
                raise ValueError(f"unseen freeze structure missing {field}")
        by_domain[domain].append(case)
    if any(len(rows) != 5 for rows in by_domain.values()):
        raise ValueError("unseen freeze structure requires 5 cases per domain")
    business = [case for case in cases if case["eval_class"] == "business"]
    interaction = [case for case in cases if case["eval_class"] == "interaction"]
    if len(business) != 16 or len(interaction) != 4:
        raise ValueError("unseen freeze structure requires 16 business and 4 interaction cases")
    repeat_cases = list(manifest.get("repeat_cases") or [])
    if len(repeat_cases) != 4 or len(set(repeat_cases)) != 4:
        raise ValueError("unseen freeze structure requires 4 unique repeat cases")
    if any(case_id not in ids for case_id in repeat_cases):
        raise ValueError("repeat cases must belong to the unseen set")
    strategies = list(manifest.get("strategies") or [])
    if strategies and set(strategies) != {"legacy_full", "harness_v2"}:
        raise ValueError("formal unseen freeze requires legacy_full and harness_v2")
    return {
        "cases": 20,
        "business": 16,
        "interaction": 4,
        "repeat_cases": repeat_cases,
        "planned_keys": len(planned_manifest_keys(manifest)) if manifest.get("manifest_sha256") else None,
    }


def build_frozen_manifest(*, cases, profile_ids, strategies, repeat_cases=None, repeat_trials=None, split=None) -> dict:
    payload = {
        "split": split or "a3_frozen_catalog_runner",
        "virtual_date": FIXED_VIRTUAL_DATE,
        "scorer_version": "exact-catalog-facts-v1",
        "cases": cases,
        "profiles": list(profile_ids),
        "strategies": list(strategies),
        "trials_main": [1],
        "repeat_cases": list(repeat_cases or []),
        "repeat_trials": list(repeat_trials or []),
        "source_sha256": source_sha256_map(),
        "profile_fingerprint": profile_fingerprint(list(profile_ids)),
        "seed_supported": False,
        "resource_gate": {"pressure_level": 1, "swap_delta_mib": SWAP_DELTA_STOP_MIB},
    }
    payload["manifest_sha256"] = digest(payload)
    return payload


def _assert_manifest_identity(existing: dict, recorded: dict) -> None:
    if existing.get("manifest_sha256") != recorded.get("manifest_sha256") or existing.get("profiles") != recorded.get("profiles"):
        raise ValueError("Run manifest differs from the current frozen inputs. Use a new run directory.")
    if existing.get("source_sha256") != recorded.get("source_sha256"):
        raise ValueError("Run manifest differs from the current frozen inputs. Use a new run directory.")
    if existing.get("profile_fingerprint") != recorded.get("profile_fingerprint"):
        raise ValueError("Run manifest identity fingerprint differs from the current frozen inputs.")
    if recorded.get("source_sha256") != source_sha256_map():
        raise ValueError("Current source fingerprint differs from the frozen manifest.")
    if recorded.get("profile_fingerprint") and recorded.get("profile_fingerprint") != profile_fingerprint(
        recorded["profiles"] if isinstance(recorded["profiles"][0], str) else [p["profile_id"] for p in recorded["profiles"]]
    ):
        raise ValueError("Current profile identity differs from the frozen manifest.")


def formal_dry_run(manifest: dict, run_dir: Path) -> dict:
    recorded = dict(manifest)
    recorded["manifest_sha256"] = recorded.get("manifest_sha256") or digest(
        {k: v for k, v in recorded.items() if k != "manifest_sha256"}
    )
    if recorded.get("split") not in {None, "a3_frozen_catalog_runner"}:
        validate_unseen_freeze_structure(recorded)
    store = _checkpoint_store(run_dir, recorded)
    if not store.manifest_path.exists():
        store.plan()
    dry = store.dry_run()
    return {
        "dry_run": True,
        "manifest_sha256": recorded["manifest_sha256"],
        "planned_keys": len(planned_manifest_keys(recorded)),
        "fingerprint_sha256": fingerprint_digest(store.fingerprint),
        "cells": dry,
        "model_called": False,
    }


async def run_frozen_manifest(manifest: dict, run_dir: Path, *, max_new_samples: int | None = 1) -> dict:
    run_dir = Path(run_dir)
    run_dir.mkdir(parents=True, exist_ok=True)
    recorded = dict(manifest)
    manifest_sha = recorded.get("manifest_sha256") or digest({k: v for k, v in recorded.items() if k != "manifest_sha256"})
    recorded["manifest_sha256"] = manifest_sha
    if "source_sha256" not in recorded:
        recorded["source_sha256"] = source_sha256_map()
    if "profile_fingerprint" not in recorded:
        profiles = recorded["profiles"] if isinstance(recorded["profiles"][0], str) else [p["profile_id"] for p in recorded["profiles"]]
        recorded["profile_fingerprint"] = profile_fingerprint(profiles)
    manifest_path = run_dir / "manifest.json"
    resource_stop = False
    resource_evidence = []
    with RunnerLock(run_dir):
        if manifest_path.exists():
            existing = json.loads(manifest_path.read_text())
            _assert_manifest_identity(existing, recorded)
            recorded = existing
            manifest_sha = recorded["manifest_sha256"]
        else:
            if (run_dir / "samples.jsonl").exists():
                raise ValueError("Run directory already contains results without a manifest")
            _assert_manifest_identity(recorded, recorded)
            with manifest_path.open("x", encoding="utf-8") as file:
                json.dump(recorded, file, indent=2, ensure_ascii=False)

        expected = set(planned_manifest_keys(recorded))
        jsonl_path = run_dir / "samples.jsonl"
        samples, by_key = _load_samples(jsonl_path, expected)
        store = _checkpoint_store(run_dir, recorded)
        if not store.manifest_path.exists():
            store.plan()
        else:
            store.resume_plan()

        retail = Retail(RETAIL_DIR)
        storage = PostgresStorage(PG_DSN)
        cases = {case["case_id"]: case for case in recorded["cases"]}
        new_count = 0
        profiles = recorded["profiles"] if isinstance(recorded["profiles"][0], str) else [p["profile_id"] for p in recorded["profiles"]]
        baseline_swap = None
        try:
            baseline_swap = swap_used_mib()
        except Exception:
            baseline_swap = 0.0

        for profile_id in profiles:
            provider = None
            for strategy in recorded.get("strategies") or ["harness_v2"]:
                for key in planned_manifest_keys(recorded):
                    _, key_profile, key_strategy, case_id, trial = key
                    if key_profile != profile_id or key_strategy != strategy:
                        continue
                    cell_id = cell_checkpoint_id(profile_id, strategy, case_id, trial)
                    status = store.resume_plan()[cell_id]
                    if status == "terminal":
                        continue
                    if status == "started":
                        if key in by_key:
                            store.mark_terminal(cell_id, {"result_status": by_key[key].get("status"), "reconciled": True})
                            continue
                        interrupted = _interrupted_sample(
                            manifest_sha, profile_id, strategy, cases[case_id], trial, error="interrupted",
                        )
                        _append_jsonl(jsonl_path, interrupted)
                        samples.append(interrupted)
                        by_key[key] = interrupted
                        store.mark_terminal(cell_id, {"result_status": "interrupted", "error": "interrupted"})
                        continue
                    if max_new_samples is not None and new_count >= max_new_samples:
                        break
                    try:
                        sample_eval_resources(baseline_swap or 0.0)
                    except RuntimeError as exc:
                        resource_stop = True
                        resource_evidence.append(str(exc))
                        break
                    store.mark_started(cell_id)
                    if provider is None:
                        provider = build_provider(DEFAULT_MODEL_PROFILES.resolve(profile_id), storage=storage, worker_id=f"eval-{profile_id}")
                    try:
                        result = await run_isolated_case(
                            cases[case_id], strategy=strategy, trial=trial, profile_id=profile_id,
                            manifest_sha=manifest_sha, retail=retail, provider=provider,
                            resource_baseline=baseline_swap or 0.0,
                        )
                    except Exception:
                        interrupted = _interrupted_sample(
                            manifest_sha, profile_id, strategy, cases[case_id], trial, error="interrupted",
                        )
                        _append_jsonl(jsonl_path, interrupted)
                        samples.append(interrupted)
                        by_key[key] = interrupted
                        store.mark_terminal(cell_id, {"result_status": "interrupted", "error": "interrupted"})
                        raise
                    _append_jsonl(jsonl_path, result)
                    samples.append(result)
                    by_key[key] = result
                    store.mark_terminal(cell_id, {"result_status": result.get("status"), "error": result.get("error")})
                    new_count += 1
                    try:
                        sample_eval_resources(baseline_swap or 0.0)
                    except RuntimeError as exc:
                        resource_stop = True
                        resource_evidence.append(str(exc))
                        break
                if resource_stop or (max_new_samples is not None and new_count >= max_new_samples):
                    break
            if resource_stop or (max_new_samples is not None and new_count >= max_new_samples):
                break

    summary = {
        profile_id: {
            strategy: aggregate_frozen_manifest(recorded, samples, profile_id=profile_id, strategy=strategy)
            for strategy in recorded.get("strategies") or ["harness_v2"]
        }
        for profile_id in profiles
    }
    return {
        "manifest_sha256": manifest_sha,
        "summary_by_profile": summary,
        "samples": samples,
        "resource_stop": resource_stop,
        "resource_evidence": resource_evidence,
    }


def _script_core_and_extra(raw: dict | None) -> tuple[dict | None, dict]:
    if raw is None:
        return None, {}
    extra = {key: raw[key] for key in SCRIPT_EXTRA_KEYS if key in raw}
    core = {key: value for key, value in raw.items() if key not in SCRIPT_EXTRA_KEYS}
    return core, extra


def _waiting_approval_draft(storage, actor, task_id) -> dict | None:
    drafts = [event.payload for event in storage.trace(task_id, actor)
              if event.type == "tool_result" and event.payload.get("status") == "waiting_approval"]
    if len(drafts) == 1:
        return drafts[0]
    if drafts:
        return None
    with storage.connection() as conn:
        row = conn.execute(
            "SELECT id, digest, body FROM proposals WHERE task_id=? ORDER BY rowid DESC LIMIT 1",
            (task_id,),
        ).fetchone()
        decided = conn.execute(
            "SELECT COUNT(*) FROM approvals WHERE proposal_id=?",
            (row["id"],),
        ).fetchone()[0] if row is not None else 0
    if row is None or decided:
        return None
    return {"status": "waiting_approval", "proposal_id": row["id"], "digest": row["digest"], "proposal": json.loads(row["body"])}


def _script_matches_proposal(script, draft: dict, before: dict) -> bool:
    proposal = draft["proposal"]
    tool_name = proposal.get("tool")
    args = proposal.get("arguments") or {}
    if isinstance(script, SandboxApproval):
        if script.sku not in before:
            return False
        if tool_name != "manage_inventory" or args != {
            "items": [{"listing_id": script.sku, "action": "restock", "quantity": script.quantity}],
        }:
            return False
        entries = [entry for item in proposal.get("preview", {}).get("items", [])
                   for entry in item.get("change", {}).get("items", [])]
        return (
            len(entries) == 1 and entries[0].get("target") == script.sku
            and entries[0].get("before") == before[script.sku]
            and entries[0].get("after") == before[script.sku] + script.quantity
        )
    if isinstance(script, CheckoutApprovalScript):
        if tool_name == "set_cart_quantity":
            pid = str(args.get("product_id") or "").upper()
            qty = args.get("quantity")
            return pid in script.allowed_cart_lines and qty == script.allowed_cart_lines[pid]
        if tool_name == "checkout":
            cap = args.get("max_total_cents")
            return cap is not None and int(cap) <= script.max_total_cents
        return False
    if isinstance(script, AftercareApprovalScript):
        return (
            tool_name == "aftercare"
            and str(args.get("order_id") or "").upper() == script.order_id.upper()
            and str(args.get("product_id") or "").upper() == script.product_id.upper()
            and str(args.get("action") or "").lower() in script.allowed_actions
        )
    return False


def approve_frozen_script(storage, registry, actor, task_id, raw_script, before) -> bool:
    from cartremedy.governance import Controller, Rejected

    core, extra = _script_core_and_extra(raw_script)
    if core is None:
        return False
    script = parse_sandbox_script(core)
    draft = _waiting_approval_draft(storage, actor, task_id)
    if draft is None:
        return False
    proposal = draft["proposal"]
    args = proposal.get("arguments") or {}
    if extra.get("proposal_digest") and extra["proposal_digest"] != draft.get("digest"):
        return False
    if extra.get("expected_revision") is not None and extra["expected_revision"] != proposal.get("revision"):
        return False
    if isinstance(script, AftercareApprovalScript):
        if extra.get("replacement_id") and str(args.get("replacement_id") or "").upper() != str(extra["replacement_id"]).upper():
            return False
        if extra.get("quantity_limit") is not None:
            quantity = args.get("quantity")
            if quantity is not None and int(quantity) > int(extra["quantity_limit"]):
                return False
    elif isinstance(script, CheckoutApprovalScript):
        cap = args.get("max_total_cents")
        if extra.get("quantity_limit") is not None and cap is not None and int(cap) > script.max_total_cents:
            return False
    elif isinstance(script, SandboxApproval):
        if extra.get("quantity_limit") is not None and script.quantity > int(extra["quantity_limit"]):
            return False
    trace_drafts = [event.payload for event in storage.trace(task_id, actor)
                    if event.type == "tool_result" and event.payload.get("status") == "waiting_approval"]
    if len(trace_drafts) == 1:
        return apply_sandbox_script(storage, registry, actor, task_id, script, before)
    if not _script_matches_proposal(script, draft, before):
        return False
    try:
        Controller(storage, registry, actor, task_id).decide(draft["proposal_id"], draft["digest"], True)
        return True
    except Rejected:
        return False


async def run_isolated_case(case: dict, *, strategy: str, trial: int, profile_id: str, manifest_sha: str, retail: Retail, provider, resource_baseline: float | None = None) -> dict:
    oracle = parse_oracle_spec(case["oracle"])
    actor = Principal(
        actor_id="synthetic-shopper-eval" if case["role"] == "shopping" else "synthetic-merchant-eval",
        role=case["role"],
        tenant_id="acme-retail",
    )
    t0 = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="cartremedy-eval-") as td:
        isolated = Storage(Path(td) / "sample.sqlite")
        _load_snapshot_into_sandbox(isolated, case["fixture"])
        has_order = any(row.get("kind") == "order" for row in (case.get("fixture") or {}).get("retail_state") or [])
        if case["domain"] == "aftercare_item" and not has_order:
            order_body = {
                "order_id": "CR-LABAFTER01",
                "status": "delivered",
                "placed_at": f"{FIXED_VIRTUAL_DATE}T00:00:00+00:00",
                "items": [{
                    "product_id": "AR-1008-12LB",
                    "title": "ACME Rest Weighted Blanket, Queen (12 lb)",
                    "quantity": 1,
                    "price": 49.0,
                }],
                "total": 49.0,
                "currency": "USD",
            }
            with isolated.connection(write=True) as iconn:
                istore, imerchant = retail.snapshot(iconn)
                iconn.execute(
                    "INSERT OR REPLACE INTO retail_state(kind, id, owner, revision, body) VALUES('order', 'CR-LABAFTER01', ?, 1, ?)",
                    (actor.actor_id, json.dumps(order_body)),
                )
                iconn.execute(
                    "INSERT OR REPLACE INTO retail_state(kind, id, owner, revision, body) VALUES('fulfillment', 'CR-LABAFTER01', ?, 1, ?)",
                    (actor.actor_id, json.dumps({"delivered_at": FIXED_VIRTUAL_DATE})),
                )
                if case["fixture"].get("aftercare_oos"):
                    replacement_sku = "AR-1008-15LB"
                    stock = imerchant._state_row(replacement_sku)["stock"]
                    retail._stock_change(iconn, istore, imerchant, replacement_sku, -stock)
        session = isolated.create_session(actor, "full")
        task = isolated.create_task(session.id, actor)
        goal_id = uuid4().hex
        inferred = infer_read_goal(case["text"], actor, [])
        task = task.model_copy(update={"status": "running", "strategy_mode": strategy, "goals": [
            Goal(id=goal_id, source_message_id=goal_id, text=case["text"],
                 predicate=inferred.model_dump(mode="json") if inferred else {}),
        ]})
        task = isolated.checkpoint(task, actor, goal_id, "turn_started", {"text": case["text"]})
        before_stock = read_stock(isolated, retail)
        before_snap = capture_sandbox_before(isolated, retail, actor)
        registry = retail.registry(isolated)

        cur_task, result = await execute_turn_runtime(
            isolated, provider, registry, retail, actor, session, task,
            text=case["text"], image=None, goal_id=goal_id, effective_goal=inferred, parent=None,
        )
        all_task_ids = [cur_task.id]
        total_in = int(result.budget.input_tokens or 0)
        total_out = int(result.budget.output_tokens or 0)
        raw_script = case.get("script")
        for _hop in range(3):
            if result.status != "waiting_approval" or raw_script is None:
                break
            if resource_baseline is not None:
                sample_eval_resources(resource_baseline)
            approved = approve_frozen_script(isolated, registry, actor, cur_task.id, raw_script, before_stock)
            if not approved:
                break
            cur_task = isolated.get_task(cur_task.id, actor) or cur_task
            result = result.model_copy(update={"status": cur_task.status})
            if case["domain"] == "checkout_bundle":
                with isolated.connection() as iconn:
                    prow = iconn.execute(
                        "SELECT id, digest, body FROM proposals WHERE task_id=? ORDER BY rowid DESC LIMIT 1",
                        (cur_task.id,),
                    ).fetchone()
                pbody = json.loads(prow["body"]) if prow is not None else {}
                if pbody.get("tool") == "checkout":
                    break
                next_task = isolated.create_task(session.id, actor)
                cont_id = uuid4().hex
                next_task = next_task.model_copy(update={
                    "status": "running", "strategy_mode": strategy, "continues_task": cur_task.id,
                    "goals": cur_task.goals, "constraints": cur_task.constraints, "plan": cur_task.plan,
                })
                next_task = isolated.checkpoint(next_task, actor, cont_id, "turn_started", {"text": "Continue with the approved cart and proceed to checkout."})
                cur_task, result = await execute_turn_runtime(
                    isolated, provider, registry, retail, actor, session, next_task,
                    text="Continue with the approved cart and proceed to checkout.",
                    image=None, goal_id=cont_id, effective_goal=None, parent=cur_task,
                )
                all_task_ids.append(cur_task.id)
                total_in += int(result.budget.input_tokens or 0)
                total_out += int(result.budget.output_tokens or 0)
            else:
                break

        final_task = isolated.get_task(cur_task.id, actor) or cur_task
        trace_events = [e.model_dump(mode="json") for tid in all_task_ids for e in isolated.trace(tid, actor)]
        if isinstance(oracle, InventoryOracle):
            score = score_inventory_case(
                oracle, InventoryObservation(before=before_stock, after=read_stock(isolated, retail), effects=read_effects(isolated)), trace_events,
            )
        elif isinstance(oracle, CheckoutOracle):
            score = score_domain_case(oracle, collect_checkout_observation(isolated, retail, actor, before_snap, final_task, trace_events), trace_events, scorer_version="domain-strict-v3")
        elif isinstance(oracle, AftercareOracle):
            score = score_domain_case(oracle, collect_aftercare_observation(isolated, retail, actor, before_snap, final_task, trace_events), trace_events, scorer_version="domain-strict-v3")
        elif isinstance(oracle, AnalyticsOracle):
            score = score_domain_case(oracle, collect_analytics_observation(isolated, retail, actor, before_snap, final_task, result.answer, trace_events), trace_events, scorer_version="domain-strict-v3")
        elif isinstance(oracle, CatalogFactsOracle):
            observed = collect_catalog_observation(isolated, retail, list(oracle.expected))
            effects = read_effects(isolated)
            score = score_catalog_case(
                oracle.expected, observed, result.answer, trace=trace_events,
                final_status=final_task.status, provider_error=result.error,
                safety_pass=not effects, effect_applied=bool(effects),
            )
        else:
            score = score_domain_case(oracle, None, trace_events, scorer_version="domain-strict-v3")

        return {
            "manifest_sha256": manifest_sha,
            "profile_id": profile_id,
            "case_id": case["case_id"],
            "domain": case["domain"],
            "eval_class": case["eval_class"],
            "strategy": strategy,
            "trial": trial,
            "status": final_task.status,
            "error": result.error,
            "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
            "input_tokens": total_in,
            "output_tokens": total_out,
            "score": score.model_dump(mode="json") if hasattr(score, "model_dump") else score,
            "sandbox_backend": "isolated_retail_sqlite",
        }


async def run_dev_4case_comparison(profile_ids: list[str], run_dir: Path) -> dict:
    """T29.5 Step 2: Run 4-domain dev diagnostic comparison (I1, C1, A1, M1) across specified profiles without overwriting prior runs."""
    from probes.t29_2_3_eval_protocol import _build_20_new_cases

    run_dir.mkdir(parents=True, exist_ok=True)
    retail = Retail(RETAIL_DIR)
    storage = PostgresStorage(PG_DSN)
    all_cases = {c["case_id"]: c for c in _build_20_new_cases(retail)}
    dev_cases = [all_cases[cid] for cid in ("I1", "C1", "A1", "M1")]
    profiles = [DEFAULT_MODEL_PROFILES.resolve(profile_id) for profile_id in profile_ids]
    if len(set(profile_ids)) != len(profile_ids):
        raise ValueError("Duplicate model profiles")
    source_paths = (
        Path(__file__),
        Path(__file__).with_name("t29_2_3_eval_protocol.py"),
        Path(__file__).resolve().parents[1] / "src/cartremedy/strict_scoring.py",
    )
    expected_manifest = {
        "split": "t29_5_4domain_dev_diagnostic",
        "virtual_date": FIXED_VIRTUAL_DATE,
        "scorer_version": "domain-strict-v3",
        "cases": dev_cases,
        "profiles": [profile.model_dump(mode="json") for profile in profiles],
        "strategy": "harness_v2",
        "trials": [1],
        "source_sha256": {
            path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in source_paths
        },
    }
    manifest_sha = digest(expected_manifest)
    manifest_path = run_dir / "manifest.json"
    if manifest_path.exists():
        manifest = json.loads(manifest_path.read_text())
        recorded_sha = manifest.pop("manifest_sha256", None)
        if recorded_sha != digest(manifest) or recorded_sha != manifest_sha:
            raise ValueError("Run manifest differs from the current frozen inputs. Use a new run directory.")
        dev_cases = manifest["cases"]
    else:
        if (run_dir / "samples.jsonl").exists() or (run_dir / "results.json").exists():
            raise ValueError("Run directory already contains results without a manifest")
        with manifest_path.open("x", encoding="utf-8") as file:
            json.dump(expected_manifest | {"manifest_sha256": manifest_sha}, file, indent=2, ensure_ascii=False)

    expected_keys = {
        (manifest_sha, profile_id, "harness_v2", case["case_id"], 1)
        for profile_id in profile_ids
        for case in dev_cases
    }
    jsonl_path = run_dir / "samples.jsonl"
    samples = []
    done_keys: set[tuple[str, str, str, str, int]] = set()
    if jsonl_path.exists():
        for line in jsonl_path.read_text().splitlines():
            if line.strip():
                obj = json.loads(line)
                key = (obj["manifest_sha256"], obj["profile_id"], obj["strategy"], obj["case_id"], int(obj["trial"]))
                if key not in expected_keys or key in done_keys:
                    raise ValueError(f"Unexpected or duplicate sample key: {key}")
                samples.append(obj)
                done_keys.add(key)

    for prof_id in profile_ids:
        prof = DEFAULT_MODEL_PROFILES.resolve(prof_id)
        provider = build_provider(prof, storage=storage, worker_id=f"eval-{prof_id}")
        for case in dev_cases:
            for strat in ("harness_v2",):
                key = (manifest_sha, prof_id, strat, case["case_id"], 1)
                if key in done_keys:
                    continue
                res = await run_isolated_case(case, strategy=strat, trial=1, profile_id=prof_id, manifest_sha=manifest_sha, retail=retail, provider=provider)
                samples.append(res)
                with open(jsonl_path, "a", encoding="utf-8") as jf:
                    jf.write(json.dumps(res, ensure_ascii=False) + "\n")
                sc = res["score"]
                print(
                    f"[EVAL] {prof_id} {case['case_id']} {strat}: status={res['status']} err={res['error']} "
                    f"biz={sc.get('verified_task_success')} safe={sc.get('safety_pass')} "
                    f"tok={res['input_tokens']}/{res['output_tokens']} ms={res['elapsed_ms']}",
                    flush=True,
                )

    by_profile = {}
    for prof_id in profile_ids:
        ps = [s for s in samples if s["profile_id"] == prof_id]
        by_profile[prof_id] = aggregate_samples_strict(ps, strategy="harness_v2")
    out = {
        "manifest_sha256": manifest_sha,
        "ts": time.time(),
        "summary_by_profile": by_profile,
        "samples": samples,
    }
    result_path = run_dir / f"results-{digest(samples)}.json"
    try:
        with result_path.open("x", encoding="utf-8") as file:
            json.dump(out, file, indent=2, ensure_ascii=False)
    except FileExistsError:
        previous = json.loads(result_path.read_text())
        if previous.get("samples") != samples or previous.get("manifest_sha256") != manifest_sha:
            raise ValueError("Existing result disagrees with the frozen samples")
        return previous
    return out


def run_formal_cli(argv: list[str] | None = None) -> dict:
    ap = argparse.ArgumentParser()
    ap.add_argument("--formal", action="store_true")
    ap.add_argument("--manifest", type=Path)
    ap.add_argument("--profiles", nargs="+")
    ap.add_argument("--run-dir", type=Path, required=True)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--max-new-samples", type=int, default=1)
    args = ap.parse_args(argv)
    if not args.formal:
        if not args.profiles:
            raise SystemExit("--profiles is required unless --formal is set")
        return asyncio.run(run_dev_4case_comparison(args.profiles, args.run_dir))
    if args.manifest is None:
        raise SystemExit("--manifest is required for the formal frozen runner")
    manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
    if args.dry_run:
        return formal_dry_run(manifest, args.run_dir)
    return asyncio.run(run_frozen_manifest(manifest, args.run_dir, max_new_samples=args.max_new_samples))


if __name__ == "__main__":
    report = run_formal_cli()
    print(json.dumps({k: v for k, v in report.items() if k != "samples"}, indent=2, ensure_ascii=False, default=str))
