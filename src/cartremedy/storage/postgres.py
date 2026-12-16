"""PostgreSQL persistence DDL & transactional multi-worker lease/CAS repository contract (T25)."""

from datetime import UTC, datetime, timedelta
import json
from typing import Any

from cartremedy.durable import Lease
from cartremedy.storage import Conflict

POSTGRES_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    actor_id TEXT NOT NULL,
    role TEXT NOT NULL,
    tenant_id TEXT NOT NULL,
    profile TEXT NOT NULL,
    state_version BIGINT NOT NULL DEFAULT 0,
    created_at TIMESTAMPTZ NOT NULL
);
CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(id),
    revision BIGINT NOT NULL,
    status TEXT NOT NULL,
    state JSONB NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(id),
    task_id TEXT NOT NULL REFERENCES tasks(id),
    seq BIGINT NOT NULL,
    type TEXT NOT NULL,
    timestamp TIMESTAMPTZ NOT NULL,
    payload JSONB NOT NULL,
    trace_id TEXT NOT NULL,
    UNIQUE (session_id, seq)
);
CREATE TABLE IF NOT EXISTS checkpoints (
    task_id TEXT PRIMARY KEY REFERENCES tasks(id),
    revision BIGINT NOT NULL,
    state JSONB NOT NULL
);
CREATE TABLE IF NOT EXISTS proposals (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(id),
    idempotency_key TEXT NOT NULL UNIQUE,
    digest TEXT NOT NULL,
    body JSONB NOT NULL
);
CREATE TABLE IF NOT EXISTS approvals (
    proposal_id TEXT PRIMARY KEY REFERENCES proposals(id),
    decision TEXT NOT NULL CHECK (decision IN ('approved', 'rejected')),
    decided_at TIMESTAMPTZ NOT NULL
);
CREATE TABLE IF NOT EXISTS receipts (
    id TEXT PRIMARY KEY,
    proposal_id TEXT NOT NULL UNIQUE REFERENCES proposals(id),
    idempotency_key TEXT NOT NULL UNIQUE,
    result JSONB NOT NULL
);
CREATE TABLE IF NOT EXISTS task_leases (
    task_id TEXT PRIMARY KEY REFERENCES tasks(id),
    lease_owner TEXT NOT NULL,
    lease_until TIMESTAMPTZ NOT NULL,
    fencing_epoch BIGINT NOT NULL DEFAULT 1,
    updated_at TIMESTAMPTZ NOT NULL
);
"""


class PostgresLeaseRepository:
    """Multi-worker PostgreSQL lease + fencing repository using SELECT ... FOR UPDATE."""

    def __init__(self, dsn: str):
        self.dsn = dsn

    def _connect(self):
        try:
            import psycopg
        except ImportError as exc:
            raise RuntimeError("Install psycopg[binary] to enable PostgreSQL profile") from exc
        return psycopg.connect(self.dsn)

    def migrate(self) -> None:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(POSTGRES_SCHEMA_SQL)
            conn.commit()

    def claim(self, task_id: str, worker_id: str, *, ttl_seconds: int = 30) -> Lease | None:
        now = datetime.now(UTC)
        until = now + timedelta(seconds=ttl_seconds)
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT lease_owner, lease_until, fencing_epoch FROM task_leases "
                    "WHERE task_id = %s FOR UPDATE",
                    (task_id,),
                )
                row = cur.fetchone()
                if row is None:
                    cur.execute(
                        "INSERT INTO task_leases VALUES (%s, %s, %s, 1, %s)",
                        (task_id, worker_id, until, now),
                    )
                    conn.commit()
                    return Lease(task_id=task_id, worker_id=worker_id, fencing_epoch=1, lease_until=until.isoformat())
                owner, lease_until, epoch = row
                if lease_until > now and owner != worker_id:
                    conn.rollback()
                    return None
                next_epoch = int(epoch) + 1
                cur.execute(
                    "UPDATE task_leases SET lease_owner = %s, lease_until = %s, fencing_epoch = %s, updated_at = %s "
                    "WHERE task_id = %s AND fencing_epoch = %s",
                    (worker_id, until, next_epoch, now, task_id, epoch),
                )
                conn.commit()
                return Lease(task_id=task_id, worker_id=worker_id, fencing_epoch=next_epoch, lease_until=until.isoformat())

    def commit_receipt_with_fence(self, lease: Lease, receipt_id: str, proposal_id: str,
                                  idempotency_key: str, result: dict[str, Any]) -> None:
        now = datetime.now(UTC)
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT lease_owner, lease_until, fencing_epoch FROM task_leases "
                    "WHERE task_id = %s FOR UPDATE",
                    (lease.task_id,),
                )
                row = cur.fetchone()
                if row is None or row[0] != lease.worker_id or row[1] <= now or int(row[2]) != lease.fencing_epoch:
                    conn.rollback()
                    raise Conflict("fenced_worker")
                cur.execute(
                    "INSERT INTO receipts(id, proposal_id, idempotency_key, result) VALUES (%s, %s, %s, %s::jsonb) "
                    "ON CONFLICT (idempotency_key) DO NOTHING",
                    (receipt_id, proposal_id, idempotency_key, json.dumps(result)),
                )
            conn.commit()
