"""Production runtime controls: PG admission/idempotency (T23.1), cross-worker InferenceGate (T25-B.1), circuit breaker (T23.2), worker health (T23.3), and ops metrics (T23.4)."""

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from uuid import uuid4

from .storage import Conflict

MAX_TEXT_CHARS = 32768
MAX_IMAGE_BYTES = 4 * 1024 * 1024
MAX_BODY_BYTES = 6 * 1024 * 1024


class OverloadedError(RuntimeError):
    def __init__(self, reason: str, *, retry_after: int = 2):
        self.reason = reason
        self.retry_after = retry_after
        super().__init__(reason)


class SlotQuarantinedError(RuntimeError):
    def __init__(self, server_key: str, reason: str = "slot_quarantined"):
        self.server_key = server_key
        self.reason = reason
        super().__init__(f"{reason}:{server_key}")


class CircuitOpenError(RuntimeError):
    def __init__(self, server_key: str, retry_after: int = 30):
        self.server_key = server_key
        self.retry_after = retry_after
        super().__init__(f"circuit_open:{server_key}")


@dataclass(frozen=True)
class AdmissionLimits:
    max_global_turns: int = 16
    max_actor_turns: int = 4
    max_global_lab: int = 2
    max_actor_lab: int = 1
    approval_reserved_slots: int = 4
    queue_deadline_s: int = 120


@dataclass(frozen=True)
class SlotLease:
    server_key: str
    owner_request_id: str
    slot_epoch: int
    boot_id: str


def canonical_digest(payload: dict) -> str:
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


def check_turn_submission_idempotency(
    conn,
    *,
    tenant_id: str,
    actor_id: str,
    session_id: str,
    idempotency_key: str,
    request_digest: str,
) -> str | None:
    """Under an active PG transaction, check turn_submissions FIRST (before capacity); returns existing task_id or raises Conflict on digest mismatch."""
    row = conn.execute(
        "SELECT request_digest, task_id FROM turn_submissions "
        "WHERE tenant_id=? AND actor_id=? AND session_id=? AND idempotency_key=?",
        (tenant_id, actor_id, session_id, idempotency_key),
    ).fetchone()
    if row is None:
        return None
    if row["request_digest"] != request_digest:
        raise Conflict("idempotency_conflict")
    return str(row["task_id"])


KNOWN_JOB_KINDS = ("turn", "apply_proposal", "lab_experiment")
# Real task_jobs.input_json is TEXT written by json.dumps (spaces after ':'); classify ONLY via JSONB extraction.
_JOB_KIND_SQL = "(input_json::jsonb->>'kind')"


def check_pg_admission_capacity(
    conn,
    *,
    tenant_id: str,
    actor_id: str,
    kind: str,
    limits: AdmissionLimits | None = None,
) -> None:
    """Enforce real cross-process PG task_jobs capacity under the admission lock; each real kind counts independently."""
    lim = limits or AdmissionLimits()
    if kind == "approval":  # legacy alias for the real apply_proposal kind
        kind = "apply_proposal"
    if kind not in KNOWN_JOB_KINDS:
        raise OverloadedError("unknown_job_kind", retry_after=2)

    if kind == "apply_proposal":
        active_appr = conn.execute(
            "SELECT COUNT(*) AS n FROM task_jobs WHERE status IN ('ready','running') "
            f"AND {_JOB_KIND_SQL} = 'apply_proposal'"
        ).fetchone()["n"]
        if int(active_appr) >= lim.approval_reserved_slots:
            raise OverloadedError("approval_capacity_exhausted", retry_after=2)
        return

    if kind == "lab_experiment":
        global_lab = conn.execute(
            "SELECT COUNT(*) AS n FROM task_jobs WHERE status IN ('ready','running') "
            f"AND {_JOB_KIND_SQL} = 'lab_experiment'"
        ).fetchone()["n"]
        if int(global_lab) >= lim.max_global_lab:
            raise OverloadedError("lab_global_capacity_exhausted", retry_after=2)
        actor_lab = conn.execute(
            "SELECT COUNT(*) AS n FROM task_jobs j JOIN sessions s ON s.id=j.session_id "
            "WHERE j.status IN ('ready','running') AND s.tenant_id=? AND s.actor_id=? "
            f"AND (j.input_json::jsonb->>'kind') = 'lab_experiment'",
            (tenant_id, actor_id),
        ).fetchone()["n"]
        if int(actor_lab) >= lim.max_actor_lab:
            raise OverloadedError("lab_actor_capacity_exhausted", retry_after=2)
        return

    # Interactive turn capacity counts ONLY real turn jobs; apply/lab/unknown never consume turn slots.
    global_turns = conn.execute(
        "SELECT COUNT(*) AS n FROM task_jobs WHERE status IN ('ready','running') "
        f"AND {_JOB_KIND_SQL} = 'turn'"
    ).fetchone()["n"]
    if int(global_turns) >= lim.max_global_turns:
        raise OverloadedError("global_turn_capacity_exhausted", retry_after=2)
    actor_turns = conn.execute(
        "SELECT COUNT(*) AS n FROM task_jobs j JOIN sessions s ON s.id=j.session_id "
        "WHERE j.status IN ('ready','running') AND s.tenant_id=? AND s.actor_id=? "
        f"AND (j.input_json::jsonb->>'kind') = 'turn'",
        (tenant_id, actor_id),
    ).fetchone()["n"]
    if int(actor_turns) >= lim.max_actor_turns:
        raise OverloadedError("actor_turn_capacity_exhausted", retry_after=2)


