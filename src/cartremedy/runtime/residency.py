"""Observe and govern local model residency separately from provider, inference, and lease state."""

from __future__ import annotations

import os
import subprocess
import time

import httpx

from cartremedy.ollama import DEFAULT_URL, ProviderError

OLLAMA_URL = DEFAULT_URL
MLX_URL = "http://127.0.0.1:11436"
GENERATION_OLLAMA_MODELS = {"qwen3.5:9b"}
EMBEDDING_MODEL = "qwen3-embedding:0.6b"
PROJECT_OLLAMA_MODELS = GENERATION_OLLAMA_MODELS | {EMBEDDING_MODEL}
RESIDENCY_STATES = (
    "UNLOADED", "LOADING", "RESIDENT", "GENERATING", "UNLOADING", "UNKNOWN", "QUARANTINED",
)


def management_enabled() -> bool:
    return os.environ.get("CARTREMEDY_MANAGE_RESIDENCY", "") == "1"


def _get_json(url: str, timeout: float = 2.0):
    try:
        response = httpx.get(url, timeout=timeout, trust_env=False)
        if response.status_code != 200:
            return None
        return response.json()
    except (httpx.HTTPError, ValueError):
        return None


def ollama_resident_models() -> list[dict] | None:
    payload = _get_json(f"{OLLAMA_URL}/api/ps")
    if payload is None:
        return None
    return list(payload.get("models") or [])


def mlx_identity() -> dict | None:
    return _get_json(f"{MLX_URL}/cartremedy/model")


def observe(*, slot_state: str | None = None) -> dict:
    ollama_models = ollama_resident_models()
    mlx = mlx_identity()
    ollama_connection = "connected" if ollama_models is not None else "unavailable"
    mlx_connection = "connected" if mlx is not None else "unavailable"
    generators = []
    embedding = "UNLOADED"
    unknown = []
    if ollama_models is None:
        generators.append({"name": "ollama", "residency": "UNKNOWN"})
        embedding = "UNKNOWN"
    else:
        for model in ollama_models:
            name = model.get("name") or model.get("model")
            row = {
                "name": name,
                "digest": model.get("digest"),
                "size_vram": model.get("size_vram"),
                "context_length": model.get("context_length"),
                "residency": "RESIDENT",
            }
            if name in GENERATION_OLLAMA_MODELS:
                generators.append(row)
            elif name == EMBEDDING_MODEL:
                embedding = "RESIDENT"
            else:
                unknown.append(row)
    mlx_residency = "RESIDENT" if mlx is not None else "UNLOADED"
    execution = "GENERATING" if slot_state == "busy" else ("UNKNOWN" if slot_state == "quarantined" else "IDLE")
    lease = slot_state or "N/A"
    if slot_state == "quarantined":
        mlx_residency = "QUARANTINED" if mlx is not None else mlx_residency
    return {
        "provider_connection": {"ollama": ollama_connection, "mlx": mlx_connection},
        "generation_residency": generators,
        "embedding_residency": embedding,
        "mlx_residency": mlx_residency,
        "unknown_residency": unknown,
        "inference_execution": execution,
        "device_lease": lease,
        "states": RESIDENCY_STATES,
    }


def _stop_ollama_model(name: str) -> None:
    models = ollama_resident_models()
    if models is None:
        raise ProviderError("residency_unknown")
    if not any((item.get("name") or item.get("model")) == name for item in models):
        return
    subprocess.run(["ollama", "stop", name], check=False, capture_output=True, text=True)
    deadline = time.time() + 8
    while time.time() < deadline:
        models = ollama_resident_models()
        if models is None:
            raise ProviderError("residency_unknown")
        if not any((item.get("name") or item.get("model")) == name for item in models):
            return
        time.sleep(0.4)
    raise ProviderError("residency_unload_failed")


def unload_if_idle(name: str) -> bool:
    models = ollama_resident_models()
    if models is None:
        raise ProviderError("residency_unknown")
    if not any((item.get("name") or item.get("model")) == name for item in models):
        return False
    if name not in PROJECT_OLLAMA_MODELS:
        raise ProviderError("unmanaged_model_resident")
    _stop_ollama_model(name)
    return True


def admit_generation(*, target: str) -> dict:
    if ollama_resident_models() is None:
        raise ProviderError("residency_unknown")
    snapshot = observe()
    if snapshot["unknown_residency"]:
        raise ProviderError("unmanaged_model_resident")
    if snapshot["embedding_residency"] == "RESIDENT":
        unload_if_idle(EMBEDDING_MODEL)
    if target == "mlx":
        for model in snapshot["generation_residency"]:
            if model.get("name") in GENERATION_OLLAMA_MODELS:
                unload_if_idle(model["name"])
        if mlx_identity() is None:
            raise ProviderError("model_identity_unavailable")
    elif target == "ollama":
        if mlx_identity() is not None:
            raise ProviderError("competing_generator_resident")
    after = observe()
    if target == "mlx" and any(item.get("name") in GENERATION_OLLAMA_MODELS for item in after["generation_residency"]):
        raise ProviderError("competing_generator_resident")
    if after["embedding_residency"] == "RESIDENT":
        raise ProviderError("embedding_resident")
    return after


def admit_embedding() -> dict:
    if ollama_resident_models() is None:
        raise ProviderError("residency_unknown")
    snapshot = observe()
    if snapshot["unknown_residency"]:
        raise ProviderError("unmanaged_model_resident")
    for model in snapshot["generation_residency"]:
        name = model.get("name")
        if name in GENERATION_OLLAMA_MODELS:
            unload_if_idle(name)
    if mlx_identity() is not None:
        raise ProviderError("competing_generator_resident")
    after = observe()
    if any(item.get("name") in GENERATION_OLLAMA_MODELS for item in after["generation_residency"]):
        raise ProviderError("competing_generator_resident")
    return after


def release_embedding() -> None:
    unload_if_idle(EMBEDDING_MODEL)
