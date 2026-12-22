"""P0 isolated local lower-memory candidate probe: qwen3.5-9b-8k-5852-kvq8 (KV-cache q8_0 + Flash Attention).

Runs strictly on a self-managed Ollama daemon on 127.0.0.1:11434. Never kills
unmanaged user processes or existing Ollama daemons; refuses to start if port
11434 is already occupied. Verifies L0 stability, effective KV-cache q8_0 and
Flash Attention from Ollama runtime logs, minimal text + native tool call, and
embedding residency mutex under the unchanged E9-02 resource gate.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import threading
import time
from uuid import uuid4

import httpx

from cartremedy.context import embed
from cartremedy.runtime.daemon_identity import daemon_boot_id
from cartremedy.runtime.model_profile import DEFAULT_MODEL_PROFILES
from cartremedy.runtime.provider import ModelRequest, build_provider
from cartremedy.runtime.residency import EMBEDDING_MODEL, unload_if_idle
from cartremedy.storage.postgres import PostgresStorage

# --- user-editable config ---
OUT = Path(
    os.environ.get("CARTREMEDY_RUN_DIR")
    or f".cache/cartremedy/evidence/T28/p0-kvq8-{int(time.time())}"
)
PROFILE_ID = "qwen3.5-9b-8k-5852-kvq8"
OLLAMA_HOST = "127.0.0.1:11434"
OLLAMA_URL = f"http://{OLLAMA_HOST}"
EXPECTED_GEN_DIGEST = "5852b52876b93f88a1d3b8f6a9888e3f6f904a38dff024a18f28831f6cbc1048"
EXPECTED_EMBED_DIGEST = "ac6da0dfba84a81fdbfbaf330198c33cd77c4cdfc53e8bc50eb581914a15621d"
L0_SAMPLES = 3
L0_INTERVAL_S = 15.0
MAX_SWAP_DELTA_MIB = 2048.0
PRESSURE_KEY = "kern.memorystatus_vm_pressure_level"
TEXT_PROMPT = "Reply with exactly OK and nothing else."
TOOL_PROMPT = "Look up SKU AR-1301 using the lookup_sku tool."
EMBED_TEXT = "CartRemedy P0 kvq8 residency probe."
KEEP_DAEMON = os.environ.get("CARTREMEDY_P0_KEEP_DAEMON", "0") == "1"
# --- end config ---

MINIMAL_TOOL_SCHEMA = [
    {
        "type": "function",
        "function": {
            "name": "lookup_sku",
            "description": "Look up a product by SKU identifier.",
            "parameters": {
                "type": "object",
                "properties": {"sku": {"type": "string"}},
                "required": ["sku"],
            },
        },
    }
]


def write_json(out_dir: Path, name: str, payload: dict) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / name).write_text(
        json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


def pressure_level() -> int:
    return int(subprocess.check_output(["sysctl", "-n", PRESSURE_KEY], text=True).strip())


def swap_used_mib() -> float:
    raw = subprocess.check_output(["sysctl", "-n", "vm.swapusage"], text=True)
    match = re.search(r"used = ([\d.]+)M", raw)
    if not match:
        raise RuntimeError(f"swapusage_parse_failed:{raw.strip()}")
    return float(match.group(1))


def listening_pids_on_port(port: int = 11434) -> list[int]:
    result = subprocess.run(
        ["lsof", "-nP", "-iTCP:" + str(port), "-sTCP:LISTEN", "-t"],
        capture_output=True,
        text=True,
        check=False,
    )
    pids = []
    for line in result.stdout.splitlines():
        line = line.strip()
        if line.isdigit():
            pids.append(int(line))
    return sorted(set(pids))


def ollama_ps(url: str = OLLAMA_URL) -> list[dict]:
    resp = httpx.get(f"{url}/api/ps", timeout=3.0, trust_env=False)
    resp.raise_for_status()
    return [
        {
            "name": item.get("name") or item.get("model"),
            "digest": item.get("digest"),
            "size_vram": item.get("size_vram"),
            "context_length": item.get("context_length"),
        }
        for item in (resp.json().get("models") or [])
    ]


def ollama_tags_digest(model_tag: str, url: str = OLLAMA_URL) -> str | None:
    resp = httpx.get(f"{url}/api/tags", timeout=3.0, trust_env=False)
    resp.raise_for_status()
    for item in resp.json().get("models") or []:
        if item.get("name") == model_tag or item.get("model") == model_tag:
            return item.get("digest")
    return None


def parse_ollama_kv_runtime(log_text: str) -> dict:
    """Extract observed KV-cache type and Flash Attention status from Ollama debug logs."""
    kv_match = re.search(
        r"(?:OLLAMA_KV_CACHE_TYPE|kv_cache_type|cache_type_k|kv\.type|KvCacheType)[=:\s\"']+([a-z0-9_]+)",
        log_text,
        re.IGNORECASE,
    )
    fa_match = re.search(
        r"(?:OLLAMA_FLASH_ATTENTION|flash_attention|FlashAttention|flash_attn)[=:\s\"']+(true|false|1|0)",
        log_text,
        re.IGNORECASE,
    )
    fallback_match = re.search(
        r"(?:kv cache quantization.*disabled|falling back to f16|flash attention.*not supported|flash attention.*disabled)",
        log_text,
        re.IGNORECASE,
    )
    kv_type = kv_match.group(1).lower() if kv_match else None
    fa_raw = fa_match.group(1).lower() if fa_match else None
    fa_enabled = True if fa_raw in {"true", "1"} else (False if fa_raw in {"false", "0"} else None)
    return {
        "observed_kv_cache_type": kv_type,
        "observed_flash_attention": fa_enabled,
        "fallback_warning": fallback_match.group(0) if fallback_match else None,
        "proven_kvq8_and_flash": (
            kv_type == "q8_0" and fa_enabled is True and fallback_match is None
        ),
    }


def check_resource_gate(
    *,
    baseline_swap: float,
    label: str,
    samples_path: Path,
    url: str = OLLAMA_URL,
) -> dict:
    level = pressure_level()
    swap = swap_used_mib()
    delta = round(swap - baseline_swap, 2)
    models = ollama_ps(url)
    names = {m["name"] for m in models}
    sample = {
        "ts": datetime.now(UTC).isoformat(),
        "label": label,
        "pressure_level": level,
        "swap_mib": swap,
        "swap_delta_mib": delta,
        "models": models,
        "both_resident": "qwen3.5:9b" in names and EMBEDDING_MODEL in names,
    }
    with samples_path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(sample, ensure_ascii=False) + "\n")
    if sample["both_resident"]:
        raise RuntimeError(f"residency_mutex_violation:{sample}")
    if level != 1:
        raise RuntimeError(f"resource_pressure_stop:level={level}")
    if delta > MAX_SWAP_DELTA_MIB:
        raise RuntimeError(f"resource_swap_stop:delta={delta}")
    return sample


def run_l0_gate(
    *,
    samples_path: Path,
    samples: int = L0_SAMPLES,
    interval_s: float = L0_INTERVAL_S,
    url: str = OLLAMA_URL,
) -> dict:
    collected = []
    baseline_swap: float | None = None
    t0 = time.monotonic()
    for idx in range(samples):
        if idx > 0:
            time.sleep(interval_s)
        level = pressure_level()
        swap = swap_used_mib()
        if baseline_swap is None:
            baseline_swap = swap
        delta = round(swap - baseline_swap, 2)
        models = ollama_ps(url)
        row = {
            "ts": datetime.now(UTC).isoformat(),
            "label": f"l0_{idx + 1}",
            "pressure_level": level,
            "swap_mib": swap,
            "swap_delta_mib": delta,
            "models": models,
        }
        collected.append(row)
        with samples_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
        if models:
            return {"admitted": False, "reason": "ollama_not_empty_at_l0", "samples": collected}
        if level != 1:
            return {"admitted": False, "reason": f"l0_pressure_level_{level}", "samples": collected}
        if delta > MAX_SWAP_DELTA_MIB:
            return {"admitted": False, "reason": f"l0_swap_delta_{delta}", "samples": collected}
    return {
        "admitted": True,
        "baseline_swap_mib": baseline_swap,
        "span_s": round(time.monotonic() - t0, 2),
        "samples": collected,
    }


def start_managed_ollama(log_path: Path) -> subprocess.Popen:
    env = os.environ.copy()
    env["OLLAMA_HOST"] = OLLAMA_HOST
    env["OLLAMA_FLASH_ATTENTION"] = "1"
    env["OLLAMA_KV_CACHE_TYPE"] = "q8_0"
    env["OLLAMA_DEBUG"] = "1"
    env["OLLAMA_NO_CLOUD"] = "1"
    env["OLLAMA_NUM_PARALLEL"] = "1"
    env["OLLAMA_MAX_LOADED_MODELS"] = "1"
    log_handle = log_path.open("w", encoding="utf-8")
    proc = subprocess.Popen(
        ["ollama", "serve"],
        stdout=log_handle,
        stderr=subprocess.STDOUT,
        env=env,
        start_new_session=True,
    )
    deadline = time.monotonic() + 15.0
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"managed_ollama_exited_early:{proc.returncode}")
        try:
            resp = httpx.get(f"{OLLAMA_URL}/api/version", timeout=1.5, trust_env=False)
            if resp.status_code == 200:
                return proc
        except httpx.HTTPError:
            time.sleep(0.3)
    stop_managed_ollama(proc)
    raise RuntimeError("managed_ollama_ready_timeout")


def stop_managed_ollama(proc: subprocess.Popen | None) -> None:
    if proc is None or proc.poll() is not None:
        return
    try:
        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=10)
    except (ProcessLookupError, subprocess.TimeoutExpired):
        proc.kill()
        proc.wait(timeout=5)


async def run_probe(out_dir: Path = OUT) -> dict:
    out_dir.mkdir(parents=True, exist_ok=True)
    samples_path = out_dir / "samples.jsonl"
    log_path = out_dir / "ollama-managed.log"
    summary: dict = {
        "date": datetime.now(UTC).strftime("%Y-%m-%d"),
        "gate": "P0-kvq8",
        "profile_id": PROFILE_ID,
        "admitted": False,
        "passed": False,
    }

    existing = listening_pids_on_port(11434)
    if existing:
        summary["blocker"] = "port_11434_occupied_by_unmanaged_process"
        summary["occupying_pids"] = existing
        summary["current_pressure_level"] = pressure_level()
        summary["current_swap_mib"] = swap_used_mib()
        write_json(out_dir, "summary.public.json", summary)
        return summary

    proc: subprocess.Popen | None = None
    try:
        proc = start_managed_ollama(log_path)
        l0 = run_l0_gate(samples_path=samples_path)
        summary["l0"] = {
            "admitted": l0["admitted"],
            "reason": l0.get("reason"),
            "baseline_swap_mib": l0.get("baseline_swap_mib"),
            "span_s": l0.get("span_s"),
            "sample_count": len(l0["samples"]),
        }
        if not l0["admitted"]:
            summary["blocker"] = l0.get("reason")
            write_json(out_dir, "summary.public.json", summary)
            return summary

        baseline_swap = float(l0["baseline_swap_mib"])
        os.environ["CARTREMEDY_MANAGE_RESIDENCY"] = "1"
        profile = DEFAULT_MODEL_PROFILES.resolve(PROFILE_ID)
        db_url = os.environ.get("CARTREMEDY_DATABASE_URL", "")
        storage = PostgresStorage(db_url) if db_url else None
        boot_id = daemon_boot_id(OLLAMA_URL)
        provider = build_provider(profile, storage=storage, worker_id="p0-kvq8", boot_id=boot_id)
        live_meta = provider.verify_pinned_digest()
        embed_digest = ollama_tags_digest(EMBEDDING_MODEL)
        if embed_digest != EXPECTED_EMBED_DIGEST:
            raise RuntimeError(f"embedding_digest_mismatch:{embed_digest}")

        stop_poll = threading.Event()
        poll_err: list[str] = []

        def poll():
            while not stop_poll.wait(1.0):
                try:
                    check_resource_gate(baseline_swap=baseline_swap, label="poll", samples_path=samples_path)
                except Exception as exc:
                    poll_err.append(str(exc))
                    stop_poll.set()
                    return

        thread = threading.Thread(target=poll, daemon=True)
        thread.start()
        try:
            text_res = await provider.complete(ModelRequest(
                messages=[{"role": "user", "content": TEXT_PROMPT}],
                tools=[],
                max_output=16,
                request_id=f"p0-text-{uuid4().hex[:8]}",
                context_window=profile.context_window,
                profile_digest=profile.profile_digest,
            ))
            check_resource_gate(baseline_swap=baseline_swap, label="after_text", samples_path=samples_path)

            tool_res = await provider.complete(ModelRequest(
                messages=[{"role": "user", "content": TOOL_PROMPT}],
                tools=MINIMAL_TOOL_SCHEMA,
                max_output=128,
                request_id=f"p0-tool-{uuid4().hex[:8]}",
                context_window=profile.context_window,
                profile_digest=profile.profile_digest,
            ))
            check_resource_gate(baseline_swap=baseline_swap, label="after_tool", samples_path=samples_path)

            emb_digest_live, vecs = await embed([EMBED_TEXT], url=OLLAMA_URL, storage=storage)
            vec = vecs[0] if vecs else []
            check_resource_gate(baseline_swap=baseline_swap, label="after_embed", samples_path=samples_path)
            unload_if_idle(EMBEDDING_MODEL)
        finally:
            stop_poll.set()
            thread.join(timeout=3)

        if poll_err:
            raise RuntimeError(poll_err[0])

        runtime_log = parse_ollama_kv_runtime(log_path.read_text(encoding="utf-8", errors="replace"))
        tool_ok = any(
            call.name == "lookup_sku" and call.arguments.get("sku") == "AR-1301"
            for call in tool_res.calls
        )
        summary["runtime_fingerprint"] = {
            "profile_id": profile.profile_id,
            "profile_digest": profile.profile_digest,
            "model_tag": profile.model_tag,
            "model_digest": (live_meta or {}).get("digest"),
            "embedding_model": EMBEDDING_MODEL,
            "embedding_digest": embed_digest,
            "context_window": profile.context_window,
            "daemon_version": (live_meta or {}).get("version"),
            "daemon_boot_id": boot_id,
            **runtime_log,
        }
        summary["text_check"] = {"ok": bool(text_res.content.strip()), "content": text_res.content.strip()[:64]}
        summary["tool_check"] = {
            "ok": tool_ok,
            "calls": [c.model_dump(mode="json") for c in tool_res.calls],
        }
        summary["embed_check"] = {"ok": len(vec) == 1024 and emb_digest_live == EXPECTED_EMBED_DIGEST, "dims": len(vec), "digest": emb_digest_live}
        summary["admitted"] = True
        summary["passed"] = bool(
            runtime_log["proven_kvq8_and_flash"]
            and summary["text_check"]["ok"]
            and summary["tool_check"]["ok"]
            and summary["embed_check"]["ok"]
        )
        if not runtime_log["proven_kvq8_and_flash"]:
            summary["blocker"] = "kvq8_or_flash_attention_not_proven_in_runtime_log"
        write_json(out_dir, "summary.public.json", summary)
        return summary
    except Exception as exc:
        summary["blocker"] = str(exc)
        write_json(out_dir, "summary.public.json", summary)
        return summary
    finally:
        if not KEEP_DAEMON:
            stop_managed_ollama(proc)


def main() -> int:
    result = asyncio.run(run_probe(OUT))
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0 if result.get("passed") else 1


if __name__ == "__main__":
    sys.exit(main())
