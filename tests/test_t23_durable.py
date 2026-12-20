from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
from uuid import uuid4

import pytest

from cartremedy.adapters.commerce import Retail
from cartremedy.durable import LeaseManager, reconcile_and_recover
from cartremedy.events import RetailEvents
from cartremedy.runtime.state import Principal
from cartremedy.storage import Conflict, Storage

ROOT = Path(__file__).resolve().parents[1] / ".cache/upstream/commerce"
SHOPPER = Principal(actor_id="alice", role="shopping", tenant_id="acme-retail")
MERCHANT = Principal(actor_id="ops", role="merchant", tenant_id="acme-retail")


def test_lease_claim_contention_expiry_and_fencing(tmp_path):
    now = [datetime(2026, 12, 16, 12, 0, tzinfo=UTC)]
    storage = Storage(tmp_path / "lease.db")
    session = storage.create_session(SHOPPER)
    task = storage.create_task(session.id, SHOPPER)
    leases = LeaseManager(storage, clock=lambda: now[0])

    # Worker A claims epoch 1
    lease_a = leases.claim(task.id, "worker-a", ttl_seconds=10)
    assert lease_a is not None and lease_a.fencing_epoch == 1

    # Worker B cannot steal while live
    assert leases.claim(task.id, "worker-b", ttl_seconds=10) is None

    # Heartbeat extends Worker A's lease
    now[0] += timedelta(seconds=5)
    lease_a = leases.heartbeat(lease_a, ttl_seconds=10)
    assert lease_a is not None
    assert leases.claim(task.id, "worker-b", ttl_seconds=10) is None

    # Advance past expiry -> Worker B takes over with epoch 2
    now[0] += timedelta(seconds=15)
    lease_b = leases.claim(task.id, "worker-b", ttl_seconds=10)
    assert lease_b is not None and lease_b.fencing_epoch == 2

    # Stale Worker A is fenced out on heartbeat and verify_fence
    assert leases.heartbeat(lease_a, ttl_seconds=10) is None
    with storage.connection() as conn:
        with pytest.raises(Conflict, match="fenced_worker"):
            leases.verify_fence(conn, lease_a)
        leases.verify_fence(conn, lease_b)

    assert leases.release(lease_b) is True
    assert leases.release(lease_b) is False


def test_reconcile_and_recover_handles_pre_write_post_receipt_and_waiting_tasks(tmp_path):
    storage = Storage(tmp_path / "recover.db")
    session = storage.create_session(SHOPPER)

    # 1. Task crashed before write
    t_pre = storage.create_task(session.id, SHOPPER)
    t_pre = storage.checkpoint(t_pre.model_copy(update={"status": "running"}), SHOPPER, uuid4().hex, "turn_started")

    # 2. Task crashed after write receipt committed (before task status updated)
    t_post = storage.create_task(session.id, SHOPPER)
    t_post = storage.checkpoint(t_post.model_copy(update={"status": "running"}), SHOPPER, uuid4().hex, "turn_started")
    with storage.connection(write=True) as conn:
        conn.execute("INSERT INTO proposals VALUES (?, ?, ?, ?, ?)",
                     ("prop-1", t_post.id, "idem-1", "a" * 64, json.dumps({"tool": "checkout"})))
        conn.execute("INSERT INTO receipts VALUES (?, ?, ?, ?)",
                     ("rcpt-1", "prop-1", "idem-1", json.dumps({"status": "applied"})))

    # 3. Task waiting for user approval (must stay paused)
    t_wait = storage.create_task(session.id, SHOPPER)
    t_wait = storage.checkpoint(
        t_wait.model_copy(update={"status": "waiting_approval", "pending_approval": "prop-wait"}),
        SHOPPER, uuid4().hex, "turn_started",
    )

    report = reconcile_and_recover(storage)
    assert report["interrupted_to_partial"] == [t_pre.id]
    assert report["reconciled_receipts"] == [t_post.id]
    assert report["paused_waiting"] == [t_wait.id]

    assert storage.get_task(t_pre.id, SHOPPER).status == "partial"
    reconciled = storage.get_task(t_post.id, SHOPPER)
    # Never declare succeeded solely from receipts without independent verification
    assert reconciled.status == "partial" and "prop-1" in reconciled.completed_steps
    assert storage.get_task(t_wait.id, SHOPPER).status == "waiting_approval"


