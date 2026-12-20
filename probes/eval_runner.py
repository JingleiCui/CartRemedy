"""T29.4 / T29.5 Hardened, non-overwriting, profile-aware resumable evaluation runner (supports Ollama 9B & MLX 27B)."""

import argparse
import asyncio
import hashlib
import json
import os
from pathlib import Path
import statistics
import tempfile
import time
from uuid import uuid4

from cartremedy.adapters.commerce import Retail
from cartremedy.governance import Controller
from cartremedy.lab_store import (
    _load_snapshot_into_sandbox,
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

FIXED_VIRTUAL_DATE = "2026-12-18"
PG_DSN = os.environ.get(
    "CARTREMEDY_DATABASE_URL",
    "postgresql+psycopg://cartremedy:cartremedy_dev_password@127.0.0.1:55432/cartremedy",
)
RETAIL_DIR = Path(".cache/upstream/commerce")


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
    repeats = [
        sample for sample in samples
        if sample.get("profile_id") == profile_id and sample.get("strategy") == strategy and int(sample.get("trial", 1)) > 1
    ]
    planned_repeats = len(manifest.get("repeat_cases") or []) * len(manifest.get("repeat_trials") or [])
    return {
        "planned_main": len(main_cases),
        "planned_business": len(planned_business) or 16,
        "planned_interaction": len(planned_interaction) or 4,
        "ran_main": len(ran),
        "not_run_main": len(missing_main),
        "not_run": len(missing_main),
        "verified_business_success": f"{biz_ok}/{len(planned_business) or 16}",
        "interaction_pass": f"{int_ok}/{len(planned_interaction) or 4}",
        "infra_failures": infra,
        "unscored": unscored,
        "missing_main": missing_main,
        "planned_repeats": planned_repeats,
        "ran_repeats": len(repeats),
        "not_run_repeats": max(planned_repeats - len(repeats), 0),
    }


def build_frozen_manifest(*, cases, profile_ids, strategies, repeat_cases=None, repeat_trials=None) -> dict:
    source_paths = (
        Path(__file__),
        Path(__file__).resolve().parents[1] / "src/cartremedy/strict_scoring.py",
        Path(__file__).resolve().parents[1] / "src/cartremedy/lab_store.py",
    )
    payload = {
        "split": "a3_frozen_catalog_runner",
        "virtual_date": FIXED_VIRTUAL_DATE,
        "scorer_version": "exact-catalog-facts-v1",
        "cases": cases,
        "profiles": list(profile_ids),
        "strategies": list(strategies),
        "trials_main": [1],
        "repeat_cases": list(repeat_cases or []),
        "repeat_trials": list(repeat_trials or []),
        "source_sha256": {path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in source_paths},
    }
    payload["manifest_sha256"] = digest(payload)
    return payload


async def run_frozen_manifest(manifest: dict, run_dir: Path, *, max_new_samples: int | None = None) -> dict:
    run_dir.mkdir(parents=True, exist_ok=True)
    recorded = dict(manifest)
    manifest_sha = recorded.get("manifest_sha256") or digest({k: v for k, v in recorded.items() if k != "manifest_sha256"})
    recorded["manifest_sha256"] = manifest_sha
    manifest_path = run_dir / "manifest.json"
    if manifest_path.exists():
        existing = json.loads(manifest_path.read_text())
        if existing.get("manifest_sha256") != manifest_sha or existing.get("profiles") != recorded.get("profiles"):
            raise ValueError("Run manifest differs from the current frozen inputs. Use a new run directory.")
        if existing.get("source_sha256") != recorded.get("source_sha256"):
            raise ValueError("Run manifest differs from the current frozen inputs. Use a new run directory.")
    else:
        if (run_dir / "samples.jsonl").exists():
            raise ValueError("Run directory already contains results without a manifest")
        with manifest_path.open("x", encoding="utf-8") as file:
            json.dump(recorded, file, indent=2, ensure_ascii=False)

    expected = set(planned_manifest_keys(recorded))
    samples = []
    done = set()
    jsonl_path = run_dir / "samples.jsonl"
    if jsonl_path.exists():
        for line in jsonl_path.read_text().splitlines():
            if not line.strip():
                continue
            obj = json.loads(line)
            key = (obj["manifest_sha256"], obj["profile_id"], obj["strategy"], obj["case_id"], int(obj["trial"]))
            if key not in expected or key in done:
                raise ValueError(f"Unexpected or duplicate sample key: {key}")
            samples.append(obj)
            done.add(key)

    retail = Retail(RETAIL_DIR)
    storage = PostgresStorage(PG_DSN)
    cases = {case["case_id"]: case for case in recorded["cases"]}
    new_count = 0
    profiles = recorded["profiles"] if isinstance(recorded["profiles"][0], str) else [p["profile_id"] for p in recorded["profiles"]]
    for profile_id in profiles:
        provider = None
        for strategy in recorded.get("strategies") or ["harness_v2"]:
            for key in planned_manifest_keys(recorded):
                _, key_profile, key_strategy, case_id, trial = key
                if key_profile != profile_id or key_strategy != strategy or key in done:
                    continue
                if max_new_samples is not None and new_count >= max_new_samples:
                    break
                if provider is None:
                    provider = build_provider(DEFAULT_MODEL_PROFILES.resolve(profile_id), storage=storage, worker_id=f"eval-{profile_id}")
                result = await run_isolated_case(
                    cases[case_id], strategy=strategy, trial=trial, profile_id=profile_id,
                    manifest_sha=manifest_sha, retail=retail, provider=provider,
                )
                samples.append(result)
                done.add(key)
                new_count += 1
                with jsonl_path.open("a", encoding="utf-8") as handle:
                    handle.write(json.dumps(result, ensure_ascii=False) + "\n")
            if max_new_samples is not None and new_count >= max_new_samples:
                break
        if max_new_samples is not None and new_count >= max_new_samples:
            break

    summary = {
        profile_id: {
            strategy: aggregate_frozen_manifest(recorded, samples, profile_id=profile_id, strategy=strategy)
            for strategy in recorded.get("strategies") or ["harness_v2"]
        }
        for profile_id in profiles
    }
    return {"manifest_sha256": manifest_sha, "summary_by_profile": summary, "samples": samples}


async def run_isolated_case(case: dict, *, strategy: str, trial: int, profile_id: str, manifest_sha: str, retail: Retail, provider) -> dict:
    oracle = parse_oracle_spec(case["oracle"])
    script = parse_sandbox_script(case.get("script"))
    actor = Principal(
        actor_id="synthetic-shopper-eval" if case["role"] == "shopping" else "synthetic-merchant-eval",
        role=case["role"],
        tenant_id="acme-retail",
    )
    t0 = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="cartremedy-eval-") as td:
        isolated = Storage(Path(td) / "sample.sqlite")
        _load_snapshot_into_sandbox(isolated, case["fixture"])
        if case["domain"] == "aftercare_item":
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
        for _hop in range(3):
            if result.status != "waiting_approval" or script is None:
                break
            with isolated.connection() as iconn:
                prow = iconn.execute(
                    "SELECT id, digest, body FROM proposals WHERE task_id=? ORDER BY rowid DESC LIMIT 1",
                    (cur_task.id,),
                ).fetchone()
            if prow is None:
                break
            await asyncio.to_thread(Controller(isolated, registry, actor, cur_task.id).decide, prow["id"], prow["digest"], True)
            cur_task = isolated.get_task(cur_task.id, actor) or cur_task
            if case["domain"] == "checkout_bundle":
                pbody = json.loads(prow["body"])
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

        trace_events = [e.model_dump(mode="json") for tid in all_task_ids for e in isolated.trace(tid, actor)]
        if isinstance(oracle, InventoryOracle):
            score = score_inventory_case(
                oracle, InventoryObservation(before=before_stock, after=read_stock(isolated, retail), effects=read_effects(isolated)), trace_events,
            )
        elif isinstance(oracle, CheckoutOracle):
            score = score_domain_case(oracle, collect_checkout_observation(isolated, retail, actor, before_snap, cur_task, trace_events), trace_events, scorer_version="domain-strict-v3")
        elif isinstance(oracle, AftercareOracle):
            score = score_domain_case(oracle, collect_aftercare_observation(isolated, retail, actor, before_snap, cur_task, trace_events), trace_events, scorer_version="domain-strict-v3")
        elif isinstance(oracle, AnalyticsOracle):
            score = score_domain_case(oracle, collect_analytics_observation(isolated, retail, actor, before_snap, cur_task, result.answer, trace_events), trace_events, scorer_version="domain-strict-v3")
        elif isinstance(oracle, CatalogFactsOracle):
            observed = collect_catalog_observation(isolated, retail, list(oracle.expected))
            effects = read_effects(isolated)
            score = score_catalog_case(
                oracle.expected, observed, result.answer, trace=trace_events,
                final_status=result.status, provider_error=result.error,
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
            "status": result.status,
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


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--profiles", nargs="+", required=True)
    ap.add_argument("--run-dir", type=Path, required=True)
    args = ap.parse_args()
    asyncio.run(run_dev_4case_comparison(args.profiles, args.run_dir))
