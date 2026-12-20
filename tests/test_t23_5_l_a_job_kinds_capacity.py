"""T23.5/L-a: real PG counterexamples for three-kind job classification, per-kind capacity, unknown-kind fail-closed, and turn-only queue deadline.

Plan §16.8 A: classify via JSONB input_json->>'kind' (never STRPOS); turn 16/4, apply_proposal 4 global,
lab_experiment 2/1; unknown kinds never silently run or consume turn capacity; ready-turn expiry syncs
job + TaskState checkpoint + event in one transaction; two independent PG connections race on a barrier.
"""

import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from uuid import uuid4

import pytest

from cartremedy.durable import PgJobQueue
from cartremedy.runtime.state import Principal, TaskState
from cartremedy.runtime_control import (
    AdmissionLimits,
    OverloadedError,
    check_pg_admission_capacity,
    expire_overdue_ready_jobs,
    list_unclassified_ready_jobs,
)
from cartremedy.storage.postgres import PostgresStorage

PG_TEST_URL = os.environ.get("CARTREMEDY_R1_TEST_DATABASE_URL", "")
EVIDENCE_PATH = Path(os.environ["CARTREMEDY_L_A_EVIDENCE_PATH"]) if os.environ.get("CARTREMEDY_L_A_EVIDENCE_PATH") else None

pytestmark = pytest.mark.skipif(not PG_TEST_URL, reason="Set CARTREMEDY_R1_TEST_DATABASE_URL for real PG T23.5/L-a tests")


