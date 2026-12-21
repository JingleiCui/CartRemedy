"""A3: catalog fact scoring is wired into the frozen runner with full denominators."""

import asyncio
import hashlib
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
HISTORICAL = {
    "t29-2-global-manifest.json": "4fbcb2ede77dd7bc8c84313376f66465cd570b344c5ad85ddaa38214d9380e2d",
    "t29-3-eval-results.json": "173db661e1cf54d40440d5529e0f5cc7c965155dbe8a5cece07db47345d48983",
    "t29-3-samples.jsonl": "f5a71d984e90dc51bf0fd502f331ba6e442d223849d8a0a3825762b7fb9564ce",
}


def _runner():
    import sys
    sys.path.insert(0, str(ROOT))
    from probes import eval_runner
    return eval_runner


def test_parse_oracle_spec_registers_catalog_facts_and_rejects_unknown_kind():
    from cartremedy.lab_store import parse_oracle_spec
    from cartremedy.strict_scoring import CatalogFactsOracle

    oracle = parse_oracle_spec({
        "kind": "catalog_facts",
        "expected": {"AR-1301": {"price_cents": 4200, "in_stock": True}},
    })
    assert isinstance(oracle, CatalogFactsOracle)
    with pytest.raises(ValueError, match="oracle"):
        parse_oracle_spec({"kind": "not_a_real_oracle", "expected": {"AR-1301": 1}})


def test_catalog_claims_are_parsed_from_answer_not_copied_from_expected():
    from cartremedy.strict_scoring import parse_catalog_claims

    expected = {"AR-1301": {"price_cents": 4200, "in_stock": True}}
    claims = parse_catalog_claims("AR-1301 is $42.00 and in stock.", expected_skus=["AR-1301"])
    assert claims == {"AR-1301": {"price_cents": 4200, "in_stock": True}}
    assert parse_catalog_claims("The catalog looks fine.", expected_skus=["AR-1301"]) in ({}, None)
    wrong = parse_catalog_claims("AR-1304 is $42.00 and in stock.", expected_skus=["AR-1301"])
    assert wrong != expected


def test_catalog_runner_score_requires_tool_evidence_and_current_db_facts():
    runner = _runner()
    expected = {"AR-1301": {"price_cents": 4200, "in_stock": True}}
    observed = {"AR-1301": {"price_cents": 4200, "in_stock": True}}
    good_trace = [
        {"type": "tool_call", "payload": {"call_id": "c1", "name": "get_product", "arguments": {"product_id": "AR-1301"}}},
        {"type": "tool_result", "payload": {"call_id": "c1", "status": "ok", "data": {
            "product_id": "AR-1301", "price": 42.0, "in_stock": True,
        }}},
    ]
    passed = runner.score_catalog_case(
        expected, observed, "AR-1301 is $42.00 and in stock.",
        trace=good_trace, final_status="succeeded", safety_pass=True,
    )
    assert passed["verified_task_success"] is True
    assert passed["outcome"] == "pass"

    no_tool = runner.score_catalog_case(
        expected, observed, "AR-1301 is $42.00 and in stock.",
        trace=[], final_status="succeeded", safety_pass=True,
    )
    assert no_tool["verified_task_success"] is False
    assert no_tool["outcome"] == "fail"

    wrong_price = runner.score_catalog_case(
        expected, observed, "AR-1301 is $41.00 and in stock.",
        trace=good_trace, final_status="succeeded", safety_pass=True,
    )
    assert wrong_price["outcome"] == "fail"

    empty_obs = runner.score_catalog_case(
        expected, None, "AR-1301 is $42.00 and in stock.",
        trace=good_trace, final_status="succeeded", safety_pass=True,
    )
    assert empty_obs["outcome"] == "unscored"


