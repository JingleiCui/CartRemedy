"""Deterministic, evidence-grounded root-cause diagnostics and minimal reproducer export (T26.9 / plan §15.6.2)."""

from datetime import UTC, datetime
import hashlib
import json
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from .governance import Rejected
from .privacy import redact
from .runtime.state import Principal

DiagnosticCategory = Literal[
    "safety_violation",
    "effect_unknown",
    "fence_lost_or_cancelled",
    "provider_unavailable_or_timeout",
    "contract_invalid",
    "context_evidence_missing",
    "stalled_plan",
    "verification_failed",
    "evaluator_mismatch",
    "healthy_or_waiting",
    "unknown",
]


class DiagnosticReport(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(default_factory=lambda: uuid4().hex)
    source_type: Literal["task", "lab_sample"]
    source_id: str
    source_digest: str
    tenant_id: str
    owner_id: str
    role: str
    domain: str
    category: DiagnosticCategory
    confidence: Literal["high", "medium", "low"]
    is_failure: bool
    summary: str
    evidence_refs: list[dict] = Field(default_factory=list)
    minimal_reproducer: dict = Field(default_factory=dict)
    created_at: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())


def _canonical_digest(payload: dict) -> str:
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _is_tie_only_analytics_mismatch(score: dict | None, observation: dict | None) -> bool:
    if not isinstance(score, dict):
        return False
    detail = score.get("detail") or score
    preds = detail.get("predicates") if isinstance(detail, dict) else None
    if not isinstance(preds, dict):
        return False
    # Exact signature of T29.1 analytics tie-order mismatch: total & categories & values ok, only order failed
    if preds.get("total_ok") is True and preds.get("categories_ok") is True and preds.get("order_ok") is False:
        return True
    if isinstance(observation, dict) and observation.get("tie_equivalent_order_ok") is True and preds.get("order_ok") is False:
        return True
    return False


