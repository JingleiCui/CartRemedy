"""P3 deterministic counterexamples for product startup path and daemon-bound runtime attestation."""

from __future__ import annotations

import os
from pathlib import Path
import socket
import subprocess

from fastapi.testclient import TestClient
import pytest

from cartremedy import cli
from cartremedy.api import create_app
from cartremedy.ollama import ProviderError
from cartremedy.runtime import daemon_identity as di
from cartremedy.runtime.model_profile import (
    DEFAULT_MODEL_PROFILES,
    DEFAULT_PRODUCT_PROFILE_ID,
)
from cartremedy.runtime.provider import OllamaProvider
from cartremedy.runtime.state import Principal
from cartremedy.storage import Storage


def test_p3_default_product_profile_is_kvq8_without_mutating_historical_profiles():
    assert DEFAULT_PRODUCT_PROFILE_ID == "qwen3.5-9b-8k-5852-kvq8"
    prof = DEFAULT_MODEL_PROFILES.resolve(DEFAULT_PRODUCT_PROFILE_ID)
    assert prof.kv_cache_type == "q8_0"
    assert prof.flash_attention is True
    assert prof.context_window == 8192

    # Historical profiles stay intact
    assert DEFAULT_MODEL_PROFILES.resolve("qwen3.5-9b-8k").profile_digest == (
        "2a9b6fe861cdb9793f39ce21906552b737dc8109ebefdebb838bd713f2e43e36"
    )
    assert DEFAULT_MODEL_PROFILES.resolve("qwen3.5-9b-16k").profile_digest == (
        "2e0aca554826b3308221b32f6a2456b977abe00deba11ac720b5a209dd681be3"
    )
    assert DEFAULT_MODEL_PROFILES.resolve("qwen3.5-9b-8k-5852").profile_digest == (
        "0458f7efb6d12f29de9bb7ee5dc180e5450624e1eb8d0f06a72d090c217e159e"
    )


def test_p3_runtime_attestation_rejects_wrong_kv_fa_off_fallback_and_unmanaged_daemon(monkeypatch, tmp_path: Path):
    good_log = tmp_path / "good.log"
    good_log.write_text(
        'OLLAMA_FLASH_ATTENTION:true OLLAMA_KV_CACHE_TYPE:q8_0\n'
        '--cache-type-k q8_0 --cache-type-v q8_0 --flash-attn on\n'
        'llama_context: flash_attn = enabled\n'
        'llama_kv_cache: K (q8_0): 68.00 MiB\n',
        encoding="utf-8",
    )
    f16_log = tmp_path / "f16.log"
    f16_log.write_text(
        'OLLAMA_FLASH_ATTENTION:true OLLAMA_KV_CACHE_TYPE:f16\n',
        encoding="utf-8",
    )
    fa_off_log = tmp_path / "fa_off.log"
    fa_off_log.write_text(
        'OLLAMA_FLASH_ATTENTION:false OLLAMA_KV_CACHE_TYPE:q8_0\n',
        encoding="utf-8",
    )
    fallback_log = tmp_path / "fallback.log"
    fallback_log.write_text(
        'OLLAMA_FLASH_ATTENTION:true OLLAMA_KV_CACHE_TYPE:q8_0\n'
        'WARN flash attention not supported; falling back to f16\n',
        encoding="utf-8",
    )
    engine_drift_log = tmp_path / "engine_drift.log"
    engine_drift_log.write_text(
        'OLLAMA_FLASH_ATTENTION:true OLLAMA_KV_CACHE_TYPE:q8_0\n'
        'llama_context: flash_attn = enabled\n'
        'llama_kv_cache: K (f16): 136.00 MiB\n',
        encoding="utf-8",
    )

    monkeypatch.setattr(di, "daemon_boot_id", lambda url: "local:11434:4242:bootA")
    monkeypatch.setattr(di, "_pid_open_log_paths", lambda pid: [str(good_log)] if pid == 4242 else [])

    att = di.verify_ollama_runtime_evidence(
        "http://127.0.0.1:11434",
        required_kv_cache_type="q8_0",
        required_flash_attention=True,
    )
    assert att["daemon_boot_id"] == "local:11434:4242:bootA"
    assert att["observed_kv_cache_type"] == "q8_0"
    assert att["observed_flash_attention"] is True
    assert att["engine_verified"] is True

    # Counterexample 1: effective KV type f16
    monkeypatch.setattr(di, "_pid_open_log_paths", lambda pid: [str(f16_log)])
    with pytest.raises(ProviderError, match="runtime_kv_cache_mismatch"):
        di.verify_ollama_runtime_evidence("http://127.0.0.1:11434", required_kv_cache_type="q8_0", required_flash_attention=True)

    # Counterexample 2: Flash Attention disabled
    monkeypatch.setattr(di, "_pid_open_log_paths", lambda pid: [str(fa_off_log)])
    with pytest.raises(ProviderError, match="runtime_flash_attention_disabled"):
        di.verify_ollama_runtime_evidence("http://127.0.0.1:11434", required_kv_cache_type="q8_0", required_flash_attention=True)

    # Counterexample 3: Fallback warning in log
    monkeypatch.setattr(di, "_pid_open_log_paths", lambda pid: [str(fallback_log)])
    with pytest.raises(ProviderError, match="runtime_kv_cache_mismatch"):
        di.verify_ollama_runtime_evidence("http://127.0.0.1:11434", required_kv_cache_type="q8_0", required_flash_attention=True)

    # Counterexample 4: Server config claims q8_0, but engine actually allocated K (f16)
    monkeypatch.setattr(di, "_pid_open_log_paths", lambda pid: [str(engine_drift_log)])
    with pytest.raises(ProviderError, match="runtime_kv_cache_mismatch"):
        di.verify_ollama_runtime_evidence("http://127.0.0.1:11434", required_kv_cache_type="q8_0", required_flash_attention=True)

    # Counterexample 5: Daemon replaced by unmanaged process with no bound log file
    monkeypatch.setattr(di, "daemon_boot_id", lambda url: "local:11434:9999:bootB")
    monkeypatch.setattr(di, "_pid_open_log_paths", lambda pid: [])
    with pytest.raises(ProviderError, match="runtime_attestation_unavailable"):
        di.verify_ollama_runtime_evidence("http://127.0.0.1:11434", required_kv_cache_type="q8_0", required_flash_attention=True)


