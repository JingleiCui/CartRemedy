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
