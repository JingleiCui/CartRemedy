"""T05.1 tests for server-side ModelProfile registry, version pinning, drift rejection, and Lab config idempotency."""

import asyncio
import json

import httpx
import pytest

from cartremedy.ollama import ProviderError
from cartremedy.runtime.model_profile import (
    DEFAULT_MODEL_PROFILES,
    ModelCapabilities,
    ModelProfile,
    verify_live_profile_digest,
)
from cartremedy.runtime.provider import ModelRequest, OllamaProvider
from cartremedy.runtime.state import TaskState
from cartremedy.task_contract import prepare_task_decision


def test_ac_05_1a_two_registered_profiles_send_exact_tag_and_window(monkeypatch):
    """AC-05.1a: Two distinct registered ModelProfiles send their exact model_tag and context_window in native /api/chat payloads."""
    p9 = DEFAULT_MODEL_PROFILES.resolve("qwen3.5-9b-16k")
    p27 = DEFAULT_MODEL_PROFILES.resolve("qwen3.8-27b-8k")
    assert p9.model_tag == "qwen3.5:9b" and p9.context_window == 16384
    assert p27.model_tag == "qwen3.8:27b" and p27.context_window == 8192
    assert p9.profile_digest != p27.profile_digest

    captured = []

    class _FakeClient:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, json=None):
            captured.append((url, json))
            return httpx.Response(
                200,
                content=b'{"message":{"content":"ok","tool_calls":[]},"done_reason":"stop","prompt_eval_count":10,"eval_count":5}',
            )

    monkeypatch.setattr(httpx, "AsyncClient", _FakeClient)

    def pinned_metadata(profile):
        meta = {
            "model": profile.model_tag,
            "digest": profile.expected_digest,
            "version": profile.ollama_version,
        }
        if profile.quantization:
            meta["details"] = {"quantization_level": profile.quantization}
        return meta

    for prof in (p9, p27):
        prov = OllamaProvider(profile=prof)
        # complete() re-checks live weights for pinned profiles; keep this AC offline.
        monkeypatch.setattr(prov.endpoint, "metadata", lambda _model, meta=pinned_metadata(prof): meta)
        req = ModelRequest(
            request_id=f"req-{prof.profile_id}",
            messages=[{"role": "user", "content": "hi"}],
            tools=[],
            max_output=256,
            context_window=prof.context_window,
            profile_digest=prof.profile_digest,
        )
        res = asyncio.run(prov.complete(req))
        assert res.content == "ok"

    assert len(captured) == 2
    assert captured[0][1]["model"] == "qwen3.5:9b" and captured[0][1]["options"]["num_ctx"] == 16384
    assert captured[1][1]["model"] == "qwen3.8:27b" and captured[1][1]["options"]["num_ctx"] == 8192


def test_ac_05_1b_drift_unknown_profile_non_loopback_and_tampered_digest_rejected():
    """AC-05.1b: Unknown profile, non-loopback server_key, digest drift, and tampered request profile_digest are all rejected."""
    with pytest.raises(ValueError, match="unknown_model_profile"):
        DEFAULT_MODEL_PROFILES.resolve("gpt-5-remote")

    with pytest.raises(ValueError, match="loopback"):
        ModelProfile(
            profile_id="evil-remote",
            server_key="http://192.168.1.50:11434",
            model_tag="qwen3.5:9b",
            context_window=8192,
        )

    pinned = ModelProfile(
        profile_id="pinned-9b",
        server_key="http://127.0.0.1:11434",
        model_tag="qwen3.5:9b",
        expected_digest="sha256:aaaa1111",
        context_window=16384,
    )
    # Matching live digest passes
    verify_live_profile_digest(pinned, {"model": "qwen3.5:9b", "digest": "sha256:aaaa1111"})
    # Drifted live digest raises ProviderError("model_version_mismatch")
    with pytest.raises(ProviderError, match="model_version_mismatch"):
        verify_live_profile_digest(pinned, {"model": "qwen3.5:9b", "digest": "sha256:bbbb2222"})

    # Tampered request profile_digest rejected before network call
    prov = OllamaProvider(profile=pinned)
    bad_req = ModelRequest(
        request_id="req-tamper",
        messages=[{"role": "user", "content": "hi"}],
        tools=[],
        max_output=128,
        profile_digest="0" * 64,
    )
    with pytest.raises(ProviderError, match="model_version_mismatch"):
        asyncio.run(prov.complete(bad_req))


def test_ac_05_1c_legacy_task_state_without_profile_snapshot_stays_unknown():
    """AC-05.1c: Legacy TaskState JSON without model_profile_snapshot loads cleanly as None (unknown, never backfilled)."""
    legacy = TaskState.model_validate({"id": "t-old", "session_id": "s-old", "status": "succeeded"})
    assert legacy.model_profile_snapshot is None
