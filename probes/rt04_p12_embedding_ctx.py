"""RT-04 P1.2 follow-up: embedding context length, runner RSS, and unload."""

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
EMBED_MODEL = "qwen3-embedding:0.6b"
CONTEXTS = (512, 2048, 8192)
QUERY = "CartRemedy return policy unused item"
# ----------------------------

RUN_ID = str(int(time.time()))
OUT = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / ".cache/cartremedy/evidence/T25" / f"rt04-p12-embedding-ctx-{RUN_ID}"


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def ollama_procs() -> list[dict]:
    raw = subprocess.check_output(["ps", "-axo", "rss=,pid=,comm="], text=True)
    rows = []
    for line in raw.splitlines():
        parts = line.split(None, 2)
        if len(parts) < 3:
            continue
        comm = parts[2]
        if "ollama" in comm.lower() or "runner" in comm.lower():
            rows.append({"rss_bytes_ps": int(parts[0]) * 1024, "pid": int(parts[1]), "comm": comm})
    return rows


def ps() -> dict:
    response = httpx.get(f"{OLLAMA_URL}/api/ps", timeout=5.0, trust_env=False)
    response.raise_for_status()
    return response.json()


def snapshot(label: str) -> dict:
    payload = {
        "label": label,
        "sampled_at": now_iso(),
        "pressure_level": subprocess.check_output(["sysctl", "-n", "kern.memorystatus_vm_pressure_level"], text=True).strip(),
        "swapusage": subprocess.check_output(["sysctl", "vm.swapusage"], text=True).strip(),
        "memory_pressure_q": subprocess.check_output(["memory_pressure", "-Q"], text=True).strip(),
        "ollama_api_ps": ps(),
        "ollama_ps_cli": subprocess.check_output(["ollama", "ps"], text=True),
        "ollama_procs_ps_rss": ollama_procs(),
    }
    with (OUT / "samples.jsonl").open("a") as handle:
        handle.write(json.dumps(payload, ensure_ascii=False) + "\n")
    print(label, payload["pressure_level"], payload["ollama_ps_cli"].strip().splitlines()[-1:], flush=True)
    return payload


def embed(*, options: dict | None = None, keep_alive=None) -> dict:
    payload: dict = {"model": EMBED_MODEL, "input": [QUERY], "truncate": False}
    if options:
        payload["options"] = options
    if keep_alive is not None:
        payload["keep_alive"] = keep_alive
    started = time.perf_counter()
    response = httpx.post(f"{OLLAMA_URL}/api/embed", json=payload, timeout=120.0, trust_env=False)
    body = response.json() if response.headers.get("content-type", "").startswith("application/json") else {"raw": response.text}
    vector = (body.get("embeddings") or [[]])[0]
    return {
        "status": response.status_code,
        "elapsed_s": time.perf_counter() - started,
        "dim": len(vector),
        "error": body.get("error"),
        "vector_head": vector[:4],
    }


def unload() -> dict:
    result = embed(keep_alive=0)
    time.sleep(2)
    cli = subprocess.run(["ollama", "stop", EMBED_MODEL], text=True, capture_output=True)
    time.sleep(1)
    return {"keep_alive_0": result, "stop_returncode": cli.returncode, "ps": ps()}


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=False)
    rows = []
    snapshot("before")
    default = embed()
    rows.append({"kind": "default_gpu", "result": default, "sample": snapshot("default_gpu")})
    rows.append({"kind": "unload_after_default", "result": unload(), "sample": snapshot("unload_after_default")})
    for ctx in CONTEXTS:
        result = embed(options={"num_ctx": ctx})
        rows.append({"kind": f"gpu_num_ctx_{ctx}", "result": result, "sample": snapshot(f"gpu_num_ctx_{ctx}")})
        rows.append({"kind": f"unload_after_{ctx}", "result": unload(), "sample": snapshot(f"unload_after_{ctx}")})
    cpu = embed(options={"num_gpu": 0})
    rows.append({"kind": "cpu_default_ctx", "result": cpu, "sample": snapshot("cpu_default_ctx")})
    cpu_small = embed(options={"num_gpu": 0, "num_ctx": 2048})
    rows.append({"kind": "cpu_num_ctx_2048", "result": cpu_small, "sample": snapshot("cpu_num_ctx_2048")})
    final = unload()
    after = snapshot("final_unload")
    report = {"task_id": "RT-04/P1.2-ctx", "rows": rows, "final_unload": final, "after": after}
    (OUT / "ctx.json").write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n")
    print(json.dumps({"out": str(OUT), "final_models": after["ollama_api_ps"]}, indent=2))
    return 0 if not after["ollama_api_ps"].get("models") else 2


if __name__ == "__main__":
    raise SystemExit(main())
