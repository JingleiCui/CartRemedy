"""Formal PostgreSQL Storage (SQLAlchemy 2 + psycopg 3 + pgvector + Alembic) with full Storage compatibility."""

from contextlib import contextmanager
from datetime import UTC, datetime
import json
from typing import Any, Iterator
from uuid import uuid4

from sqlalchemy import create_engine
from sqlalchemy.pool import QueuePool

from cartremedy.durable import Lease
from cartremedy.runtime.state import Event, Principal, Session, TaskState
from cartremedy.storage import Conflict, Missing

DEFAULT_PG_URL = "postgresql+psycopg://cartremedy:cartremedy_dev_password@127.0.0.1:55432/cartremedy"


def _translate_qmarks(sql: str) -> str:
    """Replace SQLite '?' placeholders with psycopg '%s' safely outside quoted literals."""
    out: list[str] = []
    in_single = False
    in_double = False
    i = 0
    n = len(sql)
    while i < n:
        ch = sql[i]
        if ch == "'" and not in_double:
            in_single = not in_single
            out.append(ch)
        elif ch == '"' and not in_single:
            in_double = not in_double
            out.append(ch)
        elif ch == "?" and not in_single and not in_double:
            out.append("%s")
        elif ch == "%" and not in_single and not in_double:
            out.append("%%")
        else:
            out.append(ch)
        i += 1
    return "".join(out)


class PgRow:
    """Dual index/key row adapter compatible with sqlite3.Row."""

    def __init__(self, columns: tuple[str, ...], values: tuple[Any, ...]):
        self._columns = columns
        self._values = values
        self._map = dict(zip(columns, values))

    def __getitem__(self, key):
        if isinstance(key, int):
            return self._values[key]
        return self._map[key]

    def keys(self):
        return self._columns

    def __iter__(self):
        return iter(self._values)

    def __len__(self):
        return len(self._values)


class PgCursorAdapter:
    def __init__(self, cursor):
        self._cursor = cursor
        self._cols = tuple(desc[0] for desc in (cursor.description or ()))

    @property
    def rowcount(self) -> int:
        return self._cursor.rowcount

    def fetchone(self) -> PgRow | None:
        row = self._cursor.fetchone()
        return PgRow(self._cols, row) if row is not None else None

    def fetchall(self) -> list[PgRow]:
        return [PgRow(self._cols, row) for row in self._cursor.fetchall()]

    def __iter__(self) -> Iterator[PgRow]:
        for row in self._cursor.fetchall():
            yield PgRow(self._cols, row)


class PgConnectionAdapter:
    dialect = "postgresql"

    def __init__(self, raw_conn):
        self._raw = raw_conn

    def execute(self, sql: str, params=()) -> PgCursorAdapter:
        translated = _translate_qmarks(sql)
        cur = self._raw.cursor()
        cur.execute(translated, tuple(params) if params else None)
        return PgCursorAdapter(cur)