def list_unclassified_ready_jobs(storage, *, tenant_id: str | None = None) -> list[dict]:
    """Doctor diagnostics: ready jobs with missing/unknown kind keep original bytes and are never auto-executed."""
    with storage.connection() as conn:
        if tenant_id is None:
            rows = conn.execute(
                "SELECT id, task_id, session_id, status, input_json, created_at FROM task_jobs "
                f"WHERE status='ready' AND COALESCE({_JOB_KIND_SQL}, '') NOT IN ('turn','apply_proposal','lab_experiment') "
                "ORDER BY created_at, id"
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT j.id, j.task_id, j.session_id, j.status, j.input_json, j.created_at FROM task_jobs j "
                "JOIN sessions s ON s.id=j.session_id "
                "WHERE j.status='ready' AND s.tenant_id=? "
                f"AND COALESCE((j.input_json::jsonb->>'kind'), '') NOT IN ('turn','apply_proposal','lab_experiment') "
                "ORDER BY j.created_at, j.id",
                (tenant_id,),
            ).fetchall()
    return [
        {"job_id": r["id"], "task_id": r["task_id"], "session_id": r["session_id"], "status": r["status"],
         "kind": json.loads(r["input_json"]).get("kind"), "input_json": r["input_json"]}
        for r in rows
    ]


def expire_overdue_ready_jobs(conn, *, deadline_s: int = 120, storage=None) -> int:
    """Expire ONLY unstarted ready turn jobs past the queue deadline (DB clock).

    apply_proposal/lab_experiment/unknown jobs are never swept. When storage is provided, the
    corresponding unfinished TaskState checkpoint and turn_complete event commit in the SAME transaction.
    """
    # task_jobs has no error column; the explicit queue_deadline_exceeded reason lands in the
    # same-transaction turn_complete event payload (and in the returned diagnostics below).
    cur = conn.execute(
        "UPDATE task_jobs SET status='failed', updated_at=NOW() "
        f"WHERE status='ready' AND {_JOB_KIND_SQL} = 'turn' "
        "AND created_at < NOW() - (? * INTERVAL '1 second') "
        "RETURNING id, task_id, session_id",
        (deadline_s,),
    )
    expired = cur.fetchall()
    if storage is not None and expired:
        from .runtime.state import TaskState

        for job in expired:
            row = conn.execute(
                "SELECT t.*, s.actor_id, s.role, s.tenant_id FROM tasks t "
                "JOIN sessions s ON s.id=t.session_id WHERE t.id=?",
                (job["task_id"],),
            ).fetchone()
            if row is None:
                continue
            state = TaskState.model_validate_json(row["state"])
            if state.status in ("succeeded", "failed", "cancelled", "partial", "budget_exhausted", "effect_unknown"):
                continue  # terminal/receipted tasks must never be overwritten
            failed = state.model_copy(update={"status": "failed"})
            storage._checkpoint(
                conn, row, failed, uuid4().hex, "turn_complete",
                {"status": "failed", "error": "queue_deadline_exceeded", "job_id": job["id"],
                 "deadline_s": deadline_s},
            )
    return len(expired)


DEFAULT_DEVICE_SLOT_KEY = "local-apple-silicon-gpu"