def test_t23_5_l_a_kind_capacity_barrier_and_turn_deadline():
    storage = PostgresStorage(PG_TEST_URL)
    tag = uuid4().hex[:8]
    tenant = f"t235la-{tag}"
    queue = PgJobQueue(storage)
    evidence: dict = {"tag": tag, "tenant_id": tenant, "steps": []}

    def record(step: str, **data):
        evidence["steps"].append({"step": step, **data})

    def new_actor(role="shopping"):
        return Principal(actor_id=f"u-{uuid4().hex[:10]}", role=role, tenant_id=tenant)

    def seed(principal, n_tasks=1):
        session = storage.create_session(principal, "basic")
        tasks = [storage.create_task(session.id, principal) for _ in range(n_tasks)]
        return session, tasks

    def enqueue_kind(session, tasks, kind, *, status="ready", age_s=0):
        """Write real job rows with the exact production json.dumps encoding (spaces after ':')."""
        job_ids = []
        for i, task in enumerate(tasks):
            dedup = f"la-{tag}-{kind or 'none'}-{uuid4().hex}"
            with storage.connection(write=True) as conn:
                job_id = PgJobQueue._enqueue(
                    conn, task.id, session.id, dedup,
                    {"kind": kind, "principal": {"actor_id": "seed"}, "seq": i},
                    0, task.revision, 3,
                )
                if status != "ready":
                    conn.execute("UPDATE task_jobs SET status=? WHERE id=?", (status, job_id))
                if age_s:
                    conn.execute(
                        "UPDATE task_jobs SET created_at=NOW() - (? * INTERVAL '1 second') WHERE id=?",
                        (age_s, job_id),
                    )
            job_ids.append(job_id)
        return job_ids

    def counts():
        with storage.connection() as conn:
            rows = conn.execute(
                "SELECT input_json::jsonb->>'kind' AS kind, status, COUNT(*) AS n FROM task_jobs j "
                "JOIN sessions s ON s.id=j.session_id WHERE s.tenant_id=? "
                "GROUP BY 1,2 ORDER BY 1,2",
                (tenant,),
            ).fetchall()
        return [dict(r) for r in rows]

    def expect_overload(reason, fn):
        with pytest.raises(OverloadedError) as exc_info:
            fn()
        assert exc_info.value.reason == reason
        assert exc_info.value.retry_after == 2
        return {"rejected_with": reason, "retry_after": exc_info.value.retry_after}

    def check(principal, kind):
        with storage.connection() as conn:
            check_pg_admission_capacity(conn, tenant_id=principal.tenant_id, actor_id=principal.actor_id, kind=kind)

    try:
        # --- A. per-actor turn cap counts ONLY real turns; apply/lab never consume turn slots ---
        pa = new_actor()
        sa, ta = seed(pa, n_tasks=7)  # 4 turn + 1 apply + 1 lab + 1 unknown
        turn_ids = enqueue_kind(sa, ta[:4], "turn")
        apply_id = enqueue_kind(sa, ta[4:5], "apply_proposal")[0]
        lab_id = enqueue_kind(sa, ta[5:6], "lab_experiment")[0]
        unknown_id = enqueue_kind(sa, ta[6:7], "mystery_kind")[0]
        record("A_before", counts=counts(), turn_job_ids=turn_ids, apply_job_id=apply_id,
               lab_job_id=lab_id, unknown_job_id=unknown_id)
        rec = expect_overload("actor_turn_capacity_exhausted", lambda: check(pa, "turn"))
        record("A_turn_cap_4_of_4", **rec)
        # reserved approval capacity still available while turns are full
        check(pa, "apply_proposal")
        record("A_apply_allowed_while_turns_full", ok=True)

        # --- B. global apply cap = 4 independent of turn load; 5th rejected ---
        pb = new_actor()
        sb, tb = seed(pb, n_tasks=4)
        more_apply = enqueue_kind(sb, tb, "apply_proposal")
        record("B_before", counts=counts(), apply_job_ids=[apply_id, *more_apply])
        rec = expect_overload("approval_capacity_exhausted", lambda: check(pb, "apply_proposal"))
        record("B_apply_cap_4_of_4", **rec)
        # turns for a fresh actor still admissible despite apply saturation
        pc = new_actor()
        check(pc, "turn")
        record("B_turn_allowed_while_apply_full", ok=True)

        # --- C. lab caps 2 global / 1 actor ---
        rec = expect_overload("lab_actor_capacity_exhausted", lambda: check(pa, "lab_experiment"))
        record("C_lab_actor_cap_1_of_1", **rec)
        sc, tc = seed(pc, n_tasks=1)
        lab2_id = enqueue_kind(sc, tc, "lab_experiment")[0]
        record("C_second_lab", lab_job_id=lab2_id, counts=counts())
        rec = expect_overload("lab_global_capacity_exhausted", lambda: check(new_actor(), "lab_experiment"))
        record("C_lab_global_cap_2_of_2", **rec)
        # legacy "approval" alias still maps to the real apply_proposal capacity
        rec = expect_overload("approval_capacity_exhausted", lambda: check(pb, "approval"))
        record("C_legacy_approval_alias", **rec)

        # --- D. unknown kinds: fail closed on admission, never claimable, listed for diagnosis ---
        rec = expect_overload("unknown_job_kind", lambda: check(pa, "mystery_kind"))
        record("D_unknown_admission_fail_closed", **rec)
        with storage.connection(write=True) as conn:
            no_kind_id = PgJobQueue._enqueue(conn, ta[6].id, sa.id, f"la-{tag}-nokind-{uuid4().hex}",
                                             {"text": "legacy payload without kind"}, 0, 0, 3)
        diag = list_unclassified_ready_jobs(storage, tenant_id=tenant)
        diag_ids = {d["job_id"] for d in diag}
        assert unknown_id in diag_ids and no_kind_id in diag_ids
        assert all(d["job_id"] not in {*turn_ids, apply_id, *more_apply, lab_id} for d in diag)
        record("D_unknown_diagnostics", diagnostics=diag)
        with storage.connection() as conn:
            raw = conn.execute("SELECT input_json FROM task_jobs WHERE id=?", (unknown_id,)).fetchone()["input_json"]
        assert json.loads(raw)["kind"] == "mystery_kind"  # original bytes preserved

        # --- E. queue deadline: only overdue READY turns expire; job+task checkpoint+event same tx ---
        overdue = enqueue_kind(sa, ta[:1], "turn", age_s=121)  # reuses ta[0]; second job on same task is fine (distinct dedup)
        # a second OVERDUE turn whose TaskState is already terminal must fail its job but never overwrite the task
        enqueue_kind(sa, ta[1:2], "turn", age_s=121)
        with storage.connection(write=True) as conn:
            row = storage._task(conn, ta[1].id, pa)
            done = TaskState.model_validate_json(row["state"]).model_copy(update={"status": "succeeded"})
            storage._checkpoint(conn, row, done, uuid4().hex, "turn_complete", {"status": "succeeded"})
        fresh_turn = turn_ids[2]
        running_apply = apply_id
        with storage.connection(write=True) as conn:
            conn.execute("UPDATE task_jobs SET status='running' WHERE id=?", (running_apply,))
            conn.execute("UPDATE task_jobs SET created_at=NOW() - INTERVAL '121 seconds' WHERE id=?", (running_apply,))
        overdue_id = overdue[0]
        # mark the overdue job's task as still running so terminal sync is observable
        with storage.connection(write=True) as conn:
            row = storage._task(conn, ta[0].id, pa)
            state = TaskState.model_validate_json(row["state"]).model_copy(update={"status": "running"})
            storage._checkpoint(conn, row, state, uuid4().hex, "turn_started", {"text": "overdue seed"})
        record("E_before", counts=counts(), overdue_job_id=overdue_id)
        with storage.connection(write=True) as conn:
            expired_n = expire_overdue_ready_jobs(conn, deadline_s=120, storage=storage)
        assert expired_n >= 1
        with storage.connection() as conn:
            jrows = {r["id"]: dict(r) for r in conn.execute(
                "SELECT id, status FROM task_jobs WHERE id IN (?, ?, ?, ?, ?)",
                (overdue_id, fresh_turn, running_apply, lab_id, unknown_id),
            ).fetchall()}
            trow = conn.execute("SELECT status, revision FROM tasks WHERE id=?", (ta[0].id,)).fetchone()
            trow1 = conn.execute("SELECT status, revision FROM tasks WHERE id=?", (ta[1].id,)).fetchone()
            ev = conn.execute(
                "SELECT type, payload FROM events WHERE task_id=? AND type='turn_complete' ORDER BY seq DESC LIMIT 1",
                (ta[0].id,),
            ).fetchone()
        assert jrows[overdue_id]["status"] == "failed"
        assert jrows[fresh_turn]["status"] == "ready"          # fresh turn untouched
        assert jrows[running_apply]["status"] == "running"     # apply never swept (even when overdue)
        assert jrows[lab_id]["status"] == "ready"              # lab never swept
        assert jrows[unknown_id]["status"] == "ready"          # unknown preserved for manual recovery
        assert trow["status"] == "failed"                      # TaskState terminal in same tx
        assert trow1["status"] == "succeeded"                  # already-terminal task never overwritten
        assert ev is not None and json.loads(ev["payload"])["error"] == "queue_deadline_exceeded"
        record("E_after", jobs=jrows, task={"status": trow["status"], "revision": trow["revision"]},
               terminal_task_preserved={"status": trow1["status"], "revision": trow1["revision"]},
               event={"type": ev["type"], "payload": json.loads(ev["payload"])}, expired_n=expired_n)

        # --- F. barrier race: 8 concurrent actor-turn admissions on TWO independent PG connections, cap 4 ---
        pd = new_actor()
        sd, td = seed(pd, n_tasks=1)
        barrier = Barrier(8)

        def race_admit(i):
            # each call opens its own raw PG connection via storage.connection()
            barrier.wait(timeout=15)
            try:
                with storage.connection(write=True) as conn:
                    conn.execute("SELECT pg_advisory_xact_lock(hashtextextended('cartremedy:admission', 0))")
                    check_pg_admission_capacity(conn, tenant_id=tenant, actor_id=pd.actor_id, kind="turn")
                    job_id = PgJobQueue._enqueue(conn, td[0].id, sd.id, f"la-race-{tag}-{i}",
                                                 {"kind": "turn", "principal": {"actor_id": pd.actor_id}}, 0, 0, 3)
                    return {"i": i, "admitted": True, "job_id": job_id}
            except OverloadedError as exc:
                return {"i": i, "admitted": False, "reason": exc.reason, "retry_after": exc.retry_after}

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(race_admit, range(8)))
        admitted = [r for r in results if r["admitted"]]
        rejected = [r for r in results if not r["admitted"]]
        assert len(admitted) == 4, results
        assert all(r["reason"] == "actor_turn_capacity_exhausted" and r["retry_after"] == 2 for r in rejected)
        with storage.connection() as conn:
            n_race = conn.execute(
                "SELECT COUNT(*) AS n FROM task_jobs WHERE dedup_key LIKE ? AND status='ready'",
                (f"la-race-{tag}-%",),
            ).fetchone()["n"]
        assert n_race == 4  # rejected attempts left zero orphan jobs
        record("F_barrier_race", results=results, persisted_ready_jobs=n_race)

        # --- G. global turn cap 16: A(4) + race(4) = 8 active turns; add 8 more via a fresh actor -> 16 ---
        pf = new_actor()
        sf, tf = seed(pf, n_tasks=8)
        fill_ids = enqueue_kind(sf, tf, "turn")
        record("G_fill_to_16", added_turn_job_ids=fill_ids, counts=counts())
        pe = new_actor()
        rec = expect_overload("global_turn_capacity_exhausted", lambda: check(pe, "turn"))
        record("G_global_turn_cap_16_of_16", **rec)
        # apply is also full (4/4): reserved-capacity exhaustion has identical 429 semantics
        rec = expect_overload("approval_capacity_exhausted", lambda: check(pe, "apply_proposal"))
        record("G_apply_cap_still_enforced", **rec)
    except BaseException:
        if EVIDENCE_PATH:
            EVIDENCE_PATH.parent.mkdir(parents=True, exist_ok=True)
            EVIDENCE_PATH.write_text(json.dumps(evidence, ensure_ascii=False, indent=2))
        raise
    finally:
        with storage.connection(write=True) as conn:
            conn.execute(
                "DELETE FROM task_jobs WHERE session_id IN (SELECT id FROM sessions WHERE tenant_id=?)",
                (tenant,),
            )
    if EVIDENCE_PATH:
        EVIDENCE_PATH.parent.mkdir(parents=True, exist_ok=True)
        EVIDENCE_PATH.write_text(json.dumps(evidence, ensure_ascii=False, indent=2))


