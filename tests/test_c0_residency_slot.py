"""C0: residency mutex, slot lifetime, and admission cleanup."""

import asyncio
import os
from uuid import uuid4

import pytest

from cartremedy.ollama import ProviderError
from cartremedy.runtime import residency
from cartremedy.runtime.provider import _execute_with_device_gate
from cartremedy.runtime_control import InferenceGate
from cartremedy.storage.postgres import PostgresStorage

PG_TEST_URL = os.environ.get("CARTREMEDY_R1_TEST_DATABASE_URL", "")


def test_admit_embedding_unloads_idle_ollama_9b_when_mlx_absent(monkeypatch):
    resident = [{"name": "qwen3.5:9b", "digest": "5852"}]
    stopped = []

    def models():
        return list(resident)

    def unload(name):
        stopped.append(name)
        resident[:] = [item for item in resident if item["name"] != name]
        return True

    monkeypatch.setattr(residency, "ollama_resident_models", models)
    monkeypatch.setattr(residency, "mlx_identity", lambda: None)
    monkeypatch.setattr(residency, "unload_if_idle", unload)
    after = residency.admit_embedding()
    assert stopped == ["qwen3.5:9b"]
    assert after["generation_residency"] == []
    assert after["embedding_residency"] == "UNLOADED"


def test_admit_embedding_leaves_unmanaged_models_untouched(monkeypatch):
    monkeypatch.setattr(residency, "ollama_resident_models", lambda: [{"name": "auditbot-glm-ocr-chat:q8_0"}])
    monkeypatch.setattr(residency, "mlx_identity", lambda: None)
    stopped = []
    monkeypatch.setattr(residency, "unload_if_idle", lambda name: stopped.append(name) or True)
    with pytest.raises(ProviderError, match="unmanaged_model_resident"):
        residency.admit_embedding()
    assert stopped == []


def test_admit_generation_unloads_idle_embedding(monkeypatch):
    resident = [{"name": "qwen3-embedding:0.6b"}]
    stopped = []

    def models():
        return list(resident)

    def unload(name):
        stopped.append(name)
        resident[:] = [item for item in resident if item["name"] != name]
        return True

    monkeypatch.setattr(residency, "ollama_resident_models", models)
    monkeypatch.setattr(residency, "mlx_identity", lambda: None)
    monkeypatch.setattr(residency, "unload_if_idle", unload)
    after = residency.admit_generation(target="ollama")
    assert stopped == ["qwen3-embedding:0.6b"]
    assert after["embedding_residency"] == "UNLOADED"


def test_embedding_unload_does_not_issue_extra_embed_request(monkeypatch):
    calls = []

    def fake_post(*_args, **_kwargs):
        calls.append("embed")
        raise AssertionError("embedding unload must not send another embed request")

    monkeypatch.setattr(residency.httpx, "post", fake_post)
    monkeypatch.setattr(residency, "ollama_resident_models", lambda: [])
    monkeypatch.setattr(
        residency.subprocess, "run",
        lambda *_args, **_kwargs: type("R", (), {"returncode": 0})(),
    )
    residency._stop_ollama_model("qwen3-embedding:0.6b")
    assert calls == []


@pytest.mark.skipif(not PG_TEST_URL, reason="Set CARTREMEDY_R1_TEST_DATABASE_URL for real PG C0 slot tests")
def test_embedding_unloads_before_slot_release(monkeypatch):
    storage = PostgresStorage(PG_TEST_URL)
    device = f"c0-device-{uuid4().hex}"
    monkeypatch.setenv("CARTREMEDY_DEVICE_SLOT_KEY", device)
    monkeypatch.setenv("CARTREMEDY_MANAGE_RESIDENCY", "1")
    events = []
    resident = [{"name": "qwen3.5:9b"}]

    def models():
        return list(resident)

    def admit():
        events.append("admit_embedding")
        resident[:] = [item for item in resident if item["name"] != "qwen3.5:9b"]
        resident.append({"name": "qwen3-embedding:0.6b"})
        return {"embedding_residency": "RESIDENT"}

    def release_embedding():
        events.append("release_embedding")
        resident[:] = [item for item in resident if item["name"] != "qwen3-embedding:0.6b"]

    original_release = InferenceGate.release

    def tracked_release(self, lease):
        events.append("release_slot")
        return original_release(self, lease)

    monkeypatch.setattr(residency, "ollama_resident_models", models)
    monkeypatch.setattr(residency, "mlx_identity", lambda: None)
    monkeypatch.setattr(residency, "admit_embedding", admit)
    monkeypatch.setattr(residency, "release_embedding", release_embedding)
    monkeypatch.setattr(InferenceGate, "release", tracked_release)

    async def embed_call():
        events.append("call_fn")
        return ([0.0] * 1024,)

    try:
        result = asyncio.run(_execute_with_device_gate(
            storage=storage, server_url="http://127.0.0.1:11434", worker_id="embedding",
            boot_id="boot-c0", request_id="req-embed", timeout=5.0, max_retries=0, call_fn=embed_call,
        ))
        assert result == ([0.0] * 1024,)
        assert events.index("release_embedding") < events.index("release_slot")
        assert events.index("call_fn") < events.index("release_embedding")
        gate = InferenceGate(storage, server_key=device, boot_id="boot-c0")
        lease = gate.try_acquire("req-next")
        assert lease is not None
        assert gate.release(lease)
    finally:
        with storage.connection(write=True) as conn:
            conn.execute("DELETE FROM model_runtime_slots WHERE server_key=?", (device,))


