"""Durable task leases (fencing tokens) and crash-safe startup reconciliation."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
import json
from uuid import uuid4

from .runtime.state import TaskState
from .storage import Conflict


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
    """Scan non-terminal tasks after restart: reconcile committed receipts, pause waiting tasks, mark interrupted running tasks partial."""
    reconciled_receipts: list[str] = []
    interrupted_to_partial: list[str] = []
    paused_waiting: list[str] = []

    with storage.connection(write=True) as conn:
        rows = conn.execute(
            "SELECT id, session_id, revision, status, state FROM tasks "
            "WHERE status IN ('running', 'verifying', 'waiting_approval', 'waiting_user')"
        ).fetchall()
        for row in rows:
            task = TaskState.model_validate_json(row["state"])
            if row["status"] in ("waiting_approval", "waiting_user"):
                # Never auto-execute tasks waiting for human approval/input; release any stale lease.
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
                has_open_other = any(s.status == "pending" for s in task.plan)
                new_status = "partial" if has_open_other else "succeeded"
                updated = task.model_copy(update={
                    "status": new_status,
                    "completed_steps": completed,
                    "pending_approval": None,
                })
                storage._checkpoint(
                    conn, row, updated, uuid4().hex, "task_reconciled",
                    {"receipt_ids": [r["id"] for r in receipts], "status": new_status},
                )
                conn.execute("DELETE FROM task_leases WHERE task_id = ?", (task.id,))
                reconciled_receipts.append(task.id)
            else:
                updated = task.model_copy(update={"status": "partial"})
                storage._checkpoint(
                    conn, row, updated, uuid4().hex, "task_interrupted",
                    {"reason": "process_restarted", "recoverable": True},
                )
                conn.execute("DELETE FROM task_leases WHERE task_id = ?", (task.id,))
                interrupted_to_partial.append(task.id)

    return {
        "reconciled_receipts": reconciled_receipts,
        "interrupted_to_partial": interrupted_to_partial,
        "paused_waiting": paused_waiting,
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
        job_id = uuid4().hex
        with self.storage.connection(write=True) as conn:
            conn.execute(
                "INSERT INTO task_jobs(id, task_id, session_id, priority, status, max_attempts, task_revision, input_json, dedup_key) "
                "VALUES (?, ?, ?, ?, 'ready', ?, ?, ?, ?) ON CONFLICT (dedup_key) DO NOTHING",
                (job_id, task_id, session_id, priority, max_attempts, task_revision,
                 json.dumps(input_data or {}, ensure_ascii=False), dedup_key),
            )
            row = conn.execute("SELECT id FROM task_jobs WHERE dedup_key = ?", (dedup_key,)).fetchone()
        return str(row["id"])

    def claim_next(self, worker_id: str, *, ttl_seconds: int = 30) -> ClaimedJob | None:
        with self.storage.connection(write=True) as conn:
            row = conn.execute(
                "SELECT id, task_id, session_id, fencing_epoch, attempt_count, task_revision, input_json "
                "FROM task_jobs "
                "WHERE (status = 'ready' AND available_at <= NOW()) "
                "   OR (status = 'running' AND lease_until <= NOW() AND attempt_count < max_attempts) "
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
        if new_status not in ("waiting_approval", "waiting_user", "cancelled", "partial", "failed"):
            raise ValueError(f"Unsupported pause status: {new_status}")
        with self.storage.connection(write=True) as conn:
            changed = conn.execute(
                "UPDATE task_jobs SET status = ?, lease_owner = NULL, lease_until = NULL, updated_at = NOW() "
                "WHERE id = ? AND lease_owner = ? AND fencing_epoch = ?",
                (new_status, job.job_id, job.worker_id, job.fencing_epoch),
            )
            return changed.rowcount == 1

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
    ) -> dict:
        """Atomically verify owner/epoch/expiry in PG, run local business effect, persist receipt + outbox, and complete job."""
        with self.storage.connection(write=True) as conn:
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
            effect_result = effect_fn(conn)
            conn.execute(
                "INSERT INTO receipts(id, proposal_id, idempotency_key, result) VALUES (?, ?, ?, ?) "
                "ON CONFLICT (idempotency_key) DO NOTHING",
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