def test_p3_health_ready_exposes_attestation_and_fails_closed_on_daemon_replacement(monkeypatch, tmp_path: Path):
    prof = DEFAULT_MODEL_PROFILES.resolve(DEFAULT_PRODUCT_PROFILE_ID)
    storage = Storage(tmp_path / "state.db")
    prov = OllamaProvider(profile=prof, storage=storage)
    live_meta = {
        "model": prof.model_tag,
        "digest": prof.expected_digest,
        "version": prof.ollama_version,
        "details": {"quantization_level": prof.quantization},
    }
    monkeypatch.setattr(prov.endpoint, "metadata", lambda _m: live_meta)
    good_log = tmp_path / "ollama.log"
    good_log.write_text("OLLAMA_FLASH_ATTENTION:true OLLAMA_KV_CACHE_TYPE:q8_0\n", encoding="utf-8")

    monkeypatch.setattr(di, "daemon_boot_id", lambda url: "local:11434:5151:boot1")
    monkeypatch.setattr(di, "_pid_open_log_paths", lambda pid: [str(good_log)] if pid == 5151 else [])

    app = create_app(
        storage,
        {"shop": Principal(actor_id="u1", role="shopping", tenant_id="t1")},
        provider=prov,
    )
    client = TestClient(app)

    r_ok = client.get("/health/ready")
    assert r_ok.status_code == 200
    body = r_ok.json()
    assert body["status"] == "ready"
    assert body["checks"]["profile_id"] == DEFAULT_PRODUCT_PROFILE_ID
    assert body["checks"]["profile_digest"] == prof.profile_digest
    assert body["checks"]["daemon_boot_id"] == "local:11434:5151:boot1"
    assert body["checks"]["runtime_attestation"]["observed_kv_cache_type"] == "q8_0"

    # Simulate daemon replaced underneath by an unmanaged process (PID 6262, no bound log)
    monkeypatch.setattr(di, "daemon_boot_id", lambda url: "local:11434:6262:boot2")
    r_fail = client.get("/health/ready")
    assert r_fail.status_code == 503
    assert r_fail.json()["checks"]["provider"] == "runtime_attestation_unavailable"


def test_p3_run_local_refuses_occupied_port_without_killing(tmp_path: Path):
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen(1)
    occupied_port = sock.getsockname()[1]
    try:
        env = {k: v for k, v in os.environ.items() if not k.startswith("CARTREMEDY_")}
        env.update({
            "CARTREMEDY_RUN_STATE_DIR": str(tmp_path / "state"),
            "CARTREMEDY_API_PORT": str(occupied_port),
            "CARTREMEDY_SHOPPER_TOKEN": "tok-a",
            "CARTREMEDY_MERCHANT_TOKEN": "tok-b",
            "CARTREMEDY_OPERATOR_TOKEN": "tok-c",
            "CARTREMEDY_SKIP_COMPOSE": "1",
        })
        result = subprocess.run(
            ["bash", "scripts/run-local.sh", "start"],
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert result.returncode != 0
        assert "already occupied" in (result.stderr + result.stdout)
    finally:
        sock.close()


def test_p3_cli_defaults_align_api_and_worker_to_kvq8():
    import inspect

    assert inspect.signature(cli.serve_api).parameters["model_profile"].default == DEFAULT_PRODUCT_PROFILE_ID
    assert inspect.signature(cli.run_worker).parameters["model_profile"].default == DEFAULT_PRODUCT_PROFILE_ID