class InferenceGate:
    """Cross-worker single-slot PG physical device gate (T25-B.1 / T25-B.3) unifying Ollama, MLX, and embedding on one host."""

    _lite_lock: asyncio.Lock | None = None

    def __init__(self, storage, *, server_key: str = DEFAULT_DEVICE_SLOT_KEY, boot_id: str = "default", lease_s: int = 15):
        self.storage = storage
        self.server_key = server_key or DEFAULT_DEVICE_SLOT_KEY
        self.boot_id = boot_id
        self.lease_s = lease_s
        self.is_pg = getattr(storage, "dialect", "sqlite") == "postgresql"

    def _ensure_row(self, conn) -> None:
        conn.execute(
            "INSERT INTO model_runtime_slots(server_key, boot_id, state) VALUES(?, ?, 'free') "
            "ON CONFLICT (server_key) DO NOTHING",
            (self.server_key, self.boot_id),
        )

    def try_acquire(self, owner_request_id: str) -> SlotLease | None:
        """Attempt one atomic PG slot acquisition; commits quarantine BEFORE raising so PG never rolls back quarantine."""
        if not self.is_pg:
            return SlotLease(self.server_key, owner_request_id, 1, self.boot_id)
        quarantined_reason: str | None = None
        acquired: SlotLease | None = None
        with self.storage.connection(write=True) as conn:
            self._ensure_row(conn)
            row = conn.execute(
                "SELECT owner_request_id, slot_epoch, boot_id, state, "
                "(lease_until IS NOT NULL AND lease_until < NOW()) AS expired "
                "FROM model_runtime_slots WHERE server_key=? FOR UPDATE",
                (self.server_key,),
            ).fetchone()
            if row["state"] == "quarantined":
                quarantined_reason = "slot_quarantined"
            elif row["state"] == "busy":
                if row["expired"]:
                    conn.execute(
                        "UPDATE model_runtime_slots SET state='quarantined', last_reason='lease_expired_uncertain', updated_at=NOW() "
                        "WHERE server_key=?",
                        (self.server_key,),
                    )
                    quarantined_reason = "lease_expired_uncertain"
                else:
                    return None
            else:
                new_epoch = int(row["slot_epoch"]) + 1
                active_boot = self.boot_id
                conn.execute(
                    "UPDATE model_runtime_slots SET state='busy', owner_request_id=?, slot_epoch=?, boot_id=?, "
                    "lease_until=NOW() + (? * INTERVAL '1 second'), last_reason=NULL, updated_at=NOW() "
                    "WHERE server_key=?",
                    (owner_request_id, new_epoch, active_boot, self.lease_s, self.server_key),
                )
                acquired = SlotLease(self.server_key, owner_request_id, new_epoch, active_boot)
        if quarantined_reason is not None:
            raise SlotQuarantinedError(self.server_key, quarantined_reason)
        return acquired

    async def acquire(self, owner_request_id: str, *, wait_timeout_s: float = 30.0) -> SlotLease:
        if not self.is_pg:
            if InferenceGate._lite_lock is None:
                InferenceGate._lite_lock = asyncio.Lock()
            await asyncio.wait_for(InferenceGate._lite_lock.acquire(), timeout=wait_timeout_s)
            return SlotLease(self.server_key, owner_request_id, 1, self.boot_id)
        deadline = asyncio.get_running_loop().time() + wait_timeout_s
        while True:
            lease = self.try_acquire(owner_request_id)
            if lease is not None:
                return lease
            if asyncio.get_running_loop().time() >= deadline:
                raise OverloadedError("inference_slot_timeout", retry_after=2)
            await asyncio.sleep(0.25)

    def heartbeat(self, lease: SlotLease) -> bool:
        if not self.is_pg:
            return True
        with self.storage.connection(write=True) as conn:
            cur = conn.execute(
                "UPDATE model_runtime_slots SET lease_until=NOW() + (? * INTERVAL '1 second'), updated_at=NOW() "
                "WHERE server_key=? AND state='busy' AND owner_request_id=? AND slot_epoch=? AND boot_id=? AND lease_until > NOW()",
                (self.lease_s, lease.server_key, lease.owner_request_id, lease.slot_epoch, lease.boot_id),
            )
            return (cur.rowcount or 0) == 1

    def release(self, lease: SlotLease) -> bool:
        if not self.is_pg:
            if InferenceGate._lite_lock is not None and InferenceGate._lite_lock.locked():
                InferenceGate._lite_lock.release()
            return True
        with self.storage.connection(write=True) as conn:
            cur = conn.execute(
                "UPDATE model_runtime_slots SET state='free', owner_request_id=NULL, lease_until=NULL, updated_at=NOW() "
                "WHERE server_key=? AND state='busy' AND owner_request_id=? AND slot_epoch=? AND boot_id=? AND lease_until > NOW()",
                (lease.server_key, lease.owner_request_id, lease.slot_epoch, lease.boot_id),
            )
            return (cur.rowcount or 0) == 1

    def quarantine(self, lease: SlotLease, reason: str) -> bool:
        if not self.is_pg:
            if InferenceGate._lite_lock is not None and InferenceGate._lite_lock.locked():
                InferenceGate._lite_lock.release()
            return True
        with self.storage.connection(write=True) as conn:
            cur = conn.execute(
                "UPDATE model_runtime_slots SET state='quarantined', last_reason=?, updated_at=NOW() "
                "WHERE server_key=? AND owner_request_id=? AND slot_epoch=? AND boot_id=?",
                (reason, lease.server_key, lease.owner_request_id, lease.slot_epoch, lease.boot_id),
            )
            return (cur.rowcount or 0) == 1

    def reserve_recovery(self, previous_boot: str, previous_epoch: int, replacement_boot: str) -> int:
        with self.storage.connection(write=True) as conn:
            row = conn.execute(
                "UPDATE model_runtime_slots SET boot_id=?, slot_epoch=slot_epoch+1, "
                "last_reason='recovery_probe_in_flight', updated_at=NOW() "
                "WHERE server_key=? AND state='quarantined' AND boot_id=? AND slot_epoch=? RETURNING slot_epoch",
                (replacement_boot, self.server_key, previous_boot, previous_epoch),
            ).fetchone()
        if row is None:
            raise Conflict("operator_reset_slot_changed")
        return int(row["slot_epoch"])

    def finish_recovery(self, boot: str, epoch: int) -> dict:
        with self.storage.connection(write=True) as conn:
            row = conn.execute(
                "UPDATE model_runtime_slots SET state='free', owner_request_id=NULL, lease_until=NULL, "
                "last_reason='operator_reset', updated_at=NOW() "
                "WHERE server_key=? AND state='quarantined' AND boot_id=? AND slot_epoch=? "
                "AND last_reason='recovery_probe_in_flight' RETURNING server_key, state, boot_id, slot_epoch",
                (self.server_key, boot, epoch),
            ).fetchone()
        if row is None:
            raise Conflict("operator_reset_slot_changed")
        return dict(row)

    def operator_reset(self, *, new_boot_id: str, server_probe_fn=None, probe_passed: bool | None = None) -> dict:
        """T25-B.3: Verify DB stored state=='quarantined', new_boot_id != DB boot_id, and real server-side probe (never trust raw caller boolean if server_probe_fn provided)."""
        if not new_boot_id or not new_boot_id.strip():
            raise Conflict("operator_reset_requires_new_boot_and_probe")
        if server_probe_fn is not None:
            verified = bool(server_probe_fn())
        else:
            verified = bool(probe_passed)
        if not verified:
            raise Conflict("operator_reset_requires_new_boot_and_probe")
        if not self.is_pg:
            if new_boot_id == self.boot_id:
                raise Conflict("operator_reset_requires_new_boot_and_probe")
            return {"server_key": self.server_key, "state": "free", "boot_id": new_boot_id}
        with self.storage.connection(write=True) as conn:
            self._ensure_row(conn)
            row = conn.execute(
                "SELECT server_key, state, slot_epoch, boot_id FROM model_runtime_slots WHERE server_key=? FOR UPDATE",
                (self.server_key,),
            ).fetchone()
            if row["state"] != "quarantined":
                raise Conflict(f"operator_reset_requires_quarantined_state:{row['state']}")
            if str(row["boot_id"] or "") == new_boot_id.strip():
                raise Conflict("operator_reset_requires_new_boot_and_probe")
            next_epoch = int(row["slot_epoch"]) + 1
            conn.execute(
                "UPDATE model_runtime_slots SET state='free', owner_request_id=NULL, lease_until=NULL, "
                "boot_id=?, slot_epoch=?, last_reason='operator_reset', updated_at=NOW() "
                "WHERE server_key=? AND state='quarantined' AND slot_epoch=?",
                (new_boot_id.strip(), next_epoch, self.server_key, row["slot_epoch"]),
            )
            updated = conn.execute(
                "SELECT server_key, state, slot_epoch, boot_id FROM model_runtime_slots WHERE server_key=?",
                (self.server_key,),
            ).fetchone()
            return dict(updated)


