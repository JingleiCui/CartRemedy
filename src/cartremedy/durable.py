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
