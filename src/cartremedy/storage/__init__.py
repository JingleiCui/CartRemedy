"""SQLite storage for actor-scoped sessions and atomic task checkpoints."""

from contextlib import contextmanager
from datetime import UTC, datetime
import json
from pathlib import Path
import sqlite3
from uuid import uuid4

from cartremedy.runtime.state import Event, Principal, Session, TaskState


class Conflict(RuntimeError):
    pass


class Missing(LookupError):
    pass


SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    actor_id TEXT NOT NULL,
    role TEXT NOT NULL,
    tenant_id TEXT NOT NULL,
    profile TEXT NOT NULL,
    state_version INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(id),
    revision INTEGER NOT NULL,
    status TEXT NOT NULL,
    state TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(id),
    task_id TEXT NOT NULL REFERENCES tasks(id),
    seq INTEGER NOT NULL,
    type TEXT NOT NULL,
    timestamp TEXT NOT NULL,
    payload TEXT NOT NULL,
    trace_id TEXT NOT NULL,
    UNIQUE (session_id, seq)
);
CREATE TABLE IF NOT EXISTS checkpoints (
    task_id TEXT PRIMARY KEY REFERENCES tasks(id),
    revision INTEGER NOT NULL,
    state TEXT NOT NULL
);
"""

GOVERNANCE_SCHEMA = """
CREATE TABLE IF NOT EXISTS proposals (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(id),
    idempotency_key TEXT NOT NULL UNIQUE,
    digest TEXT NOT NULL,
    body TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS approvals (
    proposal_id TEXT PRIMARY KEY REFERENCES proposals(id),
    decision TEXT NOT NULL CHECK (decision IN ('approved', 'rejected')),
    decided_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS receipts (
    id TEXT PRIMARY KEY,
    proposal_id TEXT NOT NULL UNIQUE REFERENCES proposals(id),
    idempotency_key TEXT NOT NULL UNIQUE,
    result TEXT NOT NULL
);
"""


MEMORY_SCHEMA = """
CREATE TABLE IF NOT EXISTS memories (
    tenant_id TEXT NOT NULL,
    role TEXT NOT NULL,
    owner TEXT NOT NULL,
    key TEXT NOT NULL,
    value TEXT NOT NULL,
    expires_at TEXT,
    revision INTEGER NOT NULL,
    PRIMARY KEY (tenant_id, role, owner, key)
);
"""


RETAIL_SCHEMA = """
CREATE TABLE IF NOT EXISTS retail_state (
    kind TEXT NOT NULL,
    id TEXT NOT NULL,
    owner TEXT NOT NULL,
    revision INTEGER NOT NULL,
    body TEXT NOT NULL,
    PRIMARY KEY (kind,id)
);
CREATE TABLE IF NOT EXISTS cart_lines (
    owner TEXT NOT NULL,
    product_id TEXT NOT NULL,
    quantity INTEGER NOT NULL CHECK (quantity BETWEEN 1 AND 100),
    PRIMARY KEY (owner, product_id)
);
"""


EVENTS_SCHEMA = """
CREATE TABLE IF NOT EXISTS business_events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    id TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL,
    product_id TEXT NOT NULL,
    payload TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS subscriptions (
    id TEXT PRIMARY KEY,
    owner TEXT NOT NULL,
    product_id TEXT NOT NULL,
    condition TEXT NOT NULL,
    max_cents INTEGER,
    last_seq INTEGER NOT NULL,
    active INTEGER NOT NULL,
    last_match INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS notifications (
    id TEXT PRIMARY KEY,
    subscription_id TEXT NOT NULL REFERENCES subscriptions(id),
    business_event_id TEXT NOT NULL REFERENCES business_events(id),
    owner TEXT NOT NULL,
    product_id TEXT NOT NULL,
    payload TEXT NOT NULL,
    UNIQUE (subscription_id, business_event_id)
);
"""


CART_VERSION_SCHEMA = """
CREATE TABLE IF NOT EXISTS cart_versions (
    owner TEXT PRIMARY KEY,
    revision INTEGER NOT NULL
);
"""


KNOWLEDGE_SCHEMA = """
CREATE TABLE IF NOT EXISTS kb_documents (
    tenant_id TEXT NOT NULL,
    doc_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    owner TEXT,
    roles_json TEXT NOT NULL,
    source TEXT NOT NULL,
    format TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('building', 'active', 'superseded', 'deleted')),
    degraded_reason TEXT,
    created_at TEXT NOT NULL,
    PRIMARY KEY (tenant_id, doc_id, version)
);
CREATE TABLE IF NOT EXISTS kb_chunks (
    chunk_id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    doc_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    ordinal INTEGER NOT NULL,
    text TEXT NOT NULL,
    metadata_json TEXT NOT NULL,
    digest TEXT NOT NULL,
    vector_json TEXT NOT NULL,
    FOREIGN KEY (tenant_id, doc_id, version) REFERENCES kb_documents(tenant_id, doc_id, version)
);
CREATE INDEX IF NOT EXISTS idx_kb_chunks_doc ON kb_chunks(tenant_id, doc_id, version);
"""


LEASE_SCHEMA = """
CREATE TABLE IF NOT EXISTS task_leases (
    task_id TEXT PRIMARY KEY REFERENCES tasks(id),
    lease_owner TEXT NOT NULL,
    lease_until TEXT NOT NULL,
    fencing_epoch INTEGER NOT NULL DEFAULT 1,
    updated_at TEXT NOT NULL
);
"""


SKILL_CANDIDATES_SCHEMA = """
CREATE TABLE IF NOT EXISTS skill_candidates (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    role TEXT NOT NULL,
    name TEXT NOT NULL,
    version INTEGER NOT NULL,
    source_task_id TEXT NOT NULL,
    triggers_json TEXT NOT NULL,
    content TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('draft', 'regressed', 'active', 'rejected', 'revoked', 'legacy_unreviewed')),
    regression_report_json TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""


class Storage:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connection() as conn:
            conn.execute("PRAGMA journal_mode = WAL")
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            migrations = (
                SCHEMA, GOVERNANCE_SCHEMA, MEMORY_SCHEMA, RETAIL_SCHEMA,
                EVENTS_SCHEMA, CART_VERSION_SCHEMA, KNOWLEDGE_SCHEMA, LEASE_SCHEMA,
                SKILL_CANDIDATES_SCHEMA,
            )
            if version > len(migrations):
                raise RuntimeError(f"Unsupported state database version {version}")
            if version < len(migrations):
                conn.executescript("BEGIN IMMEDIATE;\n" + "".join(migrations[version:])
                                   + f"PRAGMA user_version = {len(migrations)};\nCOMMIT;")

    @contextmanager
    def connection(self, *, write=False):
        conn = sqlite3.connect(self.path, timeout=5, isolation_level=None)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON")
            if write:
                conn.execute("BEGIN IMMEDIATE")
            yield conn
            if write:
                conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    def create_session(self, principal: Principal, profile="basic") -> Session:
        session = Session(id=uuid4().hex, principal=principal, profile=profile, created_at=datetime.now(UTC))
        with self.connection(write=True) as conn:
            conn.execute(
                "INSERT INTO sessions (id, actor_id, role, tenant_id, profile, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (session.id, principal.actor_id, principal.role, principal.tenant_id, profile,
                 session.created_at.isoformat()),
            )
        return session

    @staticmethod
    def _session(conn, session_id, principal):
        return conn.execute(
            "SELECT id, profile, state_version, created_at FROM sessions "
            "WHERE id = ? AND actor_id = ? AND role = ? AND tenant_id = ?",
            (session_id, principal.actor_id, principal.role, principal.tenant_id),
        ).fetchone()

    def get_session(self, session_id, principal) -> Session | None:
        with self.connection() as conn:
            row = self._session(conn, session_id, principal)
        return Session(principal=principal, **dict(row)) if row else None

    def create_task(self, session_id, principal) -> TaskState:
        task = TaskState(id=uuid4().hex, session_id=session_id)
        with self.connection(write=True) as conn:
            if self._session(conn, session_id, principal) is None:
                raise Missing(session_id)
            conn.execute("INSERT INTO tasks VALUES (?, ?, ?, ?, ?)",
                         (task.id, session_id, task.revision, task.status, task.model_dump_json()))
        return task

    def get_task(self, task_id, principal) -> TaskState | None:
        with self.connection() as conn:
            row = self._task(conn, task_id, principal)
        return TaskState.model_validate_json(row["state"]) if row else None

    def latest_task(self, session_id, principal, *, exclude="") -> TaskState | None:
        with self.connection() as conn:
            if self._session(conn, session_id, principal) is None:
                return None
            row = conn.execute(
                "SELECT state FROM tasks WHERE session_id=? AND id<>? ORDER BY rowid DESC LIMIT 1",
                (session_id, exclude),
            ).fetchone()
        return TaskState.model_validate_json(row[0]) if row else None

    @staticmethod
    def _task(conn, task_id, principal):
        return conn.execute(
            "SELECT t.* FROM tasks t JOIN sessions s ON s.id = t.session_id "
            "WHERE t.id = ? AND s.actor_id = ? AND s.role = ? AND s.tenant_id = ?",
            (task_id, principal.actor_id, principal.role, principal.tenant_id),
        ).fetchone()

    def get_checkpoint(self, task_id, principal) -> TaskState | None:
        with self.connection() as conn:
            if self._task(conn, task_id, principal) is None:
                return None
            row = conn.execute("SELECT state FROM checkpoints WHERE task_id = ?", (task_id,)).fetchone()
        return TaskState.model_validate_json(row["state"]) if row else None

    def checkpoint(self, task: TaskState, principal: Principal, event_id: str, event_type: str,
                   payload: dict | None = None) -> TaskState:
        with self.connection(write=True) as conn:
            row = self._task(conn, task.id, principal)
            if row is None or row["session_id"] != task.session_id:
                raise Missing(task.id)
            return self._checkpoint(conn, row, task, event_id, event_type, payload)

    def _checkpoint(self, conn, row, task, event_id, event_type, payload=None):
        next_state = task.model_copy(update={"revision": task.revision + 1})
        encoded = next_state.model_dump_json()
        changed = conn.execute(
            "UPDATE tasks SET revision = ?, status = ?, state = ? WHERE id = ? AND revision = ?",
            (next_state.revision, next_state.status, encoded, task.id, task.revision),
        )
        if changed.rowcount != 1:
            raise Conflict("stale task revision")
        conn.execute(
            "INSERT INTO checkpoints VALUES (?, ?, ?) ON CONFLICT(task_id) DO UPDATE SET "
            "revision = excluded.revision, state = excluded.state",
            (task.id, next_state.revision, encoded),
        )
        self._append(conn, row, event_id, event_type, payload or {}, allow_duplicate=False)
        return next_state

    @staticmethod
    def _event(row) -> Event:
        value = dict(row)
        value["payload"] = json.loads(value["payload"])
        return Event(**value)

    def _append(self, conn, task, event_id, event_type, payload, *, allow_duplicate):
        prior = conn.execute("SELECT * FROM events WHERE id = ?", (event_id,)).fetchone()
        if prior is not None:
            event = self._event(prior)
            if allow_duplicate and (event.task_id, event.type, event.payload) == (task["id"], event_type, payload):
                return event
            raise Conflict("event id already assigned")
        next_seq = conn.execute(
            "UPDATE sessions SET state_version = state_version + 1 WHERE id = ? RETURNING state_version",
            (task["session_id"],),
        ).fetchone()[0]
        event = Event(id=event_id, session_id=task["session_id"], task_id=task["id"], seq=next_seq,
                      type=event_type, timestamp=datetime.now(UTC), payload=payload, trace_id=task["id"])
        conn.execute(
            "INSERT INTO events (id, session_id, task_id, seq, type, timestamp, payload, trace_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (event.id, event.session_id, event.task_id, event.seq, event.type, event.timestamp.isoformat(),
             json.dumps(event.payload, allow_nan=False), event.trace_id),
        )
        return event

    def append_event(self, task_id, principal, event_id, event_type, payload) -> Event:
        with self.connection(write=True) as conn:
            task = self._task(conn, task_id, principal)
            if task is None:
                raise Missing(task_id)
            return self._append(conn, task, event_id, event_type, payload, allow_duplicate=True)

    def trace(self, task_id, principal) -> list[Event]:
        with self.connection() as conn:
            if self._task(conn, task_id, principal) is None:
                raise Missing(task_id)
            return [self._event(row) for row in conn.execute(
                "SELECT * FROM events WHERE task_id=? ORDER BY seq", (task_id,),
            )]

    def recover_interrupted(self) -> int:
        with self.connection(write=True) as conn:
            rows = conn.execute("SELECT * FROM tasks WHERE status IN ('created', 'running', 'verifying')").fetchall()
            for row in rows:
                task = TaskState.model_validate_json(row["state"])
                self._checkpoint(conn, row, task.model_copy(update={"status": "partial"}), uuid4().hex,
                                 "interrupted", {"reason": "process_restarted"})
        return len(rows)

    def events(self, session_id, principal, after=0) -> list[Event]:
        with self.connection() as conn:
            if self._session(conn, session_id, principal) is None:
                raise Missing(session_id)
            return [self._event(row) for row in conn.execute(
                "SELECT * FROM events WHERE session_id = ? AND seq > ? ORDER BY seq", (session_id, after)
            )]
