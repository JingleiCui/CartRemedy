"""Real PG verification for T25-B.3 (physical device slot, persistent quarantine, server-verified reset), T05.3 (MLX provider factory, serializer, vision/window gates), and T23.6 (async 202 + projections)."""

import asyncio
import base64
import os
import time
from uuid import uuid4

import httpx
import pytest

from cartremedy.api import create_app
from cartremedy.ollama import ProviderError
from cartremedy.runtime.model_profile import DEFAULT_MODEL_PROFILES
from cartremedy.runtime.provider import (
    MlxOpenAIProvider,
    ModelRequest,
    ModelResponse,
    _execute_with_device_gate,
    _serialize_openai_messages,
    build_provider,
)
from cartremedy.runtime.state import Principal
from cartremedy.runtime_control import DEFAULT_DEVICE_SLOT_KEY, InferenceGate, SlotQuarantinedError
from cartremedy.storage import Conflict
from cartremedy.storage.postgres import PostgresStorage

PG_TEST_URL = os.environ.get("CARTREMEDY_R1_TEST_DATABASE_URL", "")


@pytest.mark.skipif(not PG_TEST_URL, reason="Set CARTREMEDY_R1_TEST_DATABASE_URL for real PG T25-B.3/T05.3/T23.6 tests")
def test_t25b3_t053_t236_real_pg_runtime_closure(monkeypatch):
    storage = PostgresStorage(PG_TEST_URL)
    monkeypatch.setenv("CARTREMEDY_OPERATOR_TOKEN", "op-secret-closure")

    # 1. T25-B.3: Persistent quarantine commit on expired busy slot + DB-boot-verified server-probe reset
    gate = InferenceGate(storage, server_key=DEFAULT_DEVICE_SLOT_KEY, boot_id="boot-init", lease_s=10)
    lease = gate.try_acquire("req-1")
    assert lease is not None
    # Force lease expiry in PG and verify try_acquire COMMITS state='quarantined' before raising
    with storage.connection(write=True) as conn:
        conn.execute("UPDATE model_runtime_slots SET lease_until = NOW() - INTERVAL '30 seconds' WHERE server_key=?", (DEFAULT_DEVICE_SLOT_KEY,))
    with pytest.raises(SlotQuarantinedError, match="lease_expired_uncertain"):
        gate.try_acquire("req-2")
    # Independent DB read MUST see state='quarantined' persisted (NOT rolled back!)
    with storage.connection() as conn:
        row = conn.execute("SELECT state, boot_id FROM model_runtime_slots WHERE server_key=?", (DEFAULT_DEVICE_SLOT_KEY,)).fetchone()
    assert row["state"] == "quarantined" and row["boot_id"] == "boot-init"

    # Reject same DB boot_id, reject failed server probe, accept ONLY new boot + passing server probe
    with pytest.raises(Conflict, match="operator_reset"):
        gate.operator_reset(new_boot_id="boot-init", server_probe_fn=lambda: True)
    with pytest.raises(Conflict, match="operator_reset"):
        gate.operator_reset(new_boot_id="boot-2", server_probe_fn=lambda: False)
    res_ok = gate.operator_reset(new_boot_id="boot-2", server_probe_fn=lambda: True)
    assert res_ok["state"] == "free" and res_ok["boot_id"] == "boot-2"
    # Cannot reset a 'free' slot
    with pytest.raises(Conflict, match="operator_reset_requires_quarantined_state"):
        gate.operator_reset(new_boot_id="boot-3", server_probe_fn=lambda: True)

    # Cancellation while in-flight MUST quarantine the device slot (never release to free)
    async def _cancel_in_flight():
        async def _hang():
            await asyncio.sleep(10)
            return ModelResponse(content="never")
        t = asyncio.create_task(
            _execute_with_device_gate(
                storage=storage, server_url="http://127.0.0.1:11436", worker_id="w-cancel",
                boot_id="boot-2", request_id="req-cancel", timeout=10.0, max_retries=0, call_fn=_hang,
            )
        )
        await asyncio.sleep(0.1)
        t.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t
    asyncio.run(_cancel_in_flight())
    with storage.connection() as conn:
        row2 = conn.execute("SELECT state, last_reason FROM model_runtime_slots WHERE server_key=?", (DEFAULT_DEVICE_SLOT_KEY,)).fetchone()
    assert row2["state"] == "quarantined" and "cancelled" in str(row2["last_reason"])
    gate.operator_reset(new_boot_id="boot-3", server_probe_fn=lambda: True)

    # 2. T05.3: Provider factory, OpenAI tool-call serializer, context window guard, and vision=False rejection
    mlx_prof = DEFAULT_MODEL_PROFILES.resolve("qwen3.8-27b-mlx-16k")
    mlx_prov = build_provider(mlx_prof, storage=storage, worker_id="w-mlx")
    assert isinstance(mlx_prov, MlxOpenAIProvider) and mlx_prof.capabilities.vision is False

    wire = _serialize_openai_messages([
        {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "function": {"name": "get_listings", "arguments": {"listing_id": "AR-1002"}}}]},
        {"role": "tool", "tool_call_id": "c1", "name": "get_listings", "content": '{"stock": 4}'},
    ])
    assert isinstance(wire[0]["tool_calls"][0]["function"]["arguments"], str)
    assert wire[1]["tool_call_id"] == "c1"

    with pytest.raises(ProviderError, match="context_window_exceeded"):
        asyncio.run(mlx_prov.complete(ModelRequest(messages=[{"role": "user", "content": "X" * 80000}], tools=[], max_output=256, request_id="big-1")))

    # 3. T23.6: Async 202 + Location + scoped /sessions, /sessions/{id}/tasks, /proposals/pending + vision=False 422
    p1 = Principal(actor_id=f"buyer-async-{uuid4().hex[:6]}", role="shopping", tenant_id="acme-retail")
    p2 = Principal(actor_id=f"buyer-other-{uuid4().hex[:6]}", role="shopping", tenant_id="acme-retail")
    app = create_app(storage, {"tok-1": p1, "tok-2": p2}, provider=mlx_prov, embedded_worker=False)

    async def _http_checks():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as cli:
            s = (await cli.post("/sessions", headers={"Authorization": "Bearer tok-1"}, json={"profile": "full"})).json()
            sid = s["id"]
            # Vision=False profile explicitly rejects PNG image upload with 422
            png_b64 = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"\x00" * 16).decode()
            r_img = await cli.post(
                f"/sessions/{sid}/turns",
                headers={"Authorization": "Bearer tok-1"},
                json={"text": "find this", "image": png_b64},
            )
            assert r_img.status_code == 422 and "does not support image" in r_img.text

            # Async submit returns 202 + Location in <1s
            t0 = time.monotonic()
            r_async = await cli.post(
                f"/sessions/{sid}/turns",
                headers={"Authorization": "Bearer tok-1", "Idempotency-Key": "async-k-1", "Prefer": "respond-async"},
                json={"text": "compare lamps"},
            )
            elapsed = time.monotonic() - t0
            assert r_async.status_code == 202 and elapsed < 1.0
            assert "location" in {k.lower() for k in r_async.headers.keys()}

            # Scoped projections: p1 sees session & task; p2 gets empty/404
            assert len((await cli.get("/sessions", headers={"Authorization": "Bearer tok-1"})).json()["sessions"]) >= 1
            assert len((await cli.get(f"/sessions/{sid}/tasks", headers={"Authorization": "Bearer tok-1"})).json()["tasks"]) == 1
            assert (await cli.get(f"/sessions/{sid}/tasks", headers={"Authorization": "Bearer tok-2"})).status_code == 404
            assert (await cli.get("/proposals/pending", headers={"Authorization": "Bearer tok-1"})).status_code == 200
            with storage.connection(write=True) as conn:
                conn.execute("UPDATE task_jobs SET status='cancelled' WHERE session_id=?", (sid,))

    asyncio.run(_http_checks())