def test_t23_5_l_a_apply_cap_exact_and_replay_at_full_turns():
    """Apply capacity is exactly 4 global; at full turn load an apply admission still succeeds (reserved)."""
    storage = PostgresStorage(PG_TEST_URL)
    tag = uuid4().hex[:8]
    tenant = f"t235la2-{tag}"
    p = Principal(actor_id=f"u-{uuid4().hex[:10]}", role="shopping", tenant_id=tenant)
    session = storage.create_session(p, "basic")
    tasks = [storage.create_task(session.id, p) for _ in range(20)]
    try:
        with storage.connection(write=True) as conn:
            for i in range(16):
                PgJobQueue._enqueue(conn, tasks[i].id, session.id, f"la2-turn-{tag}-{i}",
                                    {"kind": "turn", "i": i}, 0, 0, 3)
            for i in range(3):
                PgJobQueue._enqueue(conn, tasks[16 + i].id, session.id, f"la2-apply-{tag}-{i}",
                                    {"kind": "apply_proposal", "i": i}, 10, 0, 3)
        # turn saturation: both global and actor reject with 429 semantics
        with storage.connection(write=True) as conn:
            with pytest.raises(OverloadedError) as ei:
                check_pg_admission_capacity(conn, tenant_id=tenant, actor_id=p.actor_id, kind="turn")
            assert ei.value.retry_after == 2
            # 4th apply still admissible at full turn load (reserved capacity, independent count)
            check_pg_admission_capacity(conn, tenant_id=tenant, actor_id=p.actor_id, kind="apply_proposal")
            fourth = PgJobQueue._enqueue(conn, tasks[19].id, session.id, f"la2-apply-{tag}-3",
                                         {"kind": "apply_proposal", "i": 3}, 10, 0, 3)
            with pytest.raises(OverloadedError) as ei2:
                check_pg_admission_capacity(conn, tenant_id=tenant, actor_id=p.actor_id, kind="apply_proposal")
            assert ei2.value.reason == "approval_capacity_exhausted" and ei2.value.retry_after == 2
        assert fourth
    finally:
        with storage.connection(write=True) as conn:
            conn.execute(
                "DELETE FROM task_jobs WHERE session_id IN (SELECT id FROM sessions WHERE tenant_id=?)",
                (tenant,),
            )


