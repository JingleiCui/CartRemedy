"""Offline unit tests for the P0 isolated kvq8 candidate profile and preflight guard."""

from __future__ import annotations

import asyncio
from pathlib import Path

from cartremedy.runtime.model_profile import DEFAULT_MODEL_PROFILES, verify_live_profile_digest
from probes import p0_kvq8_candidate as p0


def test_p0_kvq8_profile_is_isolated_and_preserves_historical_digests():
    hist_8k = DEFAULT_MODEL_PROFILES.resolve("qwen3.5-9b-8k")
    hist_16k = DEFAULT_MODEL_PROFILES.resolve("qwen3.5-9b-16k")
    old_5852 = DEFAULT_MODEL_PROFILES.resolve("qwen3.5-9b-8k-5852")
    kvq8 = DEFAULT_MODEL_PROFILES.resolve("qwen3.5-9b-8k-5852-kvq8")

    # Historical digests must not drift when optional KV-cache fields are added.
    assert hist_8k.profile_digest == "2a9b6fe861cdb9793f39ce21906552b737dc8109ebefdebb838bd713f2e43e36"
    assert hist_16k.profile_digest == "2e0aca554826b3308221b32f6a2456b977abe00deba11ac720b5a209dd681be3"
    assert old_5852.profile_digest == "0458f7efb6d12f29de9bb7ee5dc180e5450624e1eb8d0f06a72d090c217e159e"

    assert kvq8.model_tag == "qwen3.5:9b"
    assert kvq8.expected_digest == old_5852.expected_digest
    assert kvq8.context_window == 8192
    assert kvq8.kv_cache_type == "q8_0"
    assert kvq8.flash_attention is True
    assert kvq8.profile_digest != old_5852.profile_digest

    verify_live_profile_digest(
        kvq8,
        {
            "model": "qwen3.5:9b",
            "digest": kvq8.expected_digest,
            "version": "0.40.4",
            "details": {"quantization_level": "Q4_K_M"},
        },
    )


def test_parse_ollama_kv_runtime_detects_active_kvq8_and_rejects_f16_or_fallback():
    good_log = (
        'time=2026-12-22 level=INFO msg="server config" '
        'OLLAMA_FLASH_ATTENTION=true OLLAMA_KV_CACHE_TYPE=q8_0\n'
        'llama_kv_cache_init: cache_type_k = q8_0\n'
    )
    parsed_good = p0.parse_ollama_kv_runtime(good_log)
    assert parsed_good["proven_kvq8_and_flash"] is True
    assert parsed_good["observed_kv_cache_type"] == "q8_0"
    assert parsed_good["observed_flash_attention"] is True

    f16_log = 'OLLAMA_FLASH_ATTENTION=true OLLAMA_KV_CACHE_TYPE=f16\n'
    assert p0.parse_ollama_kv_runtime(f16_log)["proven_kvq8_and_flash"] is False

    no_fa_log = 'OLLAMA_FLASH_ATTENTION=false OLLAMA_KV_CACHE_TYPE=q8_0\n'
    assert p0.parse_ollama_kv_runtime(no_fa_log)["proven_kvq8_and_flash"] is False

    fallback_log = (
        'OLLAMA_FLASH_ATTENTION=true OLLAMA_KV_CACHE_TYPE=q8_0\n'
        'WARN flash attention not supported; falling back to f16\n'
    )
    assert p0.parse_ollama_kv_runtime(fallback_log)["proven_kvq8_and_flash"] is False


def test_p0_probe_refuses_occupied_port_without_killing(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(p0, "listening_pids_on_port", lambda port=11434: [65192])
    monkeypatch.setattr(p0, "pressure_level", lambda: 2)
    monkeypatch.setattr(p0, "swap_used_mib", lambda: 2047.06)

    def _never_start(*args, **kwargs):
        raise AssertionError("must not start daemon while port 11434 is occupied")

    monkeypatch.setattr(p0, "start_managed_ollama", _never_start)
    result = asyncio.run(p0.run_probe(tmp_path))
    assert result["passed"] is False
    assert result["admitted"] is False
    assert result["blocker"] == "port_11434_occupied_by_unmanaged_process"
    assert result["occupying_pids"] == [65192]


def test_l0_gate_rejects_pressure_2_and_swap_spike(monkeypatch, tmp_path: Path):
    samples_path = tmp_path / "samples.jsonl"
    monkeypatch.setattr(p0, "ollama_ps", lambda url=p0.OLLAMA_URL: [])
    monkeypatch.setattr(p0, "pressure_level", lambda: 2)
    monkeypatch.setattr(p0, "swap_used_mib", lambda: 2000.0)
    res_pressure = p0.run_l0_gate(samples_path=samples_path, samples=3, interval_s=0.0)
    assert res_pressure["admitted"] is False
    assert res_pressure["reason"] == "l0_pressure_level_2"

    swaps = iter([2000.0, 4100.0])
    monkeypatch.setattr(p0, "pressure_level", lambda: 1)
    monkeypatch.setattr(p0, "swap_used_mib", lambda: next(swaps))
    res_swap = p0.run_l0_gate(samples_path=samples_path, samples=3, interval_s=0.0)
    assert res_swap["admitted"] is False
    assert "l0_swap_delta_" in res_swap["reason"]
