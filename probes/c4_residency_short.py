"""C4: one managed gen → embedding → gen residency probe on explicit 5852."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time
from uuid import uuid4

import httpx

from cartremedy.context import embed
from cartremedy.runtime.model_profile import DEFAULT_MODEL_PROFILES
from cartremedy.runtime.provider import ModelRequest, build_provider
from cartremedy.runtime_control import DEFAULT_DEVICE_SLOT_KEY
from cartremedy.storage.postgres import PostgresStorage

# --- user-editable config ---
OUT = Path(os.environ.get("CARTREMEDY_RUN_DIR") or ".cache/cartremedy/evidence/T28/c4-short-probe")
PROFILE_ID = "qwen3.5-9b-8k-5852"
GEN_PROMPT = "Reply with exactly OK and nothing else."
EMBED_TEXT = "CartRemedy C4 residency conversion probe."
EXPECTED_GEN_DIGEST = "5852b52876b93f88a1d3b8f6a9888e3f6f904a38dff024a18f28831f6cbc1048"
EXPECTED_EMBED_DIGEST = "ac6da0dfba84a81fdbfbaf330198c33cd77c4cdfc53e8bc50eb581914a15621d"
PRESSURE_KEY = "kern.memorystatus_vm_pressure_level"
# --- end config ---


def write_json(name: str, payload) -> None:
    (OUT / name).write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n")


def swap_used() -> float:
    raw = subprocess.check_output(["sysctl", "-n", "vm.swapusage"], text=True)
    return float(re.search(r"used = ([\d.]+)M", raw)[1])


def ps_models() -> list[dict]:
    response = httpx.get("http://127.0.0.1:11434/api/ps", timeout=2.0, trust_env=False)
    response.raise_for_status()
    rows = []
    for item in response.json().get("models") or []:
        rows.append({
            "name": item.get("name") or item.get("model"),
            "digest": item.get("digest"),
            "size_vram": item.get("size_vram"),
            "context_length": item.get("context_length"),
        })
    return rows


def slot_row(storage) -> dict | None:
    with storage.connection() as conn:
        row = conn.execute(
            "SELECT state, owner_request_id, slot_epoch, boot_id FROM model_runtime_slots WHERE server_key=?",
            (DEFAULT_DEVICE_SLOT_KEY,),
        ).fetchone()
    return None if row is None else dict(row)


def sample(storage, baseline_swap: float, label: str) -> dict:
    level = int(subprocess.check_output(["sysctl", "-n", PRESSURE_KEY], text=True))
    current = swap_used()
    models = ps_models()
    names = {item["name"] for item in models}
    payload = {
        "label": label,
        "pressure_level": level,
        "swap_mib": current,
        "delta_mib": current - baseline_swap,
        "models": models,
        "both_resident": "qwen3.5:9b" in names and "qwen3-embedding:0.6b" in names,
        "slot": slot_row(storage),
    }
    with (OUT / "samples.jsonl").open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(payload, ensure_ascii=False) + "\n")
    if payload["both_resident"] or level != 1 or current - baseline_swap > 2048:
        raise RuntimeError(f"resource_or_mutex_gate:{payload}")
    return payload


async def generate(provider, request_id: str):
    return await provider.complete(ModelRequest(
        messages=[{"role": "user", "content": GEN_PROMPT}],
        tools=[],
        max_output=8,
        request_id=request_id,
        context_window=8192,
        profile_digest=provider.profile.profile_digest,
    ))


async def main_async() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    os.environ["CARTREMEDY_MANAGE_RESIDENCY"] = "1"
    db_url = os.environ["CARTREMEDY_DATABASE_URL"]
    storage = PostgresStorage(db_url)
    profile = DEFAULT_MODEL_PROFILES.resolve(PROFILE_ID)
    provider = build_provider(profile, storage=storage, worker_id="c4-short", boot_id="default")
    provider.verify_pinned_digest()
    baseline = swap_used()
    stop = threading.Event()
    sampler_error = []

    def poll():
        while not stop.wait(0.4):
            try:
                sample(storage, baseline, "poll")
            except Exception as exc:
                sampler_error.append(str(exc))
                stop.set()
                return

    thread = threading.Thread(target=poll, daemon=True)
    thread.start()
    result = {"profile_id": PROFILE_ID, "passed": False}
    try:
        result["l0"] = sample(storage, baseline, "l0")
        gen1 = await generate(provider, f"c4-gen1-{uuid4().hex}")
        result["gen1"] = {
            "content": gen1.content,
            "stop_reason": gen1.stop_reason,
            "input_tokens": gen1.input_tokens,
            "output_tokens": gen1.output_tokens,
            "after": sample(storage, baseline, "after-gen1"),
        }
        digest, vectors = await embed([EMBED_TEXT], storage=storage)
        result["embed"] = {
            "digest": digest,
            "dims": [len(vector) for vector in vectors],
            "after": sample(storage, baseline, "after-embed"),
        }
        gen2 = await generate(provider, f"c4-gen2-{uuid4().hex}")
        result["gen2"] = {
            "content": gen2.content,
            "stop_reason": gen2.stop_reason,
            "input_tokens": gen2.input_tokens,
            "output_tokens": gen2.output_tokens,
            "after": sample(storage, baseline, "after-gen2"),
        }
        if sampler_error:
            raise RuntimeError(sampler_error[0])
        result["passed"] = (
            bool(gen1.content.strip())
            and bool(gen2.content.strip())
            and digest == EXPECTED_EMBED_DIGEST
            and result["embed"]["dims"] == [1024]
            and not result["embed"]["after"]["both_resident"]
            and result["gen1"]["after"]["pressure_level"] == 1
            and result["embed"]["after"]["pressure_level"] == 1
            and result["gen2"]["after"]["pressure_level"] == 1
        )
        write_json("oracle.json", result)
        print(json.dumps({"passed": result["passed"], "gen1": gen1.content, "gen2": gen2.content, "dims": result["embed"]["dims"]}))
        return 0 if result["passed"] else 1
    except Exception as exc:
        result["error"] = str(exc)
        result["passed"] = False
        write_json("oracle.json", result)
        print(json.dumps({"passed": False, "error": str(exc)}))
        return 1
    finally:
        stop.set()
        thread.join(timeout=2)


def main() -> int:
    return asyncio.run(main_async())


if __name__ == "__main__":
    raise SystemExit(main())