def test_t23_5_l_a_worker_never_auto_executes_unknown_kind():
    """Unknown/missing kind jobs are quarantined from claim: no turn/approval/lab handler may run them."""
    import asyncio

    from cartremedy.runtime.provider import ModelResponse
    from cartremedy.worker import AgentWorker

    storage = PostgresStorage(PG_TEST_URL)
    tag = uuid4().hex[:8]
    tenant = f"t235la3-{tag}"
    p = Principal(actor_id=f"u-{uuid4().hex[:10]}", role="shopping", tenant_id=tenant)
    session = storage.create_session(p, "basic")
    task = storage.create_task(session.id, p)

    class _CountingProvider:
        calls = 0

        async def complete(self, request):
            type(self).calls += 1
            return ModelResponse(content="should never run", calls=[], input_tokens=1, output_tokens=1)

    try:
        with storage.connection(write=True) as conn:
            unknown_job = PgJobQueue._enqueue(conn, task.id, session.id, f"la3-unknown-{tag}",
                                              {"kind": "mystery", "principal": p.model_dump(mode="json")}, 0, 0, 3)
        # The queue is global: park other tests' residual claimable jobs so run_once sees only this tenant.
        from pg_queue_isolation import isolated_global_queue

        worker = AgentWorker(storage, _CountingProvider(), {}, retail=None)
        with isolated_global_queue(storage, keep_tenant=tenant):
            claimed = asyncio.run(worker.run_once())
        assert claimed is None  # nothing claimable
        with storage.connection() as conn:
            row = conn.execute("SELECT status, input_json FROM task_jobs WHERE id=?", (unknown_job,)).fetchone()
        assert row["status"] == "ready"  # preserved, not failed/cancelled/rewritten
        assert json.loads(row["input_json"])["kind"] == "mystery"
        assert _CountingProvider.calls == 0
    finally:
        with storage.connection(write=True) as conn:
            conn.execute(
                "DELETE FROM task_jobs WHERE session_id IN (SELECT id FROM sessions WHERE tenant_id=?)",
                (tenant,),
            )