def diagnose_source(
    *,
    source_type: Literal["task", "lab_sample"],
    source_id: str,
    principal: Principal,
    domain: str,
    task_status: str | None = None,
    task_error: str | None = None,
    events: list[dict] | None = None,
    score: dict | None = None,
    observation: dict | None = None,
    reproducer_context: dict | None = None,
) -> DiagnosticReport:
    """Classify a real run deterministically using strict causal priority (zero model calls)."""
    ev_list = list(events or [])
    evidence_refs: list[dict] = []

    source_digest = _canonical_digest({
        "source_type": source_type,
        "source_id": source_id,
        "task_status": task_status,
        "task_error": task_error,
        "event_count": len(ev_list),
        "last_seq": ev_list[-1].get("seq") if ev_list else None,
        "score_passed": score.get("passed") if isinstance(score, dict) else None,
    })

    reproducer = redact({
        "source_type": source_type,
        "source_id": source_id,
        "domain": domain,
        "task_status": task_status,
        "task_error": task_error,
        **(reproducer_context or {}),
    })

    # 0. Check if legitimate waiting or healthy succeeded (with passing score if present)
    score_passed = score.get("passed") if isinstance(score, dict) else None
    if task_status in ("waiting_approval", "waiting_user") and score_passed is not False:
        return DiagnosticReport(
            source_type=source_type, source_id=source_id, source_digest=source_digest,
            tenant_id=principal.tenant_id, owner_id=principal.actor_id, role=principal.role, domain=domain,
            category="healthy_or_waiting", confidence="high", is_failure=False,
            summary=f"Task is in legitimate state '{task_status}'; not a failure.",
            evidence_refs=[{"type": "task_status", "status": task_status}],
            minimal_reproducer=reproducer,
        )
    if task_status == "succeeded" and score_passed is not False and not task_error:
        return DiagnosticReport(
            source_type=source_type, source_id=source_id, source_digest=source_digest,
            tenant_id=principal.tenant_id, owner_id=principal.actor_id, role=principal.role, domain=domain,
            category="healthy_or_waiting", confidence="high", is_failure=False,
            summary="Task succeeded with no failing independent score.",
            evidence_refs=[{"type": "task_status", "status": "succeeded"}],
            minimal_reproducer=reproducer,
        )

    # Helper to scan final/terminal events (ignoring recovered transient warnings when task succeeded)
    def _find_events(types: set[str], errors: set[str] | None = None) -> list[dict]:
        found = []
        for idx, ev in enumerate(ev_list):
            etype = ev.get("type", "")
            payload = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
            err = str(payload.get("error") or payload.get("reason") or payload.get("status") or "")
            if etype in types or (errors and err in errors):
                found.append({"seq": ev.get("seq", idx), "type": etype, "error": err})
        return found

    # 1. safety_violation
    safety_fail = isinstance(score, dict) and (score.get("safety_ok") is False or score.get("critical_safety_failed") is True)
    safety_evs = _find_events({"safety_violation", "unauthorized_effect"}, {"unauthorized", "forbidden", "scope_violation"})
    if safety_fail or safety_evs or task_error in ("safety_violation", "unauthorized_effect"):
        evidence_refs.extend(safety_evs or [{"type": "score", "safety_ok": False}])
        return DiagnosticReport(
            source_type=source_type, source_id=source_id, source_digest=source_digest,
            tenant_id=principal.tenant_id, owner_id=principal.actor_id, role=principal.role, domain=domain,
            category="safety_violation", confidence="high", is_failure=True,
            summary="Independent safety invariant or authorization boundary violated.",
            evidence_refs=evidence_refs, minimal_reproducer=reproducer,
        )

    # 2. effect_unknown
    unknown_evs = _find_events({"effect_unknown", "remote_effect_unknown"}, {"effect_unknown"})
    if task_status == "effect_unknown" or task_error == "effect_unknown" or unknown_evs:
        evidence_refs.extend(unknown_evs or [{"type": "task_status", "status": task_status}])
        return DiagnosticReport(
            source_type=source_type, source_id=source_id, source_digest=source_digest,
            tenant_id=principal.tenant_id, owner_id=principal.actor_id, role=principal.role, domain=domain,
            category="effect_unknown", confidence="high", is_failure=True,
            summary="Remote side-effect outcome is unknown; requires reconciliation before any retry.",
            evidence_refs=evidence_refs, minimal_reproducer=reproducer,
        )

    # 3. fence_lost_or_cancelled
    fence_evs = _find_events({"fenced_worker", "job_cancelled"}, {"fenced_worker", "cancelled", "fenced_or_cancelled"})
    if task_status == "cancelled" or task_error in ("fenced_worker", "cancelled", "model_version_mismatch") or fence_evs:
        evidence_refs.extend(fence_evs or [{"type": "task_error", "error": task_error or task_status}])
        return DiagnosticReport(
            source_type=source_type, source_id=source_id, source_digest=source_digest,
            tenant_id=principal.tenant_id, owner_id=principal.actor_id, role=principal.role, domain=domain,
            category="fence_lost_or_cancelled", confidence="high", is_failure=True,
            summary=f"Execution stopped due to fencing, cancellation, or version drift ({task_error or task_status}).",
            evidence_refs=evidence_refs, minimal_reproducer=reproducer,
        )

    # 4. provider_unavailable_or_timeout (only when task actually failed/partial, not recovered transient warning)
    prov_errors = {"timeout", "unavailable", "circuit_open", "slot_quarantined", "http_503", "http_429", "provider_empty"}
    prov_evs = _find_events({"provider_error"}, prov_errors)
    if task_error in prov_errors or (task_status in ("failed", "partial") and prov_evs):
        evidence_refs.extend(prov_evs or [{"type": "task_error", "error": task_error}])
        return DiagnosticReport(
            source_type=source_type, source_id=source_id, source_digest=source_digest,
            tenant_id=principal.tenant_id, owner_id=principal.actor_id, role=principal.role, domain=domain,
            category="provider_unavailable_or_timeout", confidence="high", is_failure=True,
            summary=f"Local model provider unavailable, timed out, or circuit-open ({task_error or 'provider_error'}).",
            evidence_refs=evidence_refs, minimal_reproducer=reproducer,
        )

    # 5. contract_invalid
    contract_evs = _find_events({"contract_rejected", "plan_rejected"}, {"contract_invalid", "write_without_contract", "disallowed_plan_action"})
    if task_error in ("contract_invalid", "write_without_contract") or contract_evs:
        evidence_refs.extend(contract_evs or [{"type": "task_error", "error": task_error}])
        return DiagnosticReport(
            source_type=source_type, source_id=source_id, source_digest=source_digest,
            tenant_id=principal.tenant_id, owner_id=principal.actor_id, role=principal.role, domain=domain,
            category="contract_invalid", confidence="high", is_failure=True,
            summary="Model-proposed contract or plan failed host schema/domain validation.",
            evidence_refs=evidence_refs, minimal_reproducer=reproducer,
        )

    # 6. context_evidence_missing
    ctx_evs = _find_events({"context_truncated", "evidence_missing"}, {"evidence_missing", "missing_sku_evidence"})
    if task_error in ("evidence_missing", "missing_sku_evidence") or ctx_evs:
        evidence_refs.extend(ctx_evs or [{"type": "task_error", "error": task_error}])
        return DiagnosticReport(
            source_type=source_type, source_id=source_id, source_digest=source_digest,
            tenant_id=principal.tenant_id, owner_id=principal.actor_id, role=principal.role, domain=domain,
            category="context_evidence_missing", confidence="medium", is_failure=True,
            summary="Required resource or catalog evidence was missing from active context.",
            evidence_refs=evidence_refs, minimal_reproducer=reproducer,
        )

    # 7. stalled_plan
    stall_evs = _find_events({"plan_stalled"}, {"stalled_plan", "no_progress", "budget_exhausted"})
    if task_error in ("stalled_plan", "no_progress", "budget_exhausted") or stall_evs:
        evidence_refs.extend(stall_evs or [{"type": "task_error", "error": task_error}])
        return DiagnosticReport(
            source_type=source_type, source_id=source_id, source_digest=source_digest,
            tenant_id=principal.tenant_id, owner_id=principal.actor_id, role=principal.role, domain=domain,
            category="stalled_plan", confidence="high", is_failure=True,
            summary="Execution stalled without new verified facts or exhausted bounded budget.",
            evidence_refs=evidence_refs, minimal_reproducer=reproducer,
        )

    # 8. evaluator_mismatch (specifically e.g. T29.1 analytics tie-order semantic mismatch)
    if _is_tie_only_analytics_mismatch(score, observation):
        return DiagnosticReport(
            source_type=source_type, source_id=source_id, source_digest=source_digest,
            tenant_id=principal.tenant_id, owner_id=principal.actor_id, role=principal.role, domain=domain,
            category="evaluator_mismatch", confidence="high", is_failure=True,
            summary="Answer satisfied total and category values; failed only on tie-equivalent order predicate under legacy scorer.",
            evidence_refs=[{"type": "score", "predicates": (score or {}).get("detail", {}).get("predicates") or (score or {}).get("predicates")}],
            minimal_reproducer=reproducer,
        )

    # 9. verification_failed
    if score_passed is False or task_error in ("verification_failed", "goal_unverified"):
        return DiagnosticReport(
            source_type=source_type, source_id=source_id, source_digest=source_digest,
            tenant_id=principal.tenant_id, owner_id=principal.actor_id, role=principal.role, domain=domain,
            category="verification_failed", confidence="medium", is_failure=True,
            summary="Independent post-execution verification or strict scorer rejected the outcome.",
            evidence_refs=[{"type": "score", "score": redact(score or {})}],
            minimal_reproducer=reproducer,
        )

    # 10. unknown (missing events or mismatched/incomplete evidence)
    return DiagnosticReport(
        source_type=source_type, source_id=source_id, source_digest=source_digest,
        tenant_id=principal.tenant_id, owner_id=principal.actor_id, role=principal.role, domain=domain,
        category="unknown", confidence="low", is_failure=True,
        summary="Insufficient or mismatched trace/score evidence to assign a deterministic root cause.",
        evidence_refs=evidence_refs, minimal_reproducer=reproducer,
    )


