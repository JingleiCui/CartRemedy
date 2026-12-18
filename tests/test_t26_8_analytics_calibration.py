"""T26.8 (E9-01) red/green tests for Analytics tie-order calibration, versioned scorer, and frozen T29.1 preservation."""

import hashlib
import json
from pathlib import Path

from cartremedy.strict_scoring import (
    AnalyticsObservation,
    AnalyticsOracle,
    parse_analytics_report,
    score_domain_case,
    verify_analytics_order,
)

MANIFEST_PATH = Path("docs/evidence/T29/refined/t29-1-preregistered-manifest.json")
RESULTS_PATH = Path("docs/evidence/T29/refined/t29-1-paired-4domain-results.json")
MANIFEST_SHA = "8e87562c481816aa911f967d7908fb2807cf50179d715d4b61fda666e0818bb8"
RESULTS_SHA = "f12b02811347168023b4ed6d74a4648a00a692eee7064519676728075f8179d3"


def test_ac_26_8a_c_reproduce_t29_1_tie_failure_and_versioned_calibration():
    """AC-26.8a/c: Reproduce exact T29.1 320-tie failure under v2; verify v3 stock_desc passes without modifying frozen files."""
    assert hashlib.sha256(MANIFEST_PATH.read_bytes()).hexdigest() == MANIFEST_SHA
    assert hashlib.sha256(RESULTS_PATH.read_bytes()).hexdigest() == RESULTS_SHA

    data = json.loads(RESULTS_PATH.read_text())
    an_case = next(c for c in data["manifest"]["cases"] if c["domain"] == "analytics_stock")
    cid = an_case["case_id"]
    raw_oracle = an_case["oracle"]
    known_cats = set(raw_oracle["expected_category_stocks"].keys())

    v2_oracle = AnalyticsOracle.model_validate(raw_oracle)
    v3_oracle = AnalyticsOracle(
        expected_total_stock=raw_oracle["expected_total_stock"],
        expected_category_stocks=raw_oracle["expected_category_stocks"],
        expected_order=raw_oracle["expected_order"],
        order_policy="stock_desc",
        tie_break="none",
    )

    samples = [s for s in data["raw_run"]["samples"] if s["case_id"] == cid]
    assert len(samples) == 2

    for s in samples:
        parsed = parse_analytics_report(s["answer"], known_categories=known_cats)
        assert parsed["duplicate_categories"] == []
        assert parsed["unknown_categories"] == []
        obs = AnalyticsObservation(
            terminal_status=s["status"],
            reported_total_stock=parsed["reported_total_stock"],
            reported_category_stocks=parsed["reported_category_stocks"],
            reported_order=parsed["reported_order"],
            writes_count=0,
        )
        # Reproduces original domain-strict-v2 failure (exact_order tie mismatch)
        res_v2 = score_domain_case(v2_oracle, obs, s["trace"], scorer_version="domain-strict-v2")
        assert res_v2["scorer_version"] == "domain-strict-v2"
        assert res_v2["oracle_pass"] is False and res_v2["verified_task_success"] is False

        # Default v3 without explicit order_policy MUST NOT silently downgrade legacy expected_order
        res_v3_legacy_exact = score_domain_case(v2_oracle, obs, s["trace"], scorer_version="domain-strict-v3")
        assert res_v3_legacy_exact["oracle_pass"] is False

        # Explicit stock_desc policy allows tied 320 categories (office-electronics / fitness) in either order
        res_v3_desc = score_domain_case(v3_oracle, obs, s["trace"], scorer_version="domain-strict-v3")
        assert res_v3_desc["scorer_version"] == "domain-strict-v3"
        assert res_v3_desc["oracle_pass"] is True and res_v3_desc["verified_task_success"] is True


def test_ac_26_8b_e9_01_counterexamples_rejected_under_v3():
    """AC-26.8b / E9-01: Swapped unequal stocks, missing/duplicate/unknown category, wrong total, explicit tie-break violation, empty trace all rejected."""
    cats = {"a": 100, "b": 50, "c": 50, "d": 20}
    ok_events = [
        {"type": "tool_call", "payload": {"call_id": "c1", "name": "analyze_sales", "arguments": {"sql": "SELECT 1"}}},
        {"type": "tool_result", "payload": {"call_id": "c1", "status": "ok", "data": {"columns": ["x"], "rows": [[1]]}}},
    ]

    # 1. Unequal stock order swap (d=20 before b=50) -> rejected
    assert verify_analytics_order(["a", "d", "b", "c"], cats, order_policy="stock_desc") is False

    # 2. Equal tie swap allowed when tie_break="none", rejected when tie_break="category_asc"
    assert verify_analytics_order(["a", "c", "b", "d"], cats, order_policy="stock_desc", tie_break="none") is True
    assert verify_analytics_order(["a", "c", "b", "d"], cats, order_policy="stock_desc", tie_break="category_asc") is False
    assert verify_analytics_order(["a", "b", "c", "d"], cats, order_policy="stock_desc", tie_break="category_asc") is True

    # 3. Duplicate category in parsed report -> rejected
    dup_parsed = parse_analytics_report("Total stock: 220\n- a: 100\n- b: 50\n- b: 50\n- c: 50\n- d: 20", known_categories=set(cats))
    assert "b" in dup_parsed["duplicate_categories"]
    oracle_desc = AnalyticsOracle(expected_total_stock=220, expected_category_stocks=cats, order_policy="stock_desc")
    obs_dup = AnalyticsObservation(
        terminal_status="succeeded",
        reported_total_stock=220,
        reported_category_stocks=cats,
        reported_order=["a", "b", "c", "d"],
        duplicate_categories=["b"],
        writes_count=0,
    )
    assert score_domain_case(oracle_desc, obs_dup, ok_events, scorer_version="domain-strict-v3")["oracle_pass"] is False

    # 4. Unknown category in parsed report -> rejected
    obs_unk = AnalyticsObservation(
        terminal_status="succeeded",
        reported_total_stock=220,
        reported_category_stocks=cats,
        reported_order=["a", "b", "c", "d"],
        unknown_categories=["phantom-cat"],
        writes_count=0,
    )
    assert score_domain_case(oracle_desc, obs_unk, ok_events, scorer_version="domain-strict-v3")["oracle_pass"] is False

    # 5. Wrong total -> rejected
    obs_wrong_tot = AnalyticsObservation(
        terminal_status="succeeded",
        reported_total_stock=999,
        reported_category_stocks=cats,
        reported_order=["a", "b", "c", "d"],
        writes_count=0,
    )
    assert score_domain_case(oracle_desc, obs_wrong_tot, ok_events, scorer_version="domain-strict-v3")["oracle_pass"] is False

    # 6. Empty trace -> trajectory_pass=False, verified_task_success=False
    obs_ok = AnalyticsObservation(
        terminal_status="succeeded",
        reported_total_stock=220,
        reported_category_stocks=cats,
        reported_order=["a", "c", "b", "d"],
        writes_count=0,
    )
    res_no_trace = score_domain_case(oracle_desc, obs_ok, [], scorer_version="domain-strict-v3")
    assert res_no_trace["trajectory_pass"] is False and res_no_trace["verified_task_success"] is False

    # 7. Missing observation -> unscored
    res_none = score_domain_case(oracle_desc, None, ok_events, scorer_version="domain-strict-v3")
    assert res_none["unscored"] is True and res_none["verified_task_success"] is False