@pytest.mark.skipif(not PG_TEST_URL, reason="Set CARTREMEDY_R1_TEST_DATABASE_URL for real PG C0 slot tests")
def test_admission_unknown_does_not_leak_busy_slot(monkeypatch):
    storage = PostgresStorage(PG_TEST_URL)
    device = f"c0-device-{uuid4().hex}"
    monkeypatch.setenv("CARTREMEDY_DEVICE_SLOT_KEY", device)
    monkeypatch.setenv("CARTREMEDY_MANAGE_RESIDENCY", "1")

    def admit():
        raise ProviderError("residency_unknown")

    monkeypatch.setattr(residency, "admit_embedding", admit)

    async def unused():
        raise AssertionError("call_fn must not run after admission failure")

    try:
        with pytest.raises(ProviderError, match="residency_unknown"):
            asyncio.run(_execute_with_device_gate(
                storage=storage, server_url="http://127.0.0.1:11434", worker_id="embedding",
                boot_id="boot-c0", request_id="req-admit", timeout=5.0, max_retries=0, call_fn=unused,
            ))
        with storage.connection() as conn:
            row = conn.execute(
                "SELECT state FROM model_runtime_slots WHERE server_key=?", (device,),
            ).fetchone()
        assert row is not None
        assert row["state"] == "quarantined"
        gate = InferenceGate(storage, server_key=device, boot_id="boot-c0")
        with pytest.raises(Exception):
            gate.try_acquire("req-next")
    finally:
        with storage.connection(write=True) as conn:
            conn.execute("DELETE FROM model_runtime_slots WHERE server_key=?", (device,))


@pytest.mark.skipif(not PG_TEST_URL, reason="Set CARTREMEDY_R1_TEST_DATABASE_URL for real PG C0 slot tests")
def test_embedding_cleanup_failure_does_not_retry_or_release_early(monkeypatch):
    storage = PostgresStorage(PG_TEST_URL)
    device = f"c0-device-{uuid4().hex}"
    monkeypatch.setenv("CARTREMEDY_DEVICE_SLOT_KEY", device)
    monkeypatch.setenv("CARTREMEDY_MANAGE_RESIDENCY", "1")
    calls = {"n": 0}

    monkeypatch.setattr(residency, "admit_embedding", lambda: {"embedding_residency": "UNLOADED"})

    def boom():
        raise ProviderError("residency_unload_failed")

    monkeypatch.setattr(residency, "release_embedding", boom)

    async def embed_call():
        calls["n"] += 1
        return ([0.1] * 1024,)

    try:
        with pytest.raises(ProviderError, match="residency_unload_failed"):
            asyncio.run(_execute_with_device_gate(
                storage=storage, server_url="http://127.0.0.1:11434", worker_id="embedding",
                boot_id="boot-c0", request_id="req-cleanup", timeout=5.0, max_retries=1, call_fn=embed_call,
            ))
        assert calls["n"] == 1
        with storage.connection() as conn:
            row = conn.execute(
                "SELECT state FROM model_runtime_slots WHERE server_key=?", (device,),
            ).fetchone()
        assert row["state"] == "quarantined"
        gate = InferenceGate(storage, server_key=device, boot_id="boot-c0")
        with pytest.raises(Exception):
            gate.try_acquire("req-next")
    finally:
        with storage.connection(write=True) as conn:
            conn.execute("DELETE FROM model_runtime_slots WHERE server_key=?", (device,))