class PostgresStorage:
    """Formal PostgreSQL Storage implementing the full CartRemedy Storage contract."""

    dialect = "postgresql"

    def __init__(self, dsn: str = DEFAULT_PG_URL, *, pool_size: int = 10, max_overflow: int = 10):
        self.dsn = dsn
        sa_url = dsn if dsn.startswith("postgresql+psycopg://") else dsn.replace("postgresql://", "postgresql+psycopg://", 1)
        self.engine = create_engine(
            sa_url, poolclass=QueuePool, pool_size=pool_size, max_overflow=max_overflow, pool_pre_ping=True,
        )

    def check_health(self) -> str:
        with self.connection() as conn:
            row = conn.execute("SELECT version()").fetchone()
            return str(row[0]) if row else "unknown"

    def dispose(self) -> None:
        self.engine.dispose()

    @contextmanager
    def connection(self, *, write: bool = False):
        raw = self.engine.raw_connection()
        adapter = PgConnectionAdapter(raw)
        try:
            if not write:
                adapter.execute("SET TRANSACTION READ ONLY")
            yield adapter
            if write:
                raw.commit()
            else:
                raw.rollback()
        except Exception:
            raw.rollback()
            raise
        finally:
            raw.close()

    def create_session(self, principal: Principal, profile: str = "basic", *, backend: str = "retail") -> Session:
        with self.connection(write=True) as conn:
            return self._create_session(conn, principal, profile, backend=backend)

    @staticmethod
    def _create_session(conn, principal, profile, *, backend="retail"):
        session = Session(id=uuid4().hex, principal=principal, profile=profile, created_at=datetime.now(UTC))
        conn.execute(
            "INSERT INTO sessions(id, actor_id, role, tenant_id, profile, backend, state_version, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (session.id, principal.actor_id, principal.role, principal.tenant_id,
             session.profile, backend, 0, session.created_at.isoformat()),
        )
        return session


    @staticmethod
    def _session(conn, session_id: str, principal: Principal):
        return conn.execute(
            "SELECT * FROM sessions WHERE id = ? AND actor_id = ? AND role = ? AND tenant_id = ?",
            (session_id, principal.actor_id, principal.role, principal.tenant_id),
        ).fetchone()

    def get_session(self, session_id: str, principal: Principal) -> Session | None:
        with self.connection() as conn:
            row = self._session(conn, session_id, principal)
        if row is None:
            return None
        return Session(
            id=row["id"],
            principal=Principal(actor_id=row["actor_id"], role=row["role"], tenant_id=row["tenant_id"]),
            profile=row["profile"], state_version=int(row["state_version"]), created_at=row["created_at"],
        )

    def create_task(self, session_id: str, principal: Principal) -> TaskState:
        with self.connection(write=True) as conn:
            return self._create_task(conn, session_id, principal)

    def _create_task(self, conn, session_id, principal):
        if self._session(conn, session_id, principal) is None:
            raise Missing(session_id)
        task = TaskState(id=uuid4().hex, session_id=session_id)
        conn.execute(
            "INSERT INTO tasks(id, session_id, revision, status, state) VALUES (?, ?, ?, ?, ?)",
            (task.id, task.session_id, task.revision, task.status, task.model_dump_json()),
        )
        return task

    @staticmethod
    def _task(conn, task_id: str, principal: Principal):
        return conn.execute(
            "SELECT t.* FROM tasks t JOIN sessions s ON s.id = t.session_id "
            "WHERE t.id = ? AND s.actor_id = ? AND s.role = ? AND s.tenant_id = ?",
            (task_id, principal.actor_id, principal.role, principal.tenant_id),
        ).fetchone()

    def get_task(self, task_id: str, principal: Principal) -> TaskState | None:
        with self.connection() as conn:
            row = self._task(conn, task_id, principal)
        return TaskState.model_validate_json(row["state"]) if row is not None else None

    def latest_task(self, session_id: str, principal: Principal, *, exclude: str = "") -> TaskState | None:
        with self.connection() as conn:
            if self._session(conn, session_id, principal) is None:
                return None
            row = conn.execute(
                "SELECT state FROM tasks WHERE session_id = ? AND id <> ? ORDER BY seq DESC LIMIT 1",
                (session_id, exclude),
            ).fetchone()
        return TaskState.model_validate_json(row[0]) if row is not None else None

    def get_checkpoint(self, task_id: str, principal: Principal) -> TaskState | None:
        with self.connection() as conn:
            if self._task(conn, task_id, principal) is None:
                return None
            row = conn.execute("SELECT state FROM checkpoints WHERE task_id = ?", (task_id,)).fetchone()
        return TaskState.model_validate_json(row["state"]) if row is not None else None

    def checkpoint(self, task: TaskState, principal: Principal, event_id: str, event_type: str,
                   payload: dict | None = None) -> TaskState:
        with self.connection(write=True) as conn:
            row = self._task(conn, task.id, principal)
            if row is None or row["session_id"] != task.session_id:
                raise Missing(task.id)
            return self._checkpoint(conn, row, task, event_id, event_type, payload)

    def _checkpoint(self, conn, row, task: TaskState, event_id: str, event_type: str, payload=None) -> TaskState:
        next_state = task.model_copy(update={"revision": task.revision + 1})
        encoded = next_state.model_dump_json()
        changed = conn.execute(
            "UPDATE tasks SET revision = ?, status = ?, state = ? WHERE id = ? AND revision = ?",
            (next_state.revision, next_state.status, encoded, task.id, task.revision),
        )
        if changed.rowcount != 1:
            raise Conflict("stale task revision")
        conn.execute(
            "INSERT INTO checkpoints(task_id, revision, state) VALUES (?, ?, ?) "
            "ON CONFLICT(task_id) DO UPDATE SET revision = excluded.revision, state = excluded.state",
            (task.id, next_state.revision, encoded),
        )
        self._append(conn, row, event_id, event_type, payload or {}, allow_duplicate=False)
        return next_state

    @staticmethod
    def _event(row) -> Event:
        value = dict(row)
        value["payload"] = json.loads(value["payload"])
        return Event(**value)

    def _append(self, conn, task, event_id: str, event_type: str, payload: dict, *, allow_duplicate: bool) -> Event:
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
        event = Event(
            id=event_id, session_id=task["session_id"], task_id=task["id"], seq=int(next_seq),
            type=event_type, timestamp=datetime.now(UTC), payload=payload, trace_id=task["id"],
        )
        conn.execute(
            "INSERT INTO events (id, session_id, task_id, seq, type, timestamp, payload, trace_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (event.id, event.session_id, event.task_id, event.seq, event.type, event.timestamp.isoformat(),
             json.dumps(event.payload, allow_nan=False), event.trace_id),
        )
        return event

    def append_event(self, task_id: str, principal: Principal, event_id: str, event_type: str,
                     payload: dict | None = None) -> Event:
        with self.connection(write=True) as conn:
            task = self._task(conn, task_id, principal)
            if task is None:
                raise Missing(task_id)
            return self._append(conn, task, event_id, event_type, payload or {}, allow_duplicate=True)

    def events(self, session_id: str, principal: Principal, after: int = 0) -> list[Event]:
        with self.connection() as conn:
            if self._session(conn, session_id, principal) is None:
                raise Missing(session_id)
            rows = conn.execute(
                "SELECT * FROM events WHERE session_id = ? AND seq > ? ORDER BY seq",
                (session_id, after),
            ).fetchall()
        return [self._event(row) for row in rows]

    def trace(self, task_id: str, principal: Principal) -> list[Event]:
        with self.connection() as conn:
            if self._task(conn, task_id, principal) is None:
                raise Missing(task_id)
            rows = conn.execute("SELECT * FROM events WHERE task_id = ? ORDER BY seq", (task_id,)).fetchall()
        return [self._event(row) for row in rows]

    def recover_interrupted(self) -> list[str]:
        from cartremedy.durable import reconcile_and_recover

        report = reconcile_and_recover(self)
        return report["interrupted_to_partial"] + report["reconciled_receipts"]
