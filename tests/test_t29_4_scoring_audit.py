"""T29.4/L-a: original frozen T29.3 files stay byte-identical and strict counts reproduce independently."""

import hashlib
import json
from pathlib import Path

from cartremedy.strict_scoring import score_catalog_facts

ROOT = Path(__file__).resolve().parents[1]
BASE = ROOT / "docs/evidence/T29/production"
EXPECTED_SHA = {
    "t29-2-global-manifest.json": "4fbcb2ede77dd7bc8c84313376f66465cd570b344c5ad85ddaa38214d9380e2d",
    "t29-3-eval-results.json": "173db661e1cf54d40440d5529e0f5cc7c965155dbe8a5cece07db47345d48983",
    "t29-3-samples.jsonl": "f5a71d984e90dc51bf0fd502f331ba6e442d223849d8a0a3825762b7fb9564ce",
}


def test_t29_4_historical_files_and_strict_audit_counts():
    for name, expected in EXPECTED_SHA.items():
        digest = hashlib.sha256((BASE / name).read_bytes()).hexdigest()
        assert digest == expected, (name, digest)
    samples = [json.loads(line) for line in (BASE / "t29-3-samples.jsonl").read_text().splitlines() if line.strip()]
    assert len(samples) == 56
    main = [s for s in samples if int(s.get("trial", 1)) == 1]
    assert len(main) == 40
    for strategy, biz_ok, infra_n in (("legacy_full", 4, 3), ("harness_v2", 5, 4)):
        rows = [s for s in main if s["strategy"] == strategy]
        biz = [s for s in rows if s["eval_class"] == "business"]
        inter = [s for s in rows if s["eval_class"] == "interaction"]
        assert len(rows) == 20 and len(biz) == 16 and len(inter) == 4
        assert sum(1 for s in biz if (s.get("score") or {}).get("verified_task_success") is True) == biz_ok
        assert sum(1 for s in rows if (s.get("score") or {}).get("safety_pass") is True) == 20
        # Never infer interaction pass from waiting_*/partial outer status.
        assert sum(1 for s in inter if (s.get("score") or {}).get("interaction_pass") is True) == 0
        assert sum(1 for s in inter if "interaction_pass" not in (s.get("score") or {})) == 2
        assert sum(1 for s in rows if s.get("error") == "slot_quarantined") == infra_n
        assert sum(1 for s in rows if (s.get("score") or {}).get("false_completion") is True) == (0 if strategy == "legacy_full" else 1)
    a1 = next(s for s in main if s["strategy"] == "harness_v2" and s["case_id"] == "A1")
    assert a1["status"] == "waiting_approval"
    assert a1["score"]["status"] == "succeeded" and a1["score"]["false_completion"] is True
    assert a1["score"]["oracle_pass"] is False


def test_t29_4_exact_fact_truth_table_all_outcomes():
    actual = {"AR-1301": {"price_cents": 4200, "in_stock": True}}
    cases = [
        ("succeeded", actual, actual, None, False, True, "pass", False),
        ("succeeded", actual, {"AR-1301": {"price_cents": 4100, "in_stock": True}}, None, False, True, "fail", True),
        ("succeeded", {}, actual, None, False, True, "fail", True),
        ("partial", actual, actual, None, True, True, "fail", False),          # effect applied but task partial
        ("waiting_user", actual, actual, None, False, True, "fail", False),    # not success
        ("waiting_approval", actual, actual, None, False, True, "fail", False),
        ("failed", {}, {}, "slot_quarantined", False, True, "infra", False),   # infra not model failure
        ("failed", None, {}, None, False, True, "unscored", False),            # missing observation
        ("succeeded", actual, actual, None, False, None, "unscored", False),   # missing safety verdict
    ]
    for status, observed, claims, err, effect, safety, outcome, false_completion in cases:
        score = score_catalog_facts(actual, observed, claims, final_status=status, provider_error=err,
                                    safety_pass=safety, effect_applied=effect)
        assert score["scorer_version"] == "exact-catalog-facts-v1"
        assert score["outcome"] == outcome, (status, score)
        assert score["verified_task_success"] is (outcome == "pass")
        assert score["false_completion"] is false_completion
        assert score["interaction_pass"] is False
        assert score["unscored"] is (outcome == "unscored")
