"""RT-01: repeatable 27B resource attribution baseline on this MacBook."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import time
import httpx

# --- user-editable config (CLI argv[1] may override the evidence directory) ---
ROOT = Path(__file__).resolve().parents[1]
SNAPSHOT = Path(
    "/Users/cuijinglei/.cache/huggingface/hub/models--mlx-community--Qwen3.8-27B-4bit/"
    "snapshots/b935172e4bb5dcd0543774a34748fb92422e3027"
)
MLX_PYTHON = Path("/Users/cuijinglei/.local/share/uv/tools/mlx-lm/bin/python")
LAUNCHER = ROOT / "scripts" / "serve-mlx-local.py"
CONTEXT_WINDOW = 8192
MLX_HOST = "127.0.0.1"
MLX_PORT = 11436
API_PORT = 20951
WORKER_ID = "rt01-worker"
PG_ADMIN_URL = "postgresql://cartremedy:cartremedy_dev_password@127.0.0.1:55432/cartremedy"
PRESSURE_KEY = "kern.memorystatus_vm_pressure_level"
SWAP_DELTA_STOP_MIB = 2048
MAX_OUTPUT = 64
WARM_REQUESTS = 2
LOAD_TIMEOUT_S = 180
REQUEST_TIMEOUT_S = 180
SETTLE_TIMEOUT_S = 45
SETTLE_POLL_S = 2
# -----------------------------------------------------------------------------

RUN_ID = str(int(time.time()))
OUT = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "docs" / "evidence" / "T29" / "production" / f"rt01-resource-{RUN_ID}"
DB_NAME = f"cartremedy_rt01_{RUN_ID}"
DB_URL = f"postgresql+psycopg://cartremedy:cartremedy_dev_password@127.0.0.1:55432/{DB_NAME}"
MLX_URL = f"http://{MLX_HOST}:{MLX_PORT}"
API_URL = f"http://127.0.0.1:{API_PORT}"


def record(stage: str, data) -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    path = OUT / "samples.jsonl"
    with path.open("a") as handle:
        handle.write(json.dumps({"ts": time.time(), "stage": stage, "data": data}, ensure_ascii=False) + "\n")
    print(stage, flush=True)


def sysctl(name: str) -> str:
    return subprocess.check_output(["sysctl", "-n", name], text=True).strip()


def swap_used_mib() -> float:
    raw = subprocess.check_output(["sysctl", "-n", "vm.swapusage"], text=True)
    return float(re.search(r"used = ([\d.]+)M", raw)[1])


def pressure_level() -> int:
    return int(sysctl(PRESSURE_KEY))


def rss_bytes(pid: int | None) -> int | None:
    if not pid:
        return None
    try:
        raw = subprocess.check_output(["ps", "-o", "rss=", "-p", str(pid)], text=True).strip()
        return int(raw) * 1024 if raw else None
    except (subprocess.CalledProcessError, ValueError):
        return None


def find_pids(pattern: str) -> list[int]:
    try:
        raw = subprocess.check_output(["pgrep", "-f", pattern], text=True)
    except subprocess.CalledProcessError:
        return []
    return [int(line) for line in raw.splitlines() if line.strip()]


def mlx_memory() -> dict:
    try:
        response = httpx.get(f"{MLX_URL}/cartremedy/memory", timeout=3.0, trust_env=False)
        if response.status_code == 200:
            return response.json()
        return {"active_bytes": None, "peak_bytes": None, "cache_bytes": None, "http_status": response.status_code}
    except httpx.HTTPError:
        return {"active_bytes": "N/A", "peak_bytes": "N/A", "cache_bytes": "N/A", "reason": "mlx_not_running"}


def sample(label: str, *, mlx_pid: int | None = None, api_pid: int | None = None, worker_pid: int | None = None) -> dict:
    swap = swap_used_mib()
    browsers = []
    for name in ("Google Chrome", "Chromium", "Safari", "firefox"):
        for pid in find_pids(name):
            browsers.append({"name": name, "pid": pid, "rss_bytes": rss_bytes(pid)})
    postgres_pids = find_pids("postgres")
    ollama_pids = find_pids("ollama serve")
    docker_pg = "N/A"
    try:
        docker_pg = subprocess.check_output(
            ["docker", "stats", "--no-stream", "--format", "{{.MemUsage}}", "cartremedy-pg17"],
            text=True,
        ).strip()
    except (subprocess.CalledProcessError, FileNotFoundError):
        docker_pg = "N/A"
    payload = {
        "label": label,
        "pressure_level": pressure_level(),
        "memory_pressure_q": subprocess.check_output(["memory_pressure", "-Q"], text=True).strip(),
        "swap_used_mib": swap,
        "vm_stat_free_pages": None,
        "rss": {
            "mlx": rss_bytes(mlx_pid),
            "api": rss_bytes(api_pid),
            "worker": rss_bytes(worker_pid),
            "postgres_sum": sum(filter(None, (rss_bytes(pid) for pid in postgres_pids))) or None,
            "postgres_docker": docker_pg,
            "ollama_sum": sum(filter(None, (rss_bytes(pid) for pid in ollama_pids))) or None,
            "browser": browsers or "N/A",
        },
        "mlx_memory": mlx_memory() if mlx_pid else {"active_bytes": "N/A", "peak_bytes": "N/A", "cache_bytes": "N/A"},
        "mlx_pid": mlx_pid,
        "api_pid": api_pid,
        "worker_pid": worker_pid,
    }
    try:
        vm = subprocess.check_output(["vm_stat"], text=True)
        match = re.search(r"Pages free:\s+(\d+)", vm)
        payload["vm_stat_free_pages"] = int(match[1]) if match else "N/A"
    except subprocess.CalledProcessError:
        payload["vm_stat_free_pages"] = "N/A"
    record("sample", payload)
    return payload


def resource_gate(start_swap: float, stage: str) -> None:
    current = swap_used_mib()
    level = pressure_level()
    if level != 1 or (current - start_swap) > SWAP_DELTA_STOP_MIB:
        record("resource_stop", {
            "stage": stage, "pressure_level": level, "swap_used_mib": current,
            "swap_delta_mib": current - start_swap,
        })
        raise RuntimeError(f"resource gate at {stage}")


def tokenizer_len(messages: list[dict], tools: list[dict] | None = None) -> int | str:
    script = (
        "from pathlib import Path\n"
        "from mlx_lm.utils import load_tokenizer\n"
        f"tok = load_tokenizer(Path({str(SNAPSHOT)!r}), tokenizer_config_extra={{'trust_remote_code': False}})\n"
        f"prompt = tok.apply_chat_template({messages!r}, tools={tools!r}, tokenize=True, add_generation_prompt=True)\n"
        "print(len(prompt))\n"
    )
    try:
        raw = subprocess.check_output([str(MLX_PYTHON), "-c", script], text=True, timeout=60)
        return int(raw.strip().splitlines()[-1])
    except (subprocess.CalledProcessError, ValueError, subprocess.TimeoutExpired):
        return "N/A"


def stream_complete(model_id: str, messages: list[dict], *, max_tokens: int) -> dict:
    payload = {
        "model": model_id,
        "cartremedy_context_window": CONTEXT_WINDOW,
        "messages": messages,
        "max_tokens": max_tokens,
        "temperature": 0,
        "stream": True,
    }
    started = time.perf_counter()
    first_token_s = None
    chunks = 0
    text = []
    finish = None
    usage = None
    with httpx.Client(timeout=REQUEST_TIMEOUT_S, trust_env=False) as client:
        with client.stream("POST", f"{MLX_URL}/v1/chat/completions", json=payload) as response:
            if response.status_code != 200:
                body = response.read().decode("utf-8", "replace")
                raise RuntimeError(f"mlx_http_{response.status_code}:{body[:500]}")
            for line in response.iter_lines():
                if not line:
                    continue
                if line.startswith("data: "):
                    data = line[6:]
                else:
                    continue
                if data.strip() == "[DONE]":
                    break
                event = json.loads(data)
                chunks += 1
                choice = (event.get("choices") or [{}])[0]
                delta = choice.get("delta") or {}
                piece = delta.get("content") or ""
                if piece and first_token_s is None:
                    first_token_s = time.perf_counter() - started
                if piece:
                    text.append(piece)
                if choice.get("finish_reason"):
                    finish = choice.get("finish_reason")
                if event.get("usage"):
                    usage = event.get("usage")
    elapsed = time.perf_counter() - started
    output = "".join(text)
    return {
        "elapsed_s": elapsed,
        "ttft_s": first_token_s if first_token_s is not None else "N/A",
        "generate_s": (elapsed - first_token_s) if first_token_s is not None else "N/A",
        "chunks": chunks,
        "finish_reason": finish,
        "output_text": output,
        "output_chars": len(output),
        "usage": usage or "N/A",
        "prompt_tokens_actual": tokenizer_len(messages),
    }


def embed_once() -> dict:
    started = time.perf_counter()
    try:
        response = httpx.post(
            "http://127.0.0.1:11434/api/embed",
            json={"model": "qwen3-embedding:0.6b", "input": ["CartRemedy RT-01 embedding probe"], "truncate": False},
            timeout=120,
            trust_env=False,
        )
        elapsed = time.perf_counter() - started
        if response.status_code != 200:
            return {"ok": False, "status": response.status_code, "elapsed_s": elapsed}
        vectors = response.json().get("embeddings") or []
        dim = len(vectors[0]) if vectors else None
        return {"ok": True, "elapsed_s": elapsed, "dim": dim, "count": len(vectors)}
    except httpx.HTTPError as exc:
        return {"ok": False, "error": type(exc).__name__, "elapsed_s": time.perf_counter() - started}


def wait_http(url: str, timeout_s: float) -> dict:
    deadline = time.time() + timeout_s
    last = None
    while time.time() < deadline:
        try:
            response = httpx.get(url, timeout=2.0, trust_env=False)
            if response.status_code == 200:
                return response.json()
            last = f"http_{response.status_code}"
        except httpx.HTTPError as exc:
            last = type(exc).__name__
        time.sleep(1)
    raise RuntimeError(f"timeout waiting for {url}: {last}")


def start_logged(args: list[str], log_path: Path, env: dict) -> subprocess.Popen:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    handle = log_path.open("w")
    return subprocess.Popen(args, cwd=ROOT, env=env, stdout=handle, stderr=subprocess.STDOUT, start_new_session=True)


def stop_owned(proc: subprocess.Popen | None, name: str) -> None:
    if proc is None or proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    try:
        proc.wait(timeout=20)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.wait(timeout=10)
    record("stopped", {"name": name, "pid": proc.pid, "returncode": proc.returncode})


def ensure_db() -> None:
    subprocess.check_call(
        ["docker", "exec", "cartremedy-pg17", "psql", "-U", "cartremedy", "-d", "cartremedy",
         "-c", f"CREATE DATABASE {DB_NAME}"],
    )
    migrate_env = os.environ.copy()
    migrate_env["CARTREMEDY_DATABASE_URL"] = DB_URL
    subprocess.check_call(["uv", "run", "--locked", "alembic", "upgrade", "head"], cwd=ROOT, env=migrate_env)


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=False)
    start_swap = swap_used_mib()
    record("config", {
        "snapshot": str(SNAPSHOT), "context_window": CONTEXT_WINDOW, "mlx_python": str(MLX_PYTHON),
        "db": DB_NAME, "api": API_URL, "out": str(OUT), "start_swap_mib": start_swap,
        "pressure_level": pressure_level(),
    })
    versions = subprocess.check_output(
        [str(MLX_PYTHON), "-c", "from importlib.metadata import version; print(version('mlx-lm')); print(version('mlx'))"],
        text=True,
    ).strip().splitlines()
    record("runtime_versions", {"mlx_lm": versions[0], "mlx": versions[1]})
    sample("baseline_system")
    resource_gate(start_swap, "baseline")

    mlx_proc = api_proc = worker_proc = None
    try:
        ensure_db()
        env = os.environ.copy()
        env.update({
            "CARTREMEDY_DATABASE_URL": DB_URL,
            "CARTREMEDY_MODEL_PROFILE": "qwen3.5-9b-16k",
            "CARTREMEDY_SHOPPER_TOKEN": "rt01-shopper",
            "CARTREMEDY_MERCHANT_TOKEN": "rt01-merchant",
            "CARTREMEDY_OPERATOR_TOKEN": "rt01-operator",
            "CARTREMEDY_DEMO_MODE": "1",
        })
        api_proc = start_logged(
            ["uv", "run", "--locked", "cartremedy", "serve", "--storage", "postgres",
             "--external-worker", "--port", str(API_PORT), "--model-profile", "qwen3.5-9b-16k"],
            OUT / "api.log", env,
        )
        worker_proc = start_logged(
            ["uv", "run", "--locked", "cartremedy", "worker", "--worker-id", WORKER_ID,
             "--model-profile", "qwen3.5-9b-16k"],
            OUT / "worker.log", env,
        )
        wait_http(f"{API_URL}/health/ready", 60)
        sample("pg_api_worker", api_pid=api_proc.pid, worker_pid=worker_proc.pid)
        resource_gate(start_swap, "pg_api_worker")

        mlx_proc = start_logged(
            [str(MLX_PYTHON), str(LAUNCHER), str(SNAPSHOT), "--context-window", str(CONTEXT_WINDOW)],
            OUT / "mlx.log", os.environ.copy(),
        )
        identity = wait_http(f"{MLX_URL}/cartremedy/model", LOAD_TIMEOUT_S)
        record("mlx_identity", identity | {"pid": mlx_proc.pid})
        idle_spike = sample("mlx_loaded_idle_immediate", mlx_pid=mlx_proc.pid, api_pid=api_proc.pid, worker_pid=worker_proc.pid)
        settle_deadline = time.time() + SETTLE_TIMEOUT_S
        settled = idle_spike
        while time.time() < settle_deadline:
            if pressure_level() == 1:
                break
            time.sleep(SETTLE_POLL_S)
        idle = sample("mlx_loaded_idle_settled", mlx_pid=mlx_proc.pid, api_pid=api_proc.pid, worker_pid=worker_proc.pid)
        record("mlx_load_settle", {
            "immediate_pressure": idle_spike["pressure_level"],
            "settled_pressure": idle["pressure_level"],
            "immediate_mlx_memory": idle_spike["mlx_memory"],
            "settled_mlx_memory": idle["mlx_memory"],
            "ps_rss_note": "macOS ps RSS under-counts unified/Metal allocations; use mlx_memory active/peak/cache",
        })
        resource_gate(start_swap, "mlx_loaded_idle_settled")

        messages = [{"role": "user", "content": "Reply with the single word pong."}]
        requests = []
        for index, kind in enumerate(["cold", "warm1", "warm2"][: 1 + WARM_REQUESTS]):
            resource_gate(start_swap, f"before_{kind}")
            before = sample(f"before_{kind}", mlx_pid=mlx_proc.pid, api_pid=api_proc.pid, worker_pid=worker_proc.pid)
            result = stream_complete(identity["model_id"], messages, max_tokens=MAX_OUTPUT)
            after = sample(f"after_{kind}", mlx_pid=mlx_proc.pid, api_pid=api_proc.pid, worker_pid=worker_proc.pid)
            row = {
                "kind": kind, "index": index, "result": result,
                "before": before, "after": after,
                "peak_rss_mlx": max(filter(None, [before["rss"]["mlx"], after["rss"]["mlx"]]), default=None),
            }
            requests.append(row)
            record("request", row)
            resource_gate(start_swap, f"after_{kind}")

        consecutive = sample("after_consecutive", mlx_pid=mlx_proc.pid, api_pid=api_proc.pid, worker_pid=worker_proc.pid)
        embed_before = sample("before_embedding", mlx_pid=mlx_proc.pid, api_pid=api_proc.pid, worker_pid=worker_proc.pid)
        embed = embed_once()
        embed_after = sample("after_embedding", mlx_pid=mlx_proc.pid, api_pid=api_proc.pid, worker_pid=worker_proc.pid)
        record("embedding", {"result": embed, "before": embed_before, "after": embed_after})
        gen_after_embed = stream_complete(identity["model_id"], messages, max_tokens=MAX_OUTPUT)
        after_alt = sample("after_generation_following_embedding", mlx_pid=mlx_proc.pid,
                           api_pid=api_proc.pid, worker_pid=worker_proc.pid)
        record("alternation", {"generation": gen_after_embed, "sample": after_alt})

        summary = {
            "identity": identity,
            "idle_immediate": idle_spike,
            "idle": idle,
            "requests": [
                {"kind": row["kind"], "ttft_s": row["result"]["ttft_s"], "elapsed_s": row["result"]["elapsed_s"],
                 "prompt_tokens_actual": row["result"]["prompt_tokens_actual"], "usage": row["result"]["usage"]}
                for row in requests
            ],
            "consecutive": consecutive,
            "embedding": embed,
            "alternation": after_alt,
            "lease_epoch": "N/A",
            "lease_reason": "RT-01 probe calls MLX directly; PG device lease is measured in later API/Worker runs",
            "end_pressure_level": pressure_level(),
            "end_swap_mib": swap_used_mib(),
            "swap_delta_mib": swap_used_mib() - start_swap,
        }
        (OUT / "summary.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False) + "\n")
        record("summary", summary)
        return 0
    finally:
        stop_owned(mlx_proc, "mlx")
        stop_owned(worker_proc, "worker")
        stop_owned(api_proc, "api")


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        record("failed", {"error": type(exc).__name__, "detail": str(exc)})
        raise