RETRYABLE_PROVIDER_ERRORS = frozenset({"unavailable", "http_503", "http_429"})
BREAKER_OUTAGE_ERRORS = frozenset({"unavailable", "http_503", "http_429"})


class ProviderCircuitBreaker:
    """PG-persisted per-server circuit breaker (T23.2): 3 outages in 60s -> open 30s -> single half-open probe."""

    def __init__(self, storage, *, server_key: str, failure_threshold: int = 3, window_s: int = 60, open_s: int = 30):
        self.storage = storage
        self.server_key = server_key
        self.failure_threshold = failure_threshold
        self.window_s = window_s
        self.open_s = open_s
        self.is_pg = getattr(storage, "dialect", "sqlite") == "postgresql"

    def _ensure_row(self, conn) -> None:
        conn.execute(
            "INSERT INTO provider_circuit_breakers(server_key, state) VALUES(?, 'closed') "
            "ON CONFLICT (server_key) DO NOTHING",
            (self.server_key,),
        )

    def before_call(self, caller_id: str) -> str:
        """Check breaker state; returns 'closed' or 'half_open_probe', or raises CircuitOpenError."""
        if not self.is_pg:
            return "closed"
        with self.storage.connection(write=True) as conn:
            self._ensure_row(conn)
            row = conn.execute(
                "SELECT state, half_open_owner, (open_until IS NOT NULL AND open_until <= NOW()) AS open_elapsed "
                "FROM provider_circuit_breakers WHERE server_key=? FOR UPDATE",
                (self.server_key,),
            ).fetchone()
            if row["state"] == "closed":
                return "closed"
            if row["state"] == "open":
                if row["open_elapsed"]:
                    conn.execute(
                        "UPDATE provider_circuit_breakers SET state='half_open', half_open_owner=?, updated_at=NOW() "
                        "WHERE server_key=?",
                        (caller_id, self.server_key),
                    )
                    return "half_open_probe"
                raise CircuitOpenError(self.server_key, retry_after=self.open_s)
            # half_open: only the single elected probe owner may proceed
            if row["half_open_owner"] == caller_id:
                return "half_open_probe"
            raise CircuitOpenError(self.server_key, retry_after=5)

    def record_success(self, caller_id: str) -> None:
        if not self.is_pg:
            return
        with self.storage.connection(write=True) as conn:
            self._ensure_row(conn)
            conn.execute(
                "UPDATE provider_circuit_breakers SET state='closed', failure_count=0, window_started_at=NULL, "
                "open_until=NULL, half_open_owner=NULL, last_error=NULL, updated_at=NOW() WHERE server_key=?",
                (self.server_key,),
            )

    def record_failure(self, caller_id: str, error_code: str) -> str:
        if error_code not in BREAKER_OUTAGE_ERRORS or not self.is_pg:
            return "ignored"
        with self.storage.connection(write=True) as conn:
            self._ensure_row(conn)
            row = conn.execute(
                "SELECT state, failure_count, "
                "(window_started_at IS NULL OR window_started_at < NOW() - (? * INTERVAL '1 second')) AS window_expired "
                "FROM provider_circuit_breakers WHERE server_key=? FOR UPDATE",
                (self.window_s, self.server_key),
            ).fetchone()
            if row["state"] == "half_open":
                conn.execute(
                    "UPDATE provider_circuit_breakers SET state='open', open_until=NOW() + (? * INTERVAL '1 second'), "
                    "half_open_owner=NULL, last_error=?, updated_at=NOW() WHERE server_key=?",
                    (self.open_s, error_code, self.server_key),
                )
                return "open"
            count = 1 if row["window_expired"] else int(row["failure_count"]) + 1
            if count >= self.failure_threshold:
                conn.execute(
                    "UPDATE provider_circuit_breakers SET state='open', failure_count=?, "
                    "window_started_at=COALESCE(window_started_at, NOW()), "
                    "open_until=NOW() + (? * INTERVAL '1 second'), half_open_owner=NULL, last_error=?, updated_at=NOW() "
                    "WHERE server_key=?",
                    (count, self.open_s, error_code, self.server_key),
                )
                return "open"
            conn.execute(
                "UPDATE provider_circuit_breakers SET failure_count=?, "
                "window_started_at=CASE WHEN ? THEN NOW() ELSE window_started_at END, "
                "last_error=?, updated_at=NOW() WHERE server_key=?",
                (count, bool(row["window_expired"]), error_code, self.server_key),
            )
            return "closed"


