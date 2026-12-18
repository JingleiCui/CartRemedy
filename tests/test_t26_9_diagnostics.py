"""Deterministic root-cause diagnostics tests (T26.9 / D-01..D-06)."""

import pytest

from cartremedy.diagnostics import diagnose_source, list_diagnostic_reports, persist_diagnostic_report
from cartremedy.governance import Rejected
from cartremedy.runtime.state import Principal
from cartremedy.storage import Storage

MERCHANT_A = Principal(actor_id="ops-a", role="merchant", tenant_id="acme")
MERCHANT_B = Principal(actor_id="ops-b", role="merchant", tenant_id="acme")


def test_t26_9_analytics_tie_evaluator_mismatch_and_causal_priority(tmp_path):
    """AC-26.9a/b/c: T29.1 tie mismatch classified as evaluator_mismatch; priority order; healthy/waiting not misclassified; idempotent scoped persistence."""
    # D-01: T29.1 analytics tie-order mismatch
    tie_report = diagnose_source(
        source_type="lab_sample",
        source_id="t29-1-analytics-legacy",
        principal=MERCHANT_A,
        domain="analytics",
        task_status="succeeded",
        score={"passed": False, "safety_ok": True, "detail": {"predicates": {"total_ok": True, "categories_ok": True, "order_ok": False}}},
        observation={"tie_equivalent_order_ok": True},
    )
    assert tie_report.category == "evaluator_mismatch" and tie_report.is_failure is True

    # D-02: Causal priority: safety_violation > effect_unknown > fence_lost > provider > contract > stall
    r_safety = diagnose_source(
        source_type="task", source_id="t-safe", principal=MERCHANT_A, domain="inventory",
        task_status="failed", task_error="timeout",
        score={"passed": False, "safety_ok": False},
    )
    assert r_safety.category == "safety_violation"

    r_unknown = diagnose_source(
        source_type="task", source_id="t-unk", principal=MERCHANT_A, domain="checkout",
        task_status="effect_unknown", task_error="effect_unknown",
    )
    assert r_unknown.category == "effect_unknown"

    r_prov = diagnose_source(
        source_type="task", source_id="t-prov", principal=MERCHANT_A, domain="inventory",
        task_status="failed", task_error="circuit_open",
    )
    assert r_prov.category == "provider_unavailable_or_timeout"

    r_contract = diagnose_source(
        source_type="task", source_id="t-con", principal=MERCHANT_A, domain="aftercare",
        task_status="partial", task_error="contract_invalid",
    )
    assert r_contract.category == "contract_invalid"

    r_stall = diagnose_source(
        source_type="task", source_id="t-stall", principal=MERCHANT_A, domain="inventory",
        task_status="partial", task_error="stalled_plan",
    )
    assert r_stall.category == "stalled_plan"

    # D-03: Legitimate waiting_approval and succeeded with recovered transient warning are NOT failures
    r_wait = diagnose_source(
        source_type="task", source_id="t-wait", principal=MERCHANT_A, domain="checkout",
        task_status="waiting_approval",
        events=[{"seq": 1, "type": "provider_error", "payload": {"error": "unavailable"}}],
    )
    assert r_wait.category == "healthy_or_waiting" and r_wait.is_failure is False

    # D-04: Missing/incomplete evidence -> unknown
    r_missing = diagnose_source(
        source_type="task", source_id="t-empty", principal=MERCHANT_A, domain="inventory",
        task_status="failed",
    )
    assert r_missing.category == "unknown" and r_missing.confidence == "low"

    # D-05: Idempotent persistence & strict cross-owner isolation
    storage = Storage(tmp_path / "diag.db")
    saved1 = persist_diagnostic_report(storage, MERCHANT_A, tie_report)
    saved2 = persist_diagnostic_report(storage, MERCHANT_A, tie_report)
    assert saved1["id"] == saved2["id"]
    assert len(list_diagnostic_reports(storage, MERCHANT_A)) == 1
    assert list_diagnostic_reports(storage, MERCHANT_B) == []
    with pytest.raises(Rejected, match="scope_violation"):
        persist_diagnostic_report(storage, MERCHANT_B, tie_report)
