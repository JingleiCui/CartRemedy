"""Shared helper for tests that assert on the GLOBAL task_jobs claim order.

claim_next() has no tenant filter (it is a real global worker queue), so ready
jobs left behind by earlier tests in the same dedicated PG database can win
the claim. Tests that need a deterministic claim isolate foreign claimable
jobs for their duration and restore every original column afterwards.
"""

from contextlib import contextmanager

_COLS = ("status", "lease_owner", "lease_until", "fencing_epoch", "attempt_count", "updated_at")


def _claimable(p: str) -> str:
    # Mirrors durable.PgJobQueue.claim_next's claimable predicate (ready OR
    # expired running lease with attempts left). Keep in sync with durable.py.
    return (
        f"({p}status = 'ready' AND {p}available_at <= NOW()) "
        f"OR ({p}status = 'running' AND {p}lease_until <= NOW() "
        f"AND {p}attempt_count < {p}max_attempts)"
    )


@contextmanager
def isolated_global_queue(storage, *, keep_tenant: str | None = None):
    """Park foreign claimable jobs as waiting_approval; restore exact rows on exit."""
    with storage.connection(write=True) as conn:
        if keep_tenant is None:
            rows = conn.execute(
                f"SELECT id, {', '.join(_COLS)} FROM task_jobs "
                f"WHERE {_claimable('')} FOR UPDATE"
            ).fetchall()
        else:
            cols = ", ".join(f"j.{c}" for c in _COLS)
            rows = conn.execute(
                f"SELECT j.id, {cols} FROM task_jobs j "
                "JOIN sessions s ON s.id = j.session_id "
                f"WHERE ({_claimable('j.')}) AND s.tenant_id <> ? FOR UPDATE",
                (keep_tenant,),
            ).fetchall()
        snapshot = [dict(r) for r in rows]
        for r in snapshot:
            conn.execute(
                "UPDATE task_jobs SET status = 'waiting_approval', lease_owner = NULL, "
                "lease_until = NULL, updated_at = NOW() WHERE id = ?",
                (r["id"],),
            )
    try:
        yield snapshot
    finally:
        with storage.connection(write=True) as conn:
            for r in snapshot:
                conn.execute(
                    "UPDATE task_jobs SET status = ?, lease_owner = ?, lease_until = ?, "
                    "fencing_epoch = ?, attempt_count = ?, updated_at = ? WHERE id = ?",
                    (r["status"], r["lease_owner"], r["lease_until"], r["fencing_epoch"],
                     r["attempt_count"], r["updated_at"], r["id"]),
                )
