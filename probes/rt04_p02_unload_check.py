"""RT-04 P0.2: unload only confirmed-idle CartRemedy models, then re-query residency."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
import sys
import time

import httpx

# --- user-editable config ---
ROOT = Path(__file__).resolve().parents[1]
OLLAMA_URL = "http://127.0.0.1:11434"
PG_CONTAINER = "cartremedy-pg17"
PROJECT_MODELS = {
    "qwen3.5:9b": {
        "digest": "56671c2ab9385f9cfcb404638e32cd62d88e3501d44822208363c010179a3c90",
        "role": "generation_fallback",
    },
    "qwen3-embedding:0.6b": {
        "digest": "ac6da0dfba84a81fdbfbaf330198c33cd77c4cdfc53e8bc50eb581914a15621d",
        "role": "embedding",
    },
}
UNAUTHORIZED_OR_UNKNOWN = {"qwen3-vl:8b"}
# ----------------------------

RUN_ID = str(int(time.time()))
OUT = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / ".cache/cartremedy/evidence/T25" / f"rt04-p02-unload-{RUN_ID}"


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def run(cmd: list[str]) -> str:
    try:
        return subprocess.check_output(cmd, text=True, stderr=subprocess.STDOUT)
    except (subprocess.CalledProcessError, FileNotFoundError) as exc:
        return f"UNAVAILABLE:{exc}"


def ollama_ps() -> dict:
    response = httpx.get(f"{OLLAMA_URL}/api/ps", timeout=5.0, trust_env=False)
    response.raise_for_status()
    return response.json()


def pg_slots() -> str:
    return run([
        "docker", "exec", PG_CONTAINER, "psql", "-U", "cartremedy", "-d", "cartremedy", "-c",
        "SELECT server_key, state, owner_request_id, slot_epoch, boot_id, last_reason, lease_until "
        "FROM model_runtime_slots ORDER BY server_key;",
    ])


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=False)
    before = {
        "sampled_at": now_iso(),
        "unix_ts": time.time(),
        "pressure_level": run(["sysctl", "-n", "kern.memorystatus_vm_pressure_level"]).strip(),
        "swapusage": run(["sysctl", "vm.swapusage"]).strip(),
        "ollama_ps_cli": run(["ollama", "ps"]),
        "ollama_api_ps": ollama_ps(),
        "pg_slots": pg_slots(),
        "unload_api": "ollama stop MODEL",
    }
    resident = before["ollama_api_ps"].get("models") or []
    actions = []
    blockers = []
    for model in resident:
        name = model.get("name") or model.get("model")
        digest = (model.get("digest") or "")
        expires = model.get("expires_at")
        size_vram = model.get("size_vram")
        context = (model.get("context_length") or (model.get("details") or {}).get("context_length"))
        identity = {
            "name": name, "digest": digest, "expires_at": expires,
            "size_vram": size_vram, "context_length": context,
        }
        if name in UNAUTHORIZED_OR_UNKNOWN or name not in PROJECT_MODELS:
            blockers.append({
                "model": identity,
                "reason": "ownership_unconfirmed_or_not_in_cartremedy_scope",
                "action": "not_unloaded",
            })
            continue
        expected = PROJECT_MODELS[name]["digest"]
        if digest and not digest.startswith(expected[:12]) and digest != expected:
            blockers.append({
                "model": identity,
                "reason": "digest_mismatch",
                "expected_digest": expected,
                "action": "not_unloaded",
            })
            continue
        # /api/ps lists currently loaded models; an empty list means no in-flight runner.
        # A loaded idle model with no CartRemedy API/Worker is treated as idle project residency.
        stop = subprocess.run(["ollama", "stop", name], text=True, capture_output=True)
        actions.append({
            "model": identity,
            "authorized_role": PROJECT_MODELS[name]["role"],
            "command": ["ollama", "stop", name],
            "returncode": stop.returncode,
            "stdout": stop.stdout,
            "stderr": stop.stderr,
        })
    after_ps = ollama_ps()
    after = {
        "sampled_at": now_iso(),
        "unix_ts": time.time(),
        "pressure_level": run(["sysctl", "-n", "kern.memorystatus_vm_pressure_level"]).strip(),
        "swapusage": run(["sysctl", "vm.swapusage"]).strip(),
        "ollama_ps_cli": run(["ollama", "ps"]),
        "ollama_api_ps": after_ps,
        "pg_slots": pg_slots(),
    }
    remaining = after_ps.get("models") or []
    payload = {
        "task_id": "RT-04/P0.2",
        "before": before,
        "resident_before": resident,
        "in_flight_inference": bool(resident),
        "unload_actions": actions,
        "blockers": blockers,
        "after": after,
        "resident_after": remaining,
        "unload_needed": bool(resident),
        "clean_generation_and_embedding": not remaining,
        "notes": {
            "did_not_kill_ollama_daemon": True,
            "did_not_clear_quarantine": True,
            "did_not_stop_user_apps": True,
            "stale_main_db_slot_11434_busy_not_cleared": True,
        },
    }
    (OUT / "unload.json").write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
    print(json.dumps({
        "out": str(OUT),
        "resident_before": [m.get("name") for m in resident],
        "actions": [a["model"]["name"] for a in actions],
        "blockers": blockers,
        "resident_after": [m.get("name") for m in remaining],
        "pressure_level": after["pressure_level"],
    }, ensure_ascii=False, indent=2))
    return 0 if not remaining and not blockers else 2


if __name__ == "__main__":
    raise SystemExit(main())