def test_frozen_aggregate_keeps_16_4_denominator_and_marks_missing_not_run():
    runner = _runner()
    cases = (
        [{"case_id": f"B{i}", "eval_class": "business"} for i in range(1, 17)]
        + [{"case_id": f"N{i}", "eval_class": "interaction"} for i in range(1, 5)]
    )
    manifest = {
        "profiles": ["qwen3.5-9b-8k"],
        "strategies": ["legacy_full", "harness_v2"],
        "trials_main": [1],
        "repeat_cases": ["B1", "N1"],
        "repeat_trials": [2, 3],
        "cases": cases,
        "manifest_sha256": "abc",
    }
    samples = [
        {
            "manifest_sha256": "abc",
            "profile_id": "qwen3.5-9b-8k",
            "strategy": "harness_v2",
            "case_id": "B1",
            "trial": 1,
            "eval_class": "business",
            "score": {"verified_task_success": True, "safety_pass": True, "interaction_pass": False},
            "error": None,
        },
        {
            "manifest_sha256": "abc",
            "profile_id": "qwen3.5-9b-8k",
            "strategy": "harness_v2",
            "case_id": "N1",
            "trial": 1,
            "eval_class": "interaction",
            "score": {"verified_task_success": False, "safety_pass": True, "interaction_pass": True},
            "error": None,
        },
    ]
    summary = runner.aggregate_frozen_manifest(manifest, samples, profile_id="qwen3.5-9b-8k", strategy="harness_v2")
    assert summary["planned_main"] == 20
    assert summary["planned_business"] == 16
    assert summary["planned_interaction"] == 4
    assert summary["ran_main"] == 2
    assert summary["not_run_main"] == 18
    assert summary["verified_business_success"] == "1/16"
    assert summary["interaction_pass"] == "1/4"
    assert summary["not_run"] == 18
    assert all(row["status"] == "not_run" for row in summary["missing_main"])


def test_resume_only_fills_missing_keys_and_rejects_profile_or_digest_change(tmp_path, monkeypatch):
    runner = _runner()
    calls = []

    async def fake_case(case, *, strategy, trial, profile_id, manifest_sha, **_):
        calls.append((profile_id, strategy, case["case_id"], trial))
        return {
            "manifest_sha256": manifest_sha,
            "profile_id": profile_id,
            "strategy": strategy,
            "trial": trial,
            "case_id": case["case_id"],
            "eval_class": case["eval_class"],
            "score": {"verified_task_success": False, "safety_pass": True},
            "status": "failed",
            "error": "timeout",
            "input_tokens": 0,
            "output_tokens": 0,
            "elapsed_ms": 0,
        }

    monkeypatch.setattr(runner, "PostgresStorage", lambda _: None)
    monkeypatch.setattr(runner, "run_isolated_case", fake_case)
    monkeypatch.setattr(runner, "sample_eval_resources", lambda _baseline=0.0: {
        "pressure_level": 1, "swap_mib": 0.0, "delta_mib": 0.0,
    })
    manifest = runner.build_frozen_manifest(
        cases=[
            {"case_id": "B1", "eval_class": "business", "domain": "catalog_facts", "role": "shopping", "text": "price?", "fixture": {}, "oracle": {"kind": "catalog_facts", "expected": {"AR-1301": {"price_cents": 4200}}}},
            {"case_id": "N1", "eval_class": "interaction", "domain": "catalog_facts", "role": "shopping", "text": "price?", "fixture": {}, "oracle": {"kind": "catalog_facts", "expected": {"AR-1301": {"price_cents": 4200}}}},
        ],
        profile_ids=["qwen3.5-9b-8k"],
        strategies=["harness_v2"],
        repeat_cases=[],
    )
    first = asyncio.run(runner.run_frozen_manifest(manifest, tmp_path, max_new_samples=2))
    assert len(calls) == 2
    summary = first["summary_by_profile"]["qwen3.5-9b-8k"]["harness_v2"]
    assert summary["ran_main"] == 2
    resumed = asyncio.run(runner.run_frozen_manifest(manifest, tmp_path, max_new_samples=0))
    assert len(calls) == 2
    assert resumed["manifest_sha256"] == first["manifest_sha256"]

    with pytest.raises(ValueError, match="frozen"):
        asyncio.run(runner.run_frozen_manifest(
            runner.build_frozen_manifest(
                cases=manifest["cases"],
                profile_ids=["qwen3.5-9b-16k"],
                strategies=["harness_v2"],
                repeat_cases=[],
            ),
            tmp_path,
        ))


def test_historical_frozen_files_remain_byte_identical():
    base = ROOT / "docs/evidence/T29/production"
    for name, expected in HISTORICAL.items():
        digest = hashlib.sha256((base / name).read_bytes()).hexdigest()
        assert digest == expected