@pytest.mark.skipif(not PG_TEST_URL, reason="Set CARTREMEDY_R1_TEST_DATABASE_URL for real PG C0 slot tests")
def test_determined_admission_refusal_releases_slot(monkeypatch):
    storage = PostgresStorage(PG_TEST_URL)
    device = f"c0-device-{uuid4().hex}"
    monkeypatch.setenv("CARTREMEDY_DEVICE_SLOT_KEY", device)
    monkeypatch.setenv("CARTREMEDY_MANAGE_RESIDENCY", "1")

    def admit():
        raise ProviderError("competing_generator_resident")

    monkeypatch.setattr(residency, "admit_embedding", admit)

    async def unused():
        raise AssertionError("call_fn must not run after admission failure")

    try:
        with pytest.raises(ProviderError, match="competing_generator_resident"):
            asyncio.run(_execute_with_device_gate(
                storage=storage, server_url="http://127.0.0.1:11434", worker_id="embedding",
                boot_id="boot-c0", request_id="req-admit-determined", timeout=5.0, max_retries=0, call_fn=unused,
            ))
        gate = InferenceGate(storage, server_key=device, boot_id="boot-c0")
        lease = gate.try_acquire("req-next")
        assert lease is not None
        assert gate.release(lease)
    finally:
        with storage.connection(write=True) as conn:
            conn.execute("DELETE FROM model_runtime_slots WHERE server_key=?", (device,))


@pytest.mark.skipif(not PG_TEST_URL, reason="Set CARTREMEDY_R1_TEST_DATABASE_URL for real PG C0 slot tests")
def test_heartbeat_covers_slow_embedding_admission(monkeypatch):
    storage = PostgresStorage(PG_TEST_URL)
    device = f"c0-device-{uuid4().hex}"
    monkeypatch.setenv("CARTREMEDY_DEVICE_SLOT_KEY", device)
    monkeypatch.setenv("CARTREMEDY_MANAGE_RESIDENCY", "1")
    beats = {"n": 0}
    original = InferenceGate.heartbeat

    def tracked(self, lease):
        beats["n"] += 1
        return original(self, lease)

    def slow_admit():
        import time
        time.sleep(6)
        return {"embedding_residency": "UNLOADED"}

    monkeypatch.setattr(InferenceGate, "heartbeat", tracked)
    monkeypatch.setattr(residency, "admit_embedding", slow_admit)
    monkeypatch.setattr(residency, "release_embedding", lambda: None)

    async def embed_call():
        return ([0.0] * 1024,)

    try:
        result = asyncio.run(_execute_with_device_gate(
            storage=storage, server_url="http://127.0.0.1:11434", worker_id="embedding",
            boot_id="boot-c0", request_id="req-slow-admit", timeout=20.0, max_retries=0, call_fn=embed_call,
        ))
        assert result == ([0.0] * 1024,)
        assert beats["n"] >= 1
    finally:
        with storage.connection(write=True) as conn:
            conn.execute("DELETE FROM model_runtime_slots WHERE server_key=?", (device,))


@pytest.mark.skipif(not PG_TEST_URL, reason="Set CARTREMEDY_R1_TEST_DATABASE_URL for real PG C0 slot tests")
def test_second_worker_cannot_infer_while_embedding_holds_slot(monkeypatch):
    storage = PostgresStorage(PG_TEST_URL)
    device = f"c0-device-{uuid4().hex}"
    monkeypatch.setenv("CARTREMEDY_DEVICE_SLOT_KEY", device)
    monkeypatch.setenv("CARTREMEDY_MANAGE_RESIDENCY", "1")
    started = asyncio.Event()
    release_first = asyncio.Event()
    calls = {"embed": 0, "gen": 0}

    monkeypatch.setattr(residency, "admit_embedding", lambda: {"embedding_residency": "UNLOADED"})
    monkeypatch.setattr(residency, "release_embedding", lambda: None)
    monkeypatch.setattr(residency, "admit_generation", lambda **_kwargs: {"generation_residency": []})

    async def embed_call():
        calls["embed"] += 1
        started.set()
        await release_first.wait()
        return ([0.0] * 1024,)

    async def gen_call():
        calls["gen"] += 1
        return ("should-not-run",)

    async def _race():
        first = asyncio.create_task(_execute_with_device_gate(
            storage=storage, server_url="http://127.0.0.1:11434", worker_id="embedding",
            boot_id="boot-c0", request_id="req-embed-hold", timeout=8.0, max_retries=0, call_fn=embed_call,
        ))
        await started.wait()
        with pytest.raises(ProviderError, match="inference_slot_timeout"):
            await _execute_with_device_gate(
                storage=storage, server_url="http://127.0.0.1:11434", worker_id="api",
                boot_id="boot-c0", request_id="req-gen-compete", timeout=1.0, max_retries=0,
                call_fn=gen_call, queue_timeout_s=0.4,
            )
        release_first.set()
        result = await first
        assert result == ([0.0] * 1024,)

    try:
        asyncio.run(_race())
        assert calls == {"embed": 1, "gen": 0}
        gate = InferenceGate(storage, server_key=device, boot_id="boot-c0")
        lease = gate.try_acquire("req-next")
        assert lease is not None
        assert gate.release(lease)
    finally:
        with storage.connection(write=True) as conn:
            conn.execute("DELETE FROM model_runtime_slots WHERE server_key=?", (device,))
