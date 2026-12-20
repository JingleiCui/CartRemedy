"""RT-04 P0.1: timestamped residency and resource snapshot. Records only; does not unload."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
import sys
import time

import httpx

ROOT = Path(__file__).resolve().parents[1]
RUN_ID = str(int(time.time()))
OUT = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / ".cache/cartremedy/evidence/T25" / f"rt04-p01-snapshot-{RUN_ID}"
OLLAMA_URL = "http://127.0.0.1:11434"
MLX_URL = "http://127.0.0.1:11436"
PG_CONTAINER = "cartremedy-pg17"
HIGH_MEM_LIMIT = 12


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def run(cmd: list[str]) -> str:
    try:
        return subprocess.check_output(cmd, text=True, stderr=subprocess.STDOUT)
    except (subprocess.CalledProcessError, FileNotFoundError) as exc:
        return f"UNAVAILABLE:{exc}"


def http_json(url: str):
    try:
        response = httpx.get(url, timeout=2.0, trust_env=False)
        return {"status": response.status_code, "body": response.json() if response.headers.get("content-type", "").startswith("application/json") else response.text}
    except Exception as exc:
        return {"status": None, "error": type(exc).__name__, "detail": str(exc)}


def pids_matching(pattern: str) -> list[dict]:
    raw = run(["pgrep", "-fl", pattern])
    rows = []
    if raw.startswith("UNAVAILABLE") or not raw.strip():
        return rows
    for line in raw.splitlines():
        parts = line.split(None, 1)
        if not parts:
            continue
        pid = int(parts[0])
        rss = run(["ps", "-o", "rss=", "-p", str(pid)]).strip()
        rows.append({
            "pid": pid,
            "cmd": parts[1] if len(parts) > 1 else "",
            "rss_bytes_ps": int(rss) * 1024 if rss.isdigit() else None,
        })
    return rows


def top_memory() -> list[dict]:
    raw = run(["ps", "-axo", "rss=,pid=,comm="])
    rows = []
    for line in raw.splitlines():
        parts = line.split(None, 2)
        if len(parts) < 3 or not parts[0].isdigit():
            continue
        rows.append({"rss_bytes_ps": int(parts[0]) * 1024, "pid": int(parts[1]), "comm": parts[2]})
    rows.sort(key=lambda item: item["rss_bytes_ps"], reverse=True)
    return rows[:HIGH_MEM_LIMIT]


def pg_slot() -> dict:
    sql = "SELECT server_key, state, owner_request_id, slot_epoch, boot_id, last_reason, lease_until FROM model_runtime_slots;"
    raw = run(["docker", "exec", "cartremedy-pg17", "psql", "-U", "cartremedy", "-d", "cartremedy", "-c", sql])
    return {"raw": raw}


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=False)
    sampled_at = now_iso()
    snapshot = {
        "task_id": "RT-04/P0.1",
        "sampled_at": sampled_at,
        "unix_ts": time.time(),
        "pressure_level": run(["sysctl", "-n", "kern.memorystatus_vm_pressure_level"]).strip(),
        "swapusage": run(["sysctl", "vm.swapusage"]).strip(),
        "vm_stat": run(["vm_stat"]),
        "memory_pressure": run(["memory_pressure", "-Q"]),
        "ollama_ps_cli": run(["ollama", "ps"]),
        "ollama_api_ps": http_json(f"{OLLAMA_URL}/api/ps"),
        "ollama_api_tags": http_json(f"{OLLAMA_URL}/api/tags"),
        "mlx_model": http_json(f"{MLX_URL}/cartremedy/model"),
        "mlx_memory": http_json(f"{MLX_URL}/cartremedy/memory"),
        "mlx_processes": pids_matching("serve-mlx-local.py|mlx_lm.server"),
        "cartremedy_api_worker": pids_matching("cartremedy (serve|worker)|uvicorn"),
        "ollama_processes": pids_matching("ollama"),
        "pg_container_stats": run(["docker", "stats", "--no-stream", PG_CONTAINER]),
        "pg_slots": pg_slot(),
        "high_memory_processes_ps_rss": top_memory(),
        "notes": {
            "ps_rss_not_mlx_unified_memory": True,
            "unload_performed": False,
        },
    }
    (OUT / "snapshot.json").write_text(json.dumps(snapshot, indent=2, ensure_ascii=False) + "\n")
    print(json.dumps({
        "out": str(OUT),
        "sampled_at": sampled_at,
        "pressure_level": snapshot["pressure_level"],
        "swapusage": snapshot["swapusage"],
        "ollama_ps": snapshot["ollama_ps_cli"].strip(),
        "mlx_memory": snapshot["mlx_memory"],
        "mlx_processes": snapshot["mlx_processes"],
        "api_worker": snapshot["cartremedy_api_worker"],
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