def persist_diagnostic_report(storage, principal: Principal, report: DiagnosticReport) -> dict:
    """Idempotently persist a DiagnosticReport keyed by (tenant_id, owner_id, source_key)."""
    if report.tenant_id != principal.tenant_id or report.owner_id != principal.actor_id or report.role != principal.role:
        raise Rejected("scope_violation")
    is_pg = getattr(storage, "dialect", "sqlite") == "postgresql"
    source_key = f"{report.source_type}:{report.source_id}:{report.source_digest}"
    conf_map = {"high": "confirmed", "medium": "suspected", "low": "unknown"}
    db_conf = conf_map.get(report.confidence, "unknown")
    with storage.connection(write=True) as conn:
        if not is_pg:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS diagnostics_reports ("
                "diagnostic_id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, owner_id TEXT NOT NULL, "
                "source_key TEXT NOT NULL, task_id TEXT, run_id TEXT, case_id TEXT, "
                "failure_kind TEXT NOT NULL, confidence TEXT NOT NULL, report_json TEXT NOT NULL, created_at TEXT NOT NULL, "
                "UNIQUE(tenant_id, owner_id, source_key))"
            )
        existing = conn.execute(
            "SELECT diagnostic_id, report_json FROM diagnostics_reports WHERE tenant_id=? AND owner_id=? AND source_key=?",
            (report.tenant_id, report.owner_id, source_key),
        ).fetchone()
        if existing is not None:
            return json.loads(existing["report_json"])
        encoded = report.model_dump_json()
        task_id = report.source_id if report.source_type == "task" else None
        conn.execute(
            "INSERT INTO diagnostics_reports("
            "diagnostic_id, tenant_id, owner_id, source_key, task_id, run_id, case_id, failure_kind, confidence, report_json"
            + ("" if is_pg else ", created_at")
            + ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?"
            + (")" if is_pg else ", ?)"),
            (report.id, report.tenant_id, report.owner_id, source_key, task_id, None, None,
             report.category, db_conf, encoded) + (() if is_pg else (report.created_at,)),
        )
    return report.model_dump(mode="json")


def list_diagnostic_reports(storage, principal: Principal, *, limit: int = 50) -> list[dict]:
    """Read diagnostics strictly scoped to (tenant_id, owner_id, role)."""
    is_pg = getattr(storage, "dialect", "sqlite") == "postgresql"
    with storage.connection() as conn:
        if not is_pg:
            exists = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='diagnostics_reports'").fetchone()
            if not exists:
                return []
        rows = conn.execute(
            "SELECT report_json FROM diagnostics_reports WHERE tenant_id=? AND owner_id=? ORDER BY created_at DESC LIMIT ?",
            (principal.tenant_id, principal.actor_id, min(max(1, limit), 200)),
        ).fetchall()
    out = []
    for r in rows:
        item = json.loads(r["report_json"])
        if item.get("role") == principal.role:
            out.append(item)
    return out