def update_worker_heartbeat(storage, worker_id: str, *, status: str = "running", metadata: dict | None = None) -> None:
    if getattr(storage, "dialect", "sqlite") != "postgresql":
        return
    with storage.connection(write=True) as conn:
        conn.execute(
            "INSERT INTO worker_health(worker_id, pid, status, last_heartbeat, metadata_json) "
            "VALUES(?, ?, ?, NOW(), ?) "
            "ON CONFLICT (worker_id) DO UPDATE SET pid=EXCLUDED.pid, status=EXCLUDED.status, "
            "last_heartbeat=NOW(), metadata_json=EXCLUDED.metadata_json",
            (worker_id, os.getpid(), status, json.dumps(metadata or {}, sort_keys=True)),
        )


def compute_ops_summary(storage, *, window_hours: int = 1, max_samples: int = 1000) -> dict:
    """Bounded PG aggregation for GET /ops/summary (T23.4) — no PII, no high-cardinality task_id labels."""
    window_hours = max(1, min(24, int(window_hours)))
    max_samples = max(1, min(1000, int(max_samples)))
    if getattr(storage, "dialect", "sqlite") != "postgresql":
        return {"storage": "sqlite_lite", "window_hours": window_hours, "note": "PG ops aggregation requires formal PostgreSQL mode."}
    with storage.connection() as conn:
        jobs = conn.execute(
            "SELECT status, COUNT(*) AS n FROM task_jobs "
            "WHERE created_at >= NOW() - (? * INTERVAL '1 hour') GROUP BY status",
            (window_hours,),
        ).fetchall()
        oldest_ready = conn.execute(
            "SELECT EXTRACT(EPOCH FROM (NOW() - MIN(created_at))) AS age_s FROM task_jobs WHERE status='ready'"
        ).fetchone()["age_s"]
        submissions = conn.execute(
            "SELECT COUNT(*) AS n FROM turn_submissions WHERE created_at >= NOW() - (? * INTERVAL '1 hour')",
            (window_hours,),
        ).fetchone()["n"]
        slots = [dict(r) for r in conn.execute("SELECT server_key, state, slot_epoch, boot_id, last_reason FROM model_runtime_slots").fetchall()]
        breakers = [dict(r) for r in conn.execute("SELECT server_key, state, failure_count, last_error FROM provider_circuit_breakers").fetchall()]
        workers = [
            dict(r) for r in conn.execute(
                "SELECT worker_id, status, EXTRACT(EPOCH FROM (NOW() - last_heartbeat)) AS stale_s FROM worker_health"
            ).fetchall()
        ]
        lat_rows = conn.execute(
            "SELECT EXTRACT(EPOCH FROM (updated_at - created_at)) * 1000.0 AS ms "
            "FROM task_jobs WHERE status IN ('succeeded','failed','cancelled') "
            "AND created_at >= NOW() - (? * INTERVAL '1 hour') ORDER BY created_at DESC LIMIT ?",
            (window_hours, max_samples),
        ).fetchall()
    latencies = sorted(float(r["ms"]) for r in lat_rows if r["ms"] is not None)

    def _pct(vals, p):
        if not vals:
            return None
        idx = min(len(vals) - 1, max(0, int(round((p / 100.0) * (len(vals) - 1)))))
        return round(vals[idx], 2)

    return {
        "window_hours": window_hours,
        "sample_limit": max_samples,
        "submissions_count": int(submissions),
        "jobs_by_status": {r["status"]: int(r["n"]) for r in jobs},
        "oldest_ready_age_s": round(float(oldest_ready), 2) if oldest_ready is not None else 0.0,
        "run_latency_ms": {"n": len(latencies), "p50": _pct(latencies, 50), "p95": _pct(latencies, 95)},
        "inference_slots": slots,
        "circuit_breakers": breakers,
        "workers": workers,
    }
