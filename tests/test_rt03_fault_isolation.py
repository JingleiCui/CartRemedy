"""RT-03: unknown compute stays quarantined; confirmed restart can recover the next request."""

import asyncio
import os
from uuid import uuid4

import pytest

from cartremedy.ollama import ProviderError
from cartremedy.runtime.failure_class import classify_runtime_failure, requires_quarantine
from cartremedy.runtime.model_profile import ModelProfile
from cartremedy.runtime.provider import MlxOpenAIProvider, ModelRequest, _execute_with_device_gate
from cartremedy.runtime_control import InferenceGate, SlotQuarantinedError
from cartremedy.storage.postgres import PostgresStorage

PG_TEST_URL = os.environ.get("CARTREMEDY_R1_TEST_DATABASE_URL", "")


def test_failure_classes_separate_unknown_compute_from_terminated_and_output():
    assert classify_runtime_failure("generation_idle_timeout") == "unknown_compute"
    assert classify_runtime_failure("first_token_timeout") == "unknown_compute"
    assert classify_runtime_failure("timeout") == "unknown_compute"
    assert classify_runtime_failure("unavailable") == "terminated_inference"
    assert classify_runtime_failure("incomplete_tool_call") == "model_output"
    assert classify_runtime_failure("slot_quarantined") == "resource"
    assert requires_quarantine("generation_idle_timeout")
    assert not requires_quarantine("incomplete_tool_call")
    assert not requires_quarantine("unavailable")


@pytest.mark.skipif(not PG_TEST_URL, reason="Set CARTREMEDY_R1_TEST_DATABASE_URL for real PG RT-03 tests")
def test_idle_timeout_quarantines_and_blocks_late_release(monkeypatch):
    storage = PostgresStorage(PG_TEST_URL)
    device = f"rt03-device-{uuid4().hex}"
    monkeypatch.setenv("CARTREMEDY_DEVICE_SLOT_KEY", device)
    gate = InferenceGate(storage, server_key=device, boot_id="boot-rt03")

    async def boom():
        raise ProviderError("generation_idle_timeout")

    try:
        with pytest.raises(ProviderError, match="generation_idle_timeout"):
            asyncio.run(_execute_with_device_gate(
                storage=storage, server_url="http://127.0.0.1:9", worker_id="rt03-worker",
                boot_id="boot-rt03", request_id="req-idle", timeout=2.0, max_retries=0, call_fn=boom,
            ))
        with storage.connection() as conn:
            row = conn.execute(
                "SELECT state, last_reason FROM model_runtime_slots WHERE server_key=?", (device,),
            ).fetchone()
        assert row["state"] == "quarantined"
        assert "generation_idle_timeout" in row["last_reason"]
        with pytest.raises(SlotQuarantinedError):
            gate.try_acquire("req-next")
    finally:
        with storage.connection(write=True) as conn:
            conn.execute("DELETE FROM model_runtime_slots WHERE server_key=?", (device,))


@pytest.mark.skipif(not PG_TEST_URL, reason="Set CARTREMEDY_R1_TEST_DATABASE_URL for real PG RT-03 tests")
def test_incomplete_tool_call_releases_slot_for_next_request(monkeypatch):
    storage = PostgresStorage(PG_TEST_URL)
    device = f"rt03-device-{uuid4().hex}"
    monkeypatch.setenv("CARTREMEDY_DEVICE_SLOT_KEY", device)
    gate = InferenceGate(storage, server_key=device, boot_id="boot-rt03")

    async def boom():
        raise ProviderError("incomplete_tool_call")

    try:
        with pytest.raises(ProviderError, match="incomplete_tool_call"):
            asyncio.run(_execute_with_device_gate(
                storage=storage, server_url="http://127.0.0.1:9", worker_id="rt03-worker",
                boot_id="boot-rt03", request_id="req-incomplete", timeout=2.0, max_retries=0, call_fn=boom,
            ))
        lease = gate.try_acquire("req-next")
        assert lease is not None
        assert gate.release(lease)
    finally:
        with storage.connection(write=True) as conn:
            conn.execute("DELETE FROM model_runtime_slots WHERE server_key=?", (device,))
