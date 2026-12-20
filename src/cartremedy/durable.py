"""Durable task leases (fencing tokens) and crash-safe startup reconciliation."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
import json
import re
from uuid import uuid4

from .runtime.state import TaskState
from .storage import Conflict


def redact_dsn(dsn: str) -> str:
    """Mask password in database URLs before printing or logging."""
    return re.sub(r"://([^:/@]+):([^@]+)@", r"://\1:***@", dsn)


@dataclass(frozen=True)
class Lease:
    task_id: str
    worker_id: str
    fencing_epoch: int
    lease_until: str


class LeaseManager:
    def __init__(self, storage, *, clock=lambda: datetime.now(UTC)):
        self.storage = storage
        self.clock = clock

    def claim(self, task_id: str, worker_id: str, *, ttl_seconds: int = 30) -> Lease | None:
        now = self.clock()
        now_iso = now.isoformat()
        until_iso = (now + timedelta(seconds=ttl_seconds)).isoformat()
        with self.storage.connection(write=True) as conn:
            row = conn.execute(
                "SELECT lease_owner, lease_until, fencing_epoch FROM task_leases WHERE task_id = ?",
                (task_id,),
            ).fetchone()
            if row is None:
                conn.execute(
                    "INSERT INTO task_leases VALUES (?, ?, ?, 1, ?)",
                    (task_id, worker_id, until_iso, now_iso),
                )
                return Lease(task_id=task_id, worker_id=worker_id, fencing_epoch=1, lease_until=until_iso)
            if row["lease_until"] > now_iso and row["lease_owner"] != worker_id:
                return None
            next_epoch = int(row["fencing_epoch"]) + 1
            changed = conn.execute(
                "UPDATE task_leases SET lease_owner = ?, lease_until = ?, fencing_epoch = ?, updated_at = ? "
                "WHERE task_id = ? AND fencing_epoch = ?",
                (worker_id, until_iso, next_epoch, now_iso, task_id, row["fencing_epoch"]),
            )
            if changed.rowcount != 1:
                return None
            return Lease(task_id=task_id, worker_id=worker_id, fencing_epoch=next_epoch, lease_until=until_iso)

    def heartbeat(self, lease: Lease, *, ttl_seconds: int = 30) -> Lease | None:
        now = self.clock()
        until_iso = (now + timedelta(seconds=ttl_seconds)).isoformat()
        with self.storage.connection(write=True) as conn:
            changed = conn.execute(
                "UPDATE task_leases SET lease_until = ?, updated_at = ? "
                "WHERE task_id = ? AND lease_owner = ? AND fencing_epoch = ?",
                (until_iso, now.isoformat(), lease.task_id, lease.worker_id, lease.fencing_epoch),
            )
            if changed.rowcount != 1:
                return None
            return Lease(
                task_id=lease.task_id, worker_id=lease.worker_id,
                fencing_epoch=lease.fencing_epoch, lease_until=until_iso,
            )

    def verify_fence(self, conn, lease: Lease) -> None:
        row = conn.execute(
            "SELECT lease_owner, fencing_epoch, lease_until FROM task_leases WHERE task_id = ?",
            (lease.task_id,),
        ).fetchone()
        if (
            row is None
            or row["lease_owner"] != lease.worker_id
            or int(row["fencing_epoch"]) != lease.fencing_epoch
            or row["lease_until"] <= self.clock().isoformat()
        ):
            raise Conflict("fenced_worker")

    def release(self, lease: Lease) -> bool:
        with self.storage.connection(write=True) as conn:
            changed = conn.execute(
                "DELETE FROM task_leases WHERE task_id = ? AND lease_owner = ? AND fencing_epoch = ?",
                (lease.task_id, lease.worker_id, lease.fencing_epoch),
            )
            return changed.rowcount == 1


def reconcile_and_recover(storage) -> dict:
    """Scan non-terminal tasks after restart without disturbing active PG leases: preserve committed receipts as partial, pause waiting tasks, requeue expired PG jobs, and fail retry-exhausted jobs."""
    reconciled_receipts: list[str] = []
    interrupted_to_partial: list[str] = []
    paused_waiting: list[str] = []
    requeued_jobs: list[str] = []
    exhausted_jobs: list[str] = []
    active_skipped: list[str] = []
    is_pg = getattr(storage, "dialect", "sqlite") == "postgresql"

    if is_pg:
        queue = PgJobQueue(storage)
        requeued_jobs = queue.requeue_expired_running()
        exhausted_jobs = queue.fail_exhausted_running()

    with storage.connection(write=True) as conn:
        active_pg_tasks: set[str] = set()
        if is_pg:
            # Never disturb tasks with a live, unexpired PG worker lease or a ready job waiting for a worker
            live_rows = conn.execute(
                "SELECT DISTINCT task_id FROM task_jobs "
                "WHERE (status = 'running' AND lease_until > NOW()) OR status = 'ready'"
            ).fetchall()
            active_pg_tasks = {str(r["task_id"]) for r in live_rows}

        rows = conn.execute(
            "SELECT id, session_id, revision, status, state FROM tasks "
            "WHERE status IN ('running', 'verifying', 'waiting_approval', 'waiting_user')"
        ).fetchall()
        for row in rows:
            task = TaskState.model_validate_json(row["state"])
            if task.id in active_pg_tasks:
                active_skipped.append(task.id)
                continue
            if row["status"] in ("waiting_approval", "waiting_user"):
                conn.execute("DELETE FROM task_leases WHERE task_id = ?", (task.id,))
                paused_waiting.append(task.id)
                continue

            receipts = conn.execute(
                "SELECT r.id, r.proposal_id FROM receipts r JOIN proposals p ON p.id = r.proposal_id "
                "WHERE p.task_id = ?",
                (task.id,),
            ).fetchall()
            if receipts:
                completed = list(dict.fromkeys([*task.completed_steps, *(r["proposal_id"] for r in receipts)]))
                new_status = "partial"
                updated = task.model_copy(update={
                    "status": new_status,
                    "completed_steps": completed,
                    "pending_approval": None,
                })
                storage._checkpoint(
                    conn, row, updated, uuid4().hex, "task_reconciled",
                    {
                        "receipt_ids": [r["id"] for r in receipts],
                        "status": new_status,
                        "requires_independent_verification": True,
                    },
                )
                conn.execute("DELETE FROM task_leases WHERE task_id = ?", (task.id,))
                reconciled_receipts.append(task.id)
            else:
                updated = task.model_copy(update={"status": "partial"})
                storage._checkpoint(
                    conn, row, updated, uuid4().hex, "task_interrupted",
                    {"reason": "process_restarted_or_orphan", "recoverable": True},
                )
                conn.execute("DELETE FROM task_leases WHERE task_id = ?", (task.id,))
                interrupted_to_partial.append(task.id)

    return {
        "reconciled_receipts": reconciled_receipts,
        "interrupted_to_partial": interrupted_to_partial,
        "paused_waiting": paused_waiting,
        "requeued_jobs": requeued_jobs,
        "exhausted_jobs": exhausted_jobs,
        "active_skipped": active_skipped,
    }


@dataclass(frozen=True)
class ClaimedJob:
    job_id: str
    task_id: str
    session_id: str
    worker_id: str
    fencing_epoch: int
    attempt_count: int
    task_revision: int
    input_data: dict


class PgJobQueue:
    """PostgreSQL durable job queue using DB clock, FOR UPDATE SKIP LOCKED, monotonic fencing_epoch, and atomic effect+receipt+outbox."""

    def __init__(self, storage):
        self.storage = storage

    def enqueue(
        self,
        task_id: str,
        session_id: str,
        *,
        dedup_key: str,
        input_data: dict | None = None,
        priority: int = 0,
        task_revision: int = 0,
        max_attempts: int = 3,
    ) -> str:
        with self.storage.connection(write=True) as conn:
            return self._enqueue(conn, task_id, session_id, dedup_key, input_data, priority, task_revision, max_attempts)

    @staticmethod
    def _enqueue(conn, task_id, session_id, dedup_key, input_data, priority, task_revision, max_attempts):
        encoded = json.dumps(input_data or {}, ensure_ascii=False, sort_keys=True)
        conn.execute(
            "INSERT INTO task_jobs(id, task_id, session_id, priority, status, max_attempts, task_revision, input_json, dedup_key) "
            "VALUES (?, ?, ?, ?, 'ready', ?, ?, ?, ?) ON CONFLICT (dedup_key) DO NOTHING",
            (uuid4().hex, task_id, session_id, priority, max_attempts, task_revision, encoded, dedup_key),
        )
        row = conn.execute("SELECT id, task_id, session_id, input_json FROM task_jobs WHERE dedup_key = ?", (dedup_key,)).fetchone()
        if row["task_id"] != task_id or row["session_id"] != session_id or json.loads(row["input_json"]) != (input_data or {}):
            raise Conflict("job_dedup_conflict")
        return str(row["id"])

    def start_turn(self, task, principal, event_id, payload, input_data, intent_delta=None):
        with self.storage.connection(write=True) as conn:
            row = self.storage._task(conn, task.id, principal)
            if row is None or row["session_id"] != task.session_id:
                raise Conflict("task_missing")
            task = self.storage._checkpoint(conn, row, task, event_id, "turn_started", payload)
            if intent_delta is not None:
                self.storage._append(conn, row, uuid4().hex, "intent_updated", intent_delta, allow_duplicate=False)
            job_id = self._enqueue(conn, task.id, task.session_id, f"turn:{task.id}:0", input_data, 0, task.revision, 3)
            return task, job_id

    def admit_turn_atomic(
        self,
        *,
        session_id: str,
        principal,
        idempotency_key: str | None,
        request_digest: str,
        build_state_fn,
        parent_supersede_fn=None,
        check_capacity: bool = True,
    ) -> tuple[str, object, str | None, object | None]:
        """T23.5: Single atomic PG transaction for idempotency check, capacity check, parent supersede, task creation, checkpoint, job enqueue, and turn_submissions insert."""
        from .runtime_control import check_pg_admission_capacity, check_turn_submission_idempotency

        with self.storage.connection(write=True) as conn:
            conn.execute("SELECT pg_advisory_xact_lock(hashtextextended('cartremedy:admission', 0))")
            if idempotency_key:
                existing_tid = check_turn_submission_idempotency(
                    conn,
                    tenant_id=principal.tenant_id,
                    actor_id=principal.actor_id,
                    session_id=session_id,
                    idempotency_key=idempotency_key,
                    request_digest=request_digest,
                )
                if existing_tid is not None:
                    return "existing", existing_tid, None, None
            if check_capacity:
                check_pg_admission_capacity(conn, tenant_id=principal.tenant_id, actor_id=principal.actor_id, kind="turn")
            parent = parent_supersede_fn(conn) if parent_supersede_fn is not None else None
            from cartremedy.runtime.state import TaskState
            task_id = uuid4().hex
            initial = TaskState(id=task_id, session_id=session_id)
            conn.execute(
                "INSERT INTO tasks(id, session_id, revision, status, state) VALUES (?, ?, ?, ?, ?)",
                (initial.id, session_id, initial.revision, initial.status, initial.model_dump_json()),
            )
            plan_bundle = build_state_fn(conn, initial, parent)
            task = plan_bundle["task"]
            user_id = plan_bundle["user_id"]
            turn_start_payload = plan_bundle["turn_start_payload"]
            intent_payload = plan_bundle.get("intent_payload")
            immediate_result = plan_bundle.get("immediate_result")
            clarification_payload = plan_bundle.get("clarification_payload")
            job_input = plan_bundle.get("job_input")

            row = self.storage._task(conn, task.id, principal)
            if row is None or row["session_id"] != session_id:
                raise Conflict("task_missing")
            task = self.storage._checkpoint(conn, row, task, user_id, "turn_started", turn_start_payload)
            if intent_payload is not None:
                self.storage._append(conn, row, uuid4().hex, "intent_updated", intent_payload, allow_duplicate=False)
            if clarification_payload is not None:
                self.storage._append(conn, row, uuid4().hex, "clarification_requested", clarification_payload, allow_duplicate=False)

            job_id = None
            if immediate_result is not None:
                row = self.storage._task(conn, task.id, principal)
                task = self.storage._checkpoint(
                    conn, row, task.model_copy(update={"status": immediate_result.status}),
                    uuid4().hex, "turn_complete", immediate_result.model_dump(mode="json"),
                )
            else:
                job_id = self._enqueue(conn, task.id, session_id, f"turn:{task.id}:0", job_input, 0, task.revision, 3)

            if idempotency_key:
                conn.execute(
                    "INSERT INTO turn_submissions(tenant_id, actor_id, session_id, idempotency_key, request_digest, task_id) "
                    "VALUES(?, ?, ?, ?, ?, ?)",
                    (principal.tenant_id, principal.actor_id, session_id, idempotency_key, request_digest, task.id),
                )
            return "created", task, job_id, immediate_result

    def claim_next(self, worker_id: str, *, ttl_seconds: int = 30) -> ClaimedJob | None:
        with self.storage.connection(write=True) as conn:
            row = conn.execute(
                "SELECT id, task_id, session_id, fencing_epoch, attempt_count, task_revision, input_json "
                "FROM task_jobs "
                "WHERE ((status = 'ready' AND available_at <= NOW()) "
                "    OR (status = 'running' AND lease_until <= NOW() AND attempt_count < max_attempts)) "
                # Fail closed: unknown/missing kinds stay ready with original bytes for manual recovery.
                "  AND (input_json::jsonb->>'kind') IN ('turn', 'apply_proposal', 'lab_experiment') "
                "ORDER BY priority DESC, available_at ASC "
                "FOR UPDATE SKIP LOCKED LIMIT 1"
            ).fetchone()
            if row is None:
                return None
            next_epoch = int(row["fencing_epoch"]) + 1
            next_attempt = int(row["attempt_count"]) + 1
            conn.execute(
                "UPDATE task_jobs SET status = 'running', lease_owner = ?, "
                "lease_until = NOW() + make_interval(secs => ?), fencing_epoch = ?, attempt_count = ?, updated_at = NOW() "
                "WHERE id = ?",
                (worker_id, ttl_seconds, next_epoch, next_attempt, row["id"]),
            )
            return ClaimedJob(
                job_id=row["id"], task_id=row["task_id"], session_id=row["session_id"],
                worker_id=worker_id, fencing_epoch=next_epoch, attempt_count=next_attempt,
                task_revision=int(row["task_revision"]), input_data=json.loads(row["input_json"]),
            )

    def heartbeat(self, job: ClaimedJob, *, ttl_seconds: int = 30) -> bool:
        with self.storage.connection(write=True) as conn:
            changed = conn.execute(
                "UPDATE task_jobs SET lease_until = NOW() + make_interval(secs => ?), updated_at = NOW() "
                "WHERE id = ? AND status = 'running' AND lease_owner = ? AND fencing_epoch = ? AND lease_until > NOW()",
                (ttl_seconds, job.job_id, job.worker_id, job.fencing_epoch),
            )
            return changed.rowcount == 1

    def pause(self, job: ClaimedJob, new_status: str) -> bool:
        if new_status not in ("waiting_approval", "waiting_user", "effect_unknown", "cancelled", "partial", "failed"):
            raise ValueError(f"Unsupported pause status: {new_status}")
        with self.storage.connection(write=True) as conn:
            changed = conn.execute(
                "UPDATE task_jobs SET status = ?, lease_owner = NULL, lease_until = NULL, updated_at = NOW() "
                "WHERE id = ? AND lease_owner = ? AND fencing_epoch = ? AND status = 'running' AND lease_until > NOW()",
                (new_status, job.job_id, job.worker_id, job.fencing_epoch),
            )
            return changed.rowcount == 1

    def complete(self, job: ClaimedJob, final_status: str = "succeeded") -> bool:
        mapped = {
            "succeeded": "succeeded",
            "partial": "partial",
            "waiting_approval": "waiting_approval",
            "waiting_user": "waiting_user",
            "effect_unknown": "effect_unknown",
            "cancelled": "cancelled",
            "budget_exhausted": "failed",
            "failed": "failed",
        }.get(final_status, "failed")
        with self.storage.connection(write=True) as conn:
            changed = conn.execute(
                "UPDATE task_jobs SET status = ?, lease_owner = NULL, lease_until = NULL, updated_at = NOW() "
                "WHERE id = ? AND lease_owner = ? AND fencing_epoch = ? AND status = 'running' AND lease_until > NOW()",
                (mapped, job.job_id, job.worker_id, job.fencing_epoch),
            )
            return changed.rowcount == 1

    def get_job(self, job_id: str) -> dict | None:
        with self.storage.connection() as conn:
            row = conn.execute(
                "SELECT id, task_id, session_id, status, lease_owner, fencing_epoch, attempt_count, input_json "
                "FROM task_jobs WHERE id = ?",
                (job_id,),
            ).fetchone()
            return dict(row) if row is not None else None

    def cancel_task_jobs(self, task_id: str, principal) -> str | None:
        with self.storage.connection(write=True) as conn:
            row = self.storage._task(conn, task_id, principal)
            if row is None:
                return None
            changed = conn.execute(
                "UPDATE task_jobs SET status = 'cancelled', lease_owner = NULL, lease_until = NULL, updated_at = NOW() "
                "WHERE task_id = ? AND status IN ('ready', 'running')",
                (task_id,),
            )
            if not changed.rowcount:
                return None
            row = self.storage._task(conn, task_id, principal)
            state = TaskState.model_validate_json(row["state"])
            intent = conn.execute(
                "SELECT 1 FROM events WHERE task_id = ? AND type = 'operation_intent' LIMIT 1",
                (task_id,),
            ).fetchone()
            payload = {"cancelled_jobs": changed.rowcount}
            if intent:
                payload.update({"status": "effect_unknown", "manual_action_required": True})
                state = state.model_copy(update={"status": "partial", "pending_approval": None})
                self.storage._checkpoint(conn, row, state, uuid4().hex, "effect_unknown", payload)
                return "effect_unknown"
            state = state.model_copy(update={"status": "cancelled", "pending_approval": None})
            self.storage._checkpoint(conn, row, state, uuid4().hex, "task_cancelled", payload)
            return "cancelling"

    def fail_orphaned_turns(self) -> int:
        with self.storage.connection(write=True) as conn:
            rows = conn.execute(
                "SELECT t.* FROM tasks t WHERE t.status = 'running' "
                "AND NOT EXISTS (SELECT 1 FROM task_jobs j WHERE j.task_id = t.id) "
                "FOR UPDATE OF t SKIP LOCKED"
            ).fetchall()
            for row in rows:
                state = TaskState.model_validate_json(row["state"]).model_copy(update={"status": "failed"})
                self.storage._checkpoint(conn, row, state, uuid4().hex, "turn_complete",
                                         {"status": "failed", "error": "missing_durable_job"})
            return len(rows)

    @staticmethod
    def verify_fence(conn, job: ClaimedJob) -> None:
        row = conn.execute(
            "SELECT status, lease_owner, fencing_epoch, (lease_until > NOW()) AS live "
            "FROM task_jobs WHERE id = ? FOR UPDATE",
            (job.job_id,),
        ).fetchone()
        if (
            row is None
            or row["status"] != "running"
            or row["lease_owner"] != job.worker_id
            or int(row["fencing_epoch"]) != job.fencing_epoch
            or not bool(row["live"])
        ):
            raise Conflict("fenced_worker")

    def commit_fenced_effect(
        self,
        job: ClaimedJob,
        *,
        effect_fn,
        receipt_id: str,
        proposal_id: str,
        idempotency_key: str,
        outbox_topic: str,
        outbox_dedup_key: str,
        args_digest: str | None = None,
    ) -> dict:
        """Atomically verify owner/epoch/expiry in PG, check idempotency BEFORE executing effect_fn, persist receipt + outbox, and complete job."""
        with self.storage.connection(write=True) as conn:
            self.verify_fence(conn, job)
            existing = conn.execute(
                "SELECT id, proposal_id, result FROM receipts WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
            if existing is not None:
                prior_result = json.loads(existing["result"])
                if args_digest is not None and prior_result.get("args_digest") not in (None, args_digest):
                    raise Conflict("idempotency_conflict")
                if existing["proposal_id"] != proposal_id:
                    raise Conflict("idempotency_conflict")
                conn.execute(
                    "UPDATE task_jobs SET status = 'succeeded', lease_owner = NULL, lease_until = NULL, updated_at = NOW() "
                    "WHERE id = ?",
                    (job.job_id,),
                )
                return prior_result
            effect_result = effect_fn(conn)
            if args_digest is not None and isinstance(effect_result, dict) and "args_digest" not in effect_result:
                effect_result = {**effect_result, "args_digest": args_digest}
            conn.execute(
                "INSERT INTO receipts(id, proposal_id, idempotency_key, result) VALUES (?, ?, ?, ?)",
                (receipt_id, proposal_id, idempotency_key, json.dumps(effect_result, ensure_ascii=False)),
            )
            conn.execute(
                "INSERT INTO outbox_events(id, topic, dedup_key, payload) VALUES (?, ?, ?, ?) "
                "ON CONFLICT (dedup_key) DO NOTHING",
                (uuid4().hex, outbox_topic, outbox_dedup_key, json.dumps(effect_result, ensure_ascii=False)),
            )
            conn.execute(
                "UPDATE task_jobs SET status = 'succeeded', lease_owner = NULL, lease_until = NULL, updated_at = NOW() "
                "WHERE id = ?",
                (job.job_id,),
            )
            return effect_result

    def requeue_expired_running(self) -> list[str]:
        """Re-queue crashed/expired running jobs automatically; never touch waiting_approval/waiting_user."""
        with self.storage.connection(write=True) as conn:
            rows = conn.execute(
                "UPDATE task_jobs SET status = 'ready', lease_owner = NULL, lease_until = NULL, "
                "available_at = NOW(), updated_at = NOW() "
                "WHERE status = 'running' AND lease_until <= NOW() AND attempt_count < max_attempts "
                "RETURNING id"
            ).fetchall()
        return [str(r["id"]) for r in rows]

    def fail_exhausted_running(self) -> list[str]:
        """Mark expired running jobs that exhausted max_attempts as failed so they reach an explicit terminal state."""
        with self.storage.connection(write=True) as conn:
            rows = conn.execute(
                "UPDATE task_jobs SET status = 'failed', lease_owner = NULL, lease_until = NULL, updated_at = NOW() "
                "WHERE status = 'running' AND lease_until <= NOW() AND attempt_count >= max_attempts "
                "RETURNING id"
            ).fetchall()
        return [str(r["id"]) for r in rows]

    def fenced_append_event(self, job: ClaimedJob, principal, event_id: str, kind: str, payload: dict) -> None:
        with self.storage.connection(write=True) as conn:
            self.verify_fence(conn, job)
            row = self.storage._task(conn, job.task_id, principal)
            if row is None:
                raise Conflict("task_missing")
            self.storage._append(conn, row, event_id, kind, payload, allow_duplicate=False)

    def fenced_checkpoint(self, job: ClaimedJob, task: TaskState, principal, event_id: str, kind: str, payload: dict) -> TaskState:
        with self.storage.connection(write=True) as conn:
            self.verify_fence(conn, job)
            row = self.storage._task(conn, job.task_id, principal)
            if row is None or task.id != job.task_id or task.session_id != job.session_id:
                raise Conflict("task_missing")
            return self.storage._checkpoint(conn, row, task, event_id, kind, payload)
