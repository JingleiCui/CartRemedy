"""RT-04: residency observation, competing generator refusal, and embedding context."""

from cartremedy.context import EMBEDDING_NUM_CTX
from cartremedy.ollama import ProviderError
from cartremedy.runtime import residency


def test_embedding_context_is_reduced_from_default_32k():
    assert EMBEDDING_NUM_CTX == 2048


def test_observe_distinguishes_connection_residency_and_lease(monkeypatch):
    monkeypatch.setattr(residency, "ollama_resident_models", lambda: [{
        "name": "qwen3-embedding:0.6b", "digest": "abc", "size_vram": 1, "context_length": 2048,
    }])
    monkeypatch.setattr(residency, "mlx_identity", lambda: None)
    snapshot = residency.observe(slot_state="free")
    assert snapshot["provider_connection"]["ollama"] == "connected"
    assert snapshot["embedding_residency"] == "RESIDENT"
    assert snapshot["mlx_residency"] == "UNLOADED"
    assert snapshot["inference_execution"] == "IDLE"
    assert snapshot["device_lease"] == "free"


def test_admit_generation_refuses_unmanaged_resident_model(monkeypatch):
    monkeypatch.setattr(residency, "ollama_resident_models", lambda: [{"name": "qwen3-vl:8b"}])
    monkeypatch.setattr(residency, "mlx_identity", lambda: {"digest": "x"})
    try:
        residency.admit_generation(target="mlx")
        raise AssertionError("expected unmanaged_model_resident")
    except ProviderError as exc:
        assert exc.code == "unmanaged_model_resident"


def test_admit_ollama_refuses_resident_mlx(monkeypatch):
    monkeypatch.setattr(residency, "ollama_resident_models", lambda: [])
    monkeypatch.setattr(residency, "mlx_identity", lambda: {"digest": "x"})
    try:
        residency.admit_generation(target="ollama")
        raise AssertionError("expected competing_generator_resident")
    except ProviderError as exc:
        assert exc.code == "competing_generator_resident"


def test_admit_mlx_unloads_idle_9b_and_embedding(monkeypatch):
    resident = [
        {"name": "qwen3.5:9b"},
        {"name": "qwen3-embedding:0.6b"},
    ]
    stopped = []

    def models():
        return list(resident)

    def unload(name):
        stopped.append(name)
        resident[:] = [item for item in resident if item["name"] != name]
        return True

    monkeypatch.setattr(residency, "ollama_resident_models", models)
    monkeypatch.setattr(residency, "mlx_identity", lambda: {"digest": "x"})
    monkeypatch.setattr(residency, "unload_if_idle", unload)
    after = residency.admit_generation(target="mlx")
    assert stopped == ["qwen3-embedding:0.6b", "qwen3.5:9b"]
    assert after["embedding_residency"] == "UNLOADED"
    assert after["generation_residency"] == []
