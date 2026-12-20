"""RT-04 P1.2: attribute qwen3-embedding residency and test CPU / unload / vector compatibility."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import math
from pathlib import Path
import subprocess
import sys
import time

import httpx

# --- user-editable config ---
ROOT = Path(__file__).resolve().parents[1]
OLLAMA_URL = "http://127.0.0.1:11434"
EMBED_MODEL = "qwen3-embedding:0.6b"
EMBED_DIGEST = "ac6da0dfba84a81fdbfbaf330198c33cd77c4cdfc53e8bc50eb581914a15621d"
QUERY = "CartRemedy return policy unused item"
DOC = "Unused items may be returned within 30 days with original packaging."
UNLOAD_WAIT_S = 8
# ----------------------------

RUN_ID = str(int(time.time()))
OUT = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / ".cache/cartremedy/evidence/T25" / f"rt04-p12-embedding-{RUN_ID}"


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def pressure() -> str:
    return subprocess.check_output(["sysctl", "-n", "kern.memorystatus_vm_pressure_level"], text=True).strip()


def swap() -> str:
    return subprocess.check_output(["sysctl", "vm.swapusage"], text=True).strip()


def ps() -> dict:
    response = httpx.get(f"{OLLAMA_URL}/api/ps", timeout=5.0, trust_env=False)
    response.raise_for_status()
    return response.json()


def snapshot(label: str) -> dict:
    payload = {
        "label": label,
        "sampled_at": now_iso(),
        "pressure_level": pressure(),
        "swapusage": swap(),
        "memory_pressure_q": subprocess.check_output(["memory_pressure", "-Q"], text=True).strip(),
        "ollama_api_ps": ps(),
        "ollama_ps_cli": subprocess.check_output(["ollama", "ps"], text=True),
    }
    (OUT / "samples.jsonl").open("a").write(json.dumps(payload, ensure_ascii=False) + "\n")
    print(label, payload["pressure_level"], payload["ollama_api_ps"], flush=True)
    return payload


def cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


def max_abs(a: list[float], b: list[float]) -> float:
    return max(abs(x - y) for x, y in zip(a, b))


def embed(text: str, *, options: dict | None = None, keep_alive: str | int | None = None) -> dict:
    payload: dict = {"model": EMBED_MODEL, "input": [text], "truncate": False}
    if options:
        payload["options"] = options
    if keep_alive is not None:
        payload["keep_alive"] = keep_alive
    started = time.perf_counter()
    response = httpx.post(f"{OLLAMA_URL}/api/embed", json=payload, timeout=120.0, trust_env=False)
    elapsed = time.perf_counter() - started
    body = response.json() if response.headers.get("content-type", "").startswith("application/json") else {"raw": response.text}
    vector = (body.get("embeddings") or [[]])[0]
    return {
        "status": response.status_code,
        "elapsed_s": elapsed,
        "dim": len(vector),
        "vector": vector,
        "error": body.get("error"),
        "keys": sorted(body.keys()) if isinstance(body, dict) else [],
    }


def stop_embed() -> dict:
    result = subprocess.run(["ollama", "stop", EMBED_MODEL], text=True, capture_output=True)
    time.sleep(1)
    return {"returncode": result.returncode, "stdout": result.stdout, "stderr": result.stderr, "ps": ps()}


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=False)
    tags = httpx.get(f"{OLLAMA_URL}/api/tags", timeout=5.0, trust_env=False).json()
    installed = next((m for m in tags.get("models", []) if m.get("name") == EMBED_MODEL), None)
    show = httpx.post(f"{OLLAMA_URL}/api/show", json={"name": EMBED_MODEL}, timeout=10.0, trust_env=False)
    show_body = show.json() if show.status_code == 200 else {"status": show.status_code, "text": show.text}
    before = snapshot("before")
    if before["ollama_api_ps"].get("models"):
        raise RuntimeError("embedding probe requires empty Ollama residency at start")

    gpu = embed(QUERY)
    after_gpu = snapshot("after_gpu_embed")
    gpu_doc = embed(DOC)
    after_gpu_doc = snapshot("after_gpu_doc")

    unload_keep = embed(QUERY, keep_alive=0)
    time.sleep(UNLOAD_WAIT_S)
    after_keep = snapshot("after_keep_alive_0")

    cpu = embed(QUERY, options={"num_gpu": 0})
    after_cpu = snapshot("after_cpu_embed")
    cpu_doc = embed(DOC, options={"num_gpu": 0})
    after_cpu_doc = snapshot("after_cpu_doc")

    stop = stop_embed()
    after_stop = snapshot("after_ollama_stop")

    gpu_q, cpu_q = gpu["vector"], cpu["vector"]
    gpu_d, cpu_d = gpu_doc["vector"], cpu_doc["vector"]
    comparison = {
        "gpu_query_dim": gpu["dim"],
        "cpu_query_dim": cpu["dim"],
        "gpu_cpu_query_cosine": cosine(gpu_q, cpu_q) if gpu_q and cpu_q else None,
        "gpu_cpu_query_max_abs": max_abs(gpu_q, cpu_q) if gpu_q and cpu_q and len(gpu_q) == len(cpu_q) else None,
        "gpu_query_doc_cosine": cosine(gpu_q, gpu_d) if gpu_q and gpu_d else None,
        "cpu_query_doc_cosine": cosine(cpu_q, cpu_d) if cpu_q and cpu_d else None,
        "gpu_elapsed_s": gpu["elapsed_s"],
        "cpu_elapsed_s": cpu["elapsed_s"],
        "keep_alive_0_status": unload_keep["status"],
        "keep_alive_0_error": unload_keep["error"],
        "cpu_status": cpu["status"],
        "cpu_error": cpu["error"],
    }
    report = {
        "task_id": "RT-04/P1.2",
        "installed": installed,
        "expected_digest": EMBED_DIGEST,
        "show_model_info_keys": sorted((show_body.get("model_info") or {}).keys())[:40] if isinstance(show_body, dict) else [],
        "show_details": show_body.get("details") if isinstance(show_body, dict) else show_body,
        "show_parameters": show_body.get("parameters") if isinstance(show_body, dict) else None,
        "before": before,
        "after_gpu_embed": after_gpu,
        "after_gpu_doc": after_gpu_doc,
        "after_keep_alive_0": after_keep,
        "after_cpu_embed": after_cpu,
        "after_cpu_doc": after_cpu_doc,
        "stop": stop,
        "after_stop": after_stop,
        "comparison": comparison,
        "gpu_query": {k: gpu[k] for k in gpu if k != "vector"},
        "cpu_query": {k: cpu[k] for k in cpu if k != "vector"},
    }
    (OUT / "attrib.json").write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n")
    print(json.dumps({"out": str(OUT), "comparison": comparison, "after_stop_models": after_stop["ollama_api_ps"]}, indent=2))
    return 0 if after_stop["ollama_api_ps"].get("models") == [] else 2


if __name__ == "__main__":
    raise SystemExit(main())