def test_event_replay_deduplicates_notifications_and_respects_cancel(tmp_path):
    storage = Storage(tmp_path / "events.db")
    retail = Retail(ROOT)
    events = RetailEvents(storage, retail)

    sub_id = events.subscribe(SHOPPER, "AR-1002", "stock", None)
    with storage.connection(write=True) as conn:
        store, merchant = retail.snapshot(conn)
        retail._stock_change(conn, store, merchant, "AR-1002", 3)
        events.publish(conn, "restocked", "AR-1002", event_id="evt-1")
        # Duplicate event id is idempotent
        events.publish(conn, "restocked", "AR-1002", event_id="evt-1")
    assert events.consume() == 1
    assert events.consume() == 0
    assert len(events.notifications(SHOPPER)) == 1

    assert events.cancel(SHOPPER, sub_id) is True
    with storage.connection(write=True) as conn:
        events.publish(conn, "restocked", "AR-1002", event_id="evt-2")
    assert events.consume() == 0
    assert len(events.notifications(SHOPPER)) == 1


def test_worker_context_failure_cannot_checkpoint_after_fence_loss(monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import Mock

    from cartremedy import worker
    from cartremedy.runtime.state import Principal, TaskState
    from cartremedy.storage import Conflict

    principal = Principal(actor_id="buyer", role="shopping", tenant_id="retail")
    session = SimpleNamespace(id="session", profile="basic")
    task = TaskState(id="task", session_id=session.id, status="running")
    storage = Mock(dialect="postgresql")
    storage.events.return_value = []
    queue = Mock()
    queue.fenced_checkpoint.side_effect = Conflict("fenced_worker")
    monkeypatch.setattr(worker, "PgJobQueue", lambda _: queue)
    monkeypatch.setattr(worker, "assemble_context", Mock(side_effect=ValueError("context budget")))
    with pytest.raises(Conflict, match="fenced_worker"):
        asyncio.run(worker.execute_turn_runtime(
            storage, None, None, None, principal, session, task, text="test", image=None,
            goal_id="goal", effective_goal=None, parent=None, job=object(),
        ))
    storage.checkpoint.assert_not_called()


def test_pg_turn_submission_rollback_and_cancel_fence(monkeypatch):
    import os

    from cartremedy.durable import PgJobQueue
    from cartremedy.storage.postgres import PostgresStorage

    dsn = os.environ.get("CARTREMEDY_R1_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("Requires a dedicated migrated PostgreSQL test database")
    storage = PostgresStorage(dsn)
    queue = PgJobQueue(storage)
    # claim_next is a global queue read; isolate this test's tenant from other tests' residual ready jobs
    shopper = Principal(actor_id="alice", role="shopping", tenant_id=f"t23-durable-{uuid4().hex[:8]}")
    session = storage.create_session(shopper, "basic")
    initial = storage.create_task(session.id, shopper)
    running = initial.model_copy(update={"status": "running"})
    with monkeypatch.context() as failure:
        def abort(*args):
            raise RuntimeError("interrupted before inserting the job")

        failure.setattr(queue, "_enqueue", abort)
        with pytest.raises(RuntimeError, match="interrupted"):
            queue.start_turn(running, shopper, uuid4().hex, {"text": "test"}, {"kind": "turn", "text": "test"})
    assert storage.get_task(initial.id, shopper).status == "created"
    assert storage.trace(initial.id, shopper) == []
    task, job_id = queue.start_turn(running, shopper, uuid4().hex, {"text": "test"}, {"kind": "turn", "text": "test"})
    assert queue.get_job(job_id)["input_json"] == '{"kind": "turn", "text": "test"}'
    # claim_next is a global queue read; park other tests' residual claimable jobs for this assertion
    from pg_queue_isolation import isolated_global_queue

    with isolated_global_queue(storage, keep_tenant=shopper.tenant_id):
        job = queue.claim_next("r1-test")
        assert job.job_id == job_id
        assert queue.cancel_task_jobs(task.id, shopper) == "cancelling"
        with pytest.raises(Conflict, match="fenced_worker"):
            queue.fenced_checkpoint(job, task.model_copy(update={"status": "succeeded"}), shopper,
                                    uuid4().hex, "turn_complete", {})
    assert storage.get_task(task.id, shopper).status == "cancelled"


def test_worker_heartbeat_error_cancels_active_inference():
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import Mock

    from cartremedy.worker import AgentWorker

    def heartbeat(*args, **kwargs):
        raise RuntimeError("database connection lost")

    async def run():
        worker = AgentWorker.__new__(AgentWorker)
        worker.lease_ttl = 1
        worker.queue = Mock(heartbeat=heartbeat)
        cancelled = asyncio.Event()

        async def inference(*args):
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        worker._process_turn = inference
        job = SimpleNamespace(input_data={"principal": SHOPPER.model_dump(mode="json")})
        assert await asyncio.wait_for(worker.process_job(job), 3) == "fenced_or_cancelled"
        assert cancelled.is_set()

    asyncio.run(run())
