"""Real PostgreSQL integration tests for T23.1 (admission/idempotency), T25-B.1 (InferenceGate), T23.2 (circuit breaker), T23.3 (health), and T23.4 (ops summary)."""

import os
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest

from cartremedy.api import create_app
from cartremedy.durable import PgJobQueue
from cartremedy.runtime.provider import ModelResponse
from cartremedy.runtime.state import Principal
from cartremedy.runtime_control import (
    AdmissionLimits,
    CircuitOpenError,
    InferenceGate,
    OverloadedError,
    ProviderCircuitBreaker,
    SlotQuarantinedError,
    check_pg_admission_capacity,
    check_turn_submission_idempotency,
    compute_ops_summary,
    update_worker_heartbeat,
)
from cartremedy.storage import Conflict
from cartremedy.storage.postgres import PostgresStorage

PG_TEST_URL = os.environ.get("CARTREMEDY_R1_TEST_DATABASE_URL", "")
SHOPPER = Principal(actor_id="buyer-rc", role="shopping", tenant_id="acme-retail")
MERCHANT = Principal(actor_id="ops-rc", role="merchant", tenant_id="acme-retail")


class _StubProvider:
    async def complete(self, request):
        return ModelResponse(content="stub ok", calls=[], input_tokens=10, output_tokens=5)


@pytest.mark.skipif(not PG_TEST_URL, reason="Set CARTREMEDY_R1_TEST_DATABASE_URL to run real PG runtime control tests")
def test_t23_1_t25b_1_t23_2_t23_3_t23_4_real_pg_runtime_controls(monkeypatch):
    """End-to-end verification of PG admission, idempotency, InferenceGate, circuit breaker, health/ready, and ops/summary."""
    storage = PostgresStorage(PG_TEST_URL)
    server_key = f"http://127.0.0.1:11435"

    # 1. T25-B.1: InferenceGate single-slot mutual exclusion, old-epoch rejection, quarantine, and operator reset
    gate = InferenceGate(storage, server_key=server_key, boot_id="boot-1", lease_s=15)
    # Ensure clean free state for this test run
    with storage.connection(write=True) as conn:
        conn.execute("DELETE FROM model_runtime_slots WHERE server_key=?", (server_key,))
        conn.execute("DELETE FROM provider_circuit_breakers WHERE server_key=?", (server_key,))

    lease1 = gate.try_acquire("req-worker-1")
    assert lease1 is not None and lease1.slot_epoch == 1
    # Second worker cannot acquire while busy
    assert gate.try_acquire("req-worker-2") is None
    # Wrong owner / stale epoch cannot release
    assert gate.release(lease1.__class__(server_key, "wrong-owner", lease1.slot_epoch, "boot-1")) is False
    assert gate.release(lease1.__class__(server_key, lease1.owner_request_id, 0, "boot-1")) is False
    # Quarantine on uncertain timeout -> blocks new acquires until operator reset with new boot_id + probe
    assert gate.quarantine(lease1, "timeout_uncertain") is True
    with pytest.raises(SlotQuarantinedError):
        gate.try_acquire("req-worker-3")
    with pytest.raises(Conflict, match="operator_reset"):
        gate.operator_reset(new_boot_id="boot-1", probe_passed=True)
    with pytest.raises(Conflict, match="operator_reset"):
        gate.operator_reset(new_boot_id="boot-2", probe_passed=False)
    reset_info = gate.operator_reset(new_boot_id="boot-2", probe_passed=True)
    assert reset_info["state"] == "free" and reset_info["boot_id"] == "boot-2"

    # 2. T23.2: Persisted per-server circuit breaker (3 outages -> open -> single half-open probe -> closed)
    brk = ProviderCircuitBreaker(storage, server_key=server_key, failure_threshold=3, window_s=60, open_s=30)
    assert brk.record_failure("w1", "invalid_schema") == "ignored"
    assert brk.record_failure("w1", "unavailable") == "closed"
    assert brk.record_failure("w1", "http_503") == "closed"
    assert brk.record_failure("w1", "http_429") == "open"
    with pytest.raises(CircuitOpenError):
        brk.before_call("w2")
    # Fast-forward open_until in PG to verify single half-open probe election
    with storage.connection(write=True) as conn:
        conn.execute("UPDATE provider_circuit_breakers SET open_until=NOW() - INTERVAL '1 second' WHERE server_key=?", (server_key,))
    assert brk.before_call("w-probe") == "half_open_probe"
    with pytest.raises(CircuitOpenError):
        brk.before_call("w-other")
    brk.record_success("w-probe")
    assert brk.before_call("w-other") == "closed"

    # 3. T23.1: PG admission capacity + idempotency + approval reserved capacity
    sess = storage.create_session(SHOPPER, "full")
    t0 = storage.create_task(sess.id, SHOPPER)
    with storage.connection(write=True) as conn:
        conn.execute(
            "INSERT INTO turn_submissions(tenant_id, actor_id, session_id, idempotency_key, request_digest, task_id) VALUES(?,?,?,?,?,?)",
            (SHOPPER.tenant_id, SHOPPER.actor_id, sess.id, "idem-key-1", "dig-aaa", t0.id),
        )
        assert check_turn_submission_idempotency(
            conn, tenant_id=SHOPPER.tenant_id, actor_id=SHOPPER.actor_id, session_id=sess.id,
            idempotency_key="idem-key-1", request_digest="dig-aaa",
        ) == t0.id
        with pytest.raises(Conflict, match="idempotency_conflict"):
            check_turn_submission_idempotency(
                conn, tenant_id=SHOPPER.tenant_id, actor_id=SHOPPER.actor_id, session_id=sess.id,
                idempotency_key="idem-key-1", request_digest="dig-bbb",
            )
        # Fill 2 ready jobs and verify tight actor limit=2 rejects turn but ALLOWS approval!
        PgJobQueue._enqueue(conn, t0.id, sess.id, f"cap-1-{uuid4().hex}", {"kind": "turn"}, 0, 0, 3)
        PgJobQueue._enqueue(conn, t0.id, sess.id, f"cap-2-{uuid4().hex}", {"kind": "turn"}, 0, 0, 3)
        tight = AdmissionLimits(max_global_turns=16, max_actor_turns=2, approval_reserved_slots=4)
        with pytest.raises(OverloadedError, match="actor_turn_capacity"):
            check_pg_admission_capacity(conn, tenant_id=SHOPPER.tenant_id, actor_id=SHOPPER.actor_id, kind="turn", limits=tight)
        # Approval reserved capacity still passes!
        check_pg_admission_capacity(conn, tenant_id=SHOPPER.tenant_id, actor_id=SHOPPER.actor_id, kind="approval", limits=tight)
        # Test hygiene: these real ready jobs must not leak into later global-queue worker tests.
        conn.execute("DELETE FROM task_jobs WHERE session_id=?", (sess.id,))
        # Test hygiene: these real ready jobs must not leak into later global-queue worker tests.
        conn.execute("DELETE FROM task_jobs WHERE session_id=?", (sess.id,))

    # 4. T23.3 & T23.4: /health/live, /health/ready, and operator-only /ops/summary
    app = create_app(storage, {"shop": SHOPPER, "merch": MERCHANT}, provider=_StubProvider(), embedded_worker=False)
    client = TestClient(app)

    assert client.get("/health/live").status_code == 200
    # No fresh worker heartbeat -> /health/ready MUST return 503
    with storage.connection(write=True) as conn:
        conn.execute("DELETE FROM worker_health")
    r_degraded = client.get("/health/ready")
    assert r_degraded.status_code == 503 and r_degraded.json()["checks"]["worker"] == "no_fresh_worker_heartbeat"

    # Fresh worker heartbeat -> /health/ready returns 200
    update_worker_heartbeat(storage, "test-worker-1", status="running")
    r_ready = client.get("/health/ready")
    assert r_ready.status_code == 200 and r_ready.json()["status"] == "ready"

    # /ops/summary: unconfigured operator token -> 403; shopper/merchant -> 403; valid operator token -> 200
    monkeypatch.delenv("CARTREMEDY_OPERATOR_TOKEN", raising=False)
    assert client.get("/ops/summary", headers={"Authorization": "Bearer merch"}).status_code == 403
    monkeypatch.setenv("CARTREMEDY_OPERATOR_TOKEN", "op-secret-tok")
    assert client.get("/ops/summary", headers={"Authorization": "Bearer shop"}).status_code == 403
    assert client.get("/ops/summary", headers={"Authorization": "Bearer merch"}).status_code == 403
    r_ops = client.get("/ops/summary", headers={"Authorization": "Bearer op-secret-tok"})
    assert r_ops.status_code == 200
    ops_body = r_ops.json()
    assert ops_body["submissions_count"] >= 1
    assert any(w["worker_id"] == "test-worker-1" for w in ops_body["workers"])
    assert "op-secret-tok" not in str(ops_body)

    # Oversized text > 32768 -> 413 or 422
    s_id = client.post("/sessions", headers={"Authorization": "Bearer shop"}, json={"profile": "full"}).json()["id"]
    assert client.post(
        f"/sessions/{s_id}/turns", headers={"Authorization": "Bearer shop"}, json={"text": "x" * 33000}
    ).status_code in (413, 422)
