"""RT-04 P0.3: 27B 8K under verified-clean Ollama residency. Stops on the original E9-02 gate."""

from __future__ import annotations

from datetime import datetime, timezone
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
PROFILE_ID = "qwen3.8-27b-mlx-8k"
MLX_HOST = "127.0.0.1"
MLX_PORT = 11436
API_PORT = 20952
WORKER_ID = "rt04-p03-worker"
PRESSURE_KEY = "kern.memorystatus_vm_pressure_level"
SWAP_DELTA_STOP_MIB = 2048
MAX_OUTPUT = 64
TOOL_MAX_OUTPUT = 128
WARM_REQUESTS = 2
LOAD_TIMEOUT_S = 180
REQUEST_TIMEOUT_S = 180
SETTLE_TIMEOUT_S = 45
SETTLE_POLL_S = 2
JOURNEY_TIMEOUT_S = 420
# -----------------------------------------------------------------------------

RUN_ID = str(int(time.time()))
OUT = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "docs" / "evidence" / "T25" / "production" / f"rt04-p03-clean-27b-{RUN_ID}"
DB_NAME = f"cartremedy_rt04_p03_{RUN_ID}"
DB_URL = f"postgresql+psycopg://cartremedy:cartremedy_dev_password@127.0.0.1:55432/{DB_NAME}"
MLX_URL = f"http://{MLX_HOST}:{MLX_PORT}"
API_URL = f"http://127.0.0.1:{API_PORT}"
TOOL_SCHEMA = [{
    "type": "function",
    "function": {
        "name": "get_stock",
        "description": "Return the current stock for a SKU.",
        "parameters": {
            "type": "object",
            "properties": {"sku": {"type": "string"}},
            "required": ["sku"],
        },
    },
}]


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def record(stage: str, data) -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    path = OUT / "samples.jsonl"
    with path.open("a") as handle:
        handle.write(json.dumps({"ts": time.time(), "sampled_at": now_iso(), "stage": stage, "data": data}, ensure_ascii=False) + "\n")
    print(stage, flush=True)


def sysctl(name: str) -> str:
    return subprocess.check_output(["sysctl", "-n", name], text=True).strip()


def swap_used_mib() -> float:
    raw = subprocess.check_output(["sysctl", "-n", "vm.swapusage"], text=True)
    return float(re.search(r"used = ([\d.]+)M", raw)[1])


def pressure_level() -> int:
    return int(sysctl(PRESSURE_KEY))


def ollama_ps() -> dict:
    response = httpx.get("http://127.0.0.1:11434/api/ps", timeout=5.0, trust_env=False)
    response.raise_for_status()
    return response.json()


def mlx_memory() -> dict:
    try:
        response = httpx.get(f"{MLX_URL}/cartremedy/memory", timeout=3.0, trust_env=False)
        if response.status_code == 200:
            return response.json()
        return {"active_bytes": None, "peak_bytes": None, "cache_bytes": None, "http_status": response.status_code}
    except httpx.HTTPError:
        return {"active_bytes": "N/A", "peak_bytes": "N/A", "cache_bytes": "N/A", "reason": "mlx_not_running"}


def rss_bytes(pid: int | None) -> int | None:
    if not pid:
        return None
    try:
        raw = subprocess.check_output(["ps", "-o", "rss=", "-p", str(pid)], text=True).strip()
        return int(raw) * 1024 if raw else None
    except (subprocess.CalledProcessError, ValueError):
        return None


def sample(label: str, *, mlx_pid: int | None = None, api_pid: int | None = None, worker_pid: int | None = None) -> dict:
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
        "sampled_at": now_iso(),
        "pressure_level": pressure_level(),
        "memory_pressure_q": subprocess.check_output(["memory_pressure", "-Q"], text=True).strip(),
        "swap_used_mib": swap_used_mib(),
        "swapusage": subprocess.check_output(["sysctl", "vm.swapusage"], text=True).strip(),
        "ollama_api_ps": ollama_ps(),
        "mlx_memory": mlx_memory() if mlx_pid else {"active_bytes": "N/A", "peak_bytes": "N/A", "cache_bytes": "N/A"},
        "rss_note": "ps RSS is recorded only as a host-process hint; MLX unified memory uses /cartremedy/memory",
        "rss": {
            "mlx": rss_bytes(mlx_pid),
            "api": rss_bytes(api_pid),
            "worker": rss_bytes(worker_pid),
            "postgres_docker": docker_pg,
        },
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


def stream_complete(model_id: str, messages: list[dict], *, max_tokens: int, tools: list[dict] | None = None) -> dict:
    payload = {
        "model": model_id,
        "cartremedy_context_window": CONTEXT_WINDOW,
        "messages": messages,
        "max_tokens": max_tokens,
        "temperature": 0,
        "stream": True,
    }
    if tools:
        payload["tools"] = tools
    started = time.perf_counter()
    first_token_s = None
    chunks = 0
    text: list[str] = []
    finish = None
    usage = None
    tool_acc: dict[int, dict] = {}
    with httpx.Client(timeout=REQUEST_TIMEOUT_S, trust_env=False) as client:
        with client.stream("POST", f"{MLX_URL}/v1/chat/completions", json=payload) as response:
            if response.status_code != 200:
                body = response.read().decode("utf-8", "replace")
                raise RuntimeError(f"mlx_http_{response.status_code}:{body[:500]}")
            for line in response.iter_lines():
                if not line or not line.startswith("data: "):
                    continue
                data = line[6:]
                if data.strip() == "[DONE]":
                    break
                event = json.loads(data)
                chunks += 1
                choice = (event.get("choices") or [{}])[0]
                delta = choice.get("delta") or choice.get("message") or {}
                piece = delta.get("content") or ""
                if (piece or delta.get("tool_calls")) and first_token_s is None:
                    first_token_s = time.perf_counter() - started
                if piece:
                    text.append(piece)
                for tc in delta.get("tool_calls") or []:
                    idx = int(tc.get("index", 0))
                    slot = tool_acc.setdefault(idx, {"id": None, "name": "", "arguments": ""})
                    if tc.get("id"):
                        slot["id"] = tc.get("id")
                    fn = tc.get("function") or {}
                    if fn.get("name"):
                        slot["name"] = fn["name"]
                    if fn.get("arguments"):
                        slot["arguments"] += fn["arguments"] if isinstance(fn["arguments"], str) else json.dumps(fn["arguments"])
                if choice.get("finish_reason"):
                    finish = choice.get("finish_reason")
                if event.get("usage"):
                    usage = event.get("usage")
    elapsed = time.perf_counter() - started
    calls = [
        {"id": slot["id"], "name": slot["name"], "arguments": slot["arguments"]}
        for _, slot in sorted(tool_acc.items())
    ]
    return {
        "elapsed_s": elapsed,
        "ttft_s": first_token_s if first_token_s is not None else "N/A",
        "chunks": chunks,
        "finish_reason": finish,
        "output_text": "".join(text),
        "tool_calls": calls,
        "usage": usage or "N/A",
    }


def ensure_db() -> None:
    subprocess.check_call(
        ["docker", "exec", "cartremedy-pg17", "psql", "-U", "cartremedy", "-d", "cartremedy",
         "-c", f"CREATE DATABASE {DB_NAME}"],
    )
    migrate_env = os.environ.copy()
    migrate_env["CARTREMEDY_DATABASE_URL"] = DB_URL
    subprocess.check_call(["uv", "run", "--locked", "alembic", "upgrade", "head"], cwd=ROOT, env=migrate_env)


def run_short_business(start_swap: float, mlx_pid: int, api_pid: int, worker_pid: int) -> dict:
    token = "rt04-p03-merchant"
    headers = {"Authorization": f"Bearer {token}"}
    with httpx.Client(base_url=API_URL, headers=headers, timeout=10) as client:
        ready = wait_http(f"{API_URL}/health/ready", 60)
        record("ready", ready)
        if ready.get("checks", {}).get("profile_id") != PROFILE_ID:
            raise RuntimeError(f"unexpected profile {ready}")
        before = client.get("/merchant/listings?sku=AR-1301")
        before.raise_for_status()
        stock_before = before.json()["listing"]["stock"]
        record("stock_before", stock_before)
        resource_gate(start_swap, "before_short_business")
        sample("before_short_business", mlx_pid=mlx_pid, api_pid=api_pid, worker_pid=worker_pid)
        sid = client.post("/sessions", json={"profile": "full"}).json()["id"]
        prompt = "Restock SKU AR-1301 by exactly 1 unit. Show me the change for approval before applying it."
        response = client.post(
            f"/sessions/{sid}/turns",
            headers={"Prefer": "respond-async", "Idempotency-Key": "rt04-p03-restock"},
            json={"text": prompt},
        )
        record("submit", response.json())
        if response.status_code != 202:
            raise RuntimeError(f"submit_status_{response.status_code}")
        location = response.headers["location"]
        deadline = time.time() + JOURNEY_TIMEOUT_S
        task = None
        while time.time() < deadline:
            current = client.get(location)
            current.raise_for_status()
            task = current.json()
            if task["status"] not in {"created", "queued", "running"}:
                break
            if pressure_level() != 1 or (swap_used_mib() - start_swap) > SWAP_DELTA_STOP_MIB:
                record("resource_stop", {"stage": "short_business_wait", "task_status": task["status"]})
                raise RuntimeError("resource gate during short business")
            time.sleep(2)
        else:
            raise TimeoutError(location)
        record("task", task)
        tid = location.rsplit("/", 1)[1]
        trace = client.get(f"/lab/traces/{tid}")
        trace.raise_for_status()
        record("trace_types", [event.get("type") for event in trace.json()])
        if task["status"] != "waiting_approval":
            raise RuntimeError(f"expected waiting_approval, got {task['status']}")
        pending = client.get("/proposals/pending")
        pending.raise_for_status()
        proposal = next(p for p in pending.json()["proposals"] if p["task_id"] == tid)
        record("proposal", proposal)
        items = proposal["proposal"]["arguments"]["items"]
        if items != [{"listing_id": "AR-1301", "action": "restock", "quantity": 1}]:
            raise RuntimeError(f"oracle proposal mismatch: {items}")
        stock_mid = client.get("/merchant/listings?sku=AR-1301").json()["listing"]["stock"]
        if stock_mid != stock_before:
            raise RuntimeError("stock changed before approval")
        approve = client.post(
            f"/proposals/{proposal['proposal_id']}/approve",
            headers={"Prefer": "respond-async"},
            json={"digest": proposal["digest"]},
        )
        record("approval", approve.json())
        approve.raise_for_status()
        if approve.status_code == 202:
            apply_deadline = time.time() + 120
            result = None
            while time.time() < apply_deadline:
                polled = client.get(approve.headers["location"])
                polled.raise_for_status()
                result = polled.json()
                if result["status"] not in {"queued", "applying"}:
                    break
                time.sleep(1)
            else:
                raise TimeoutError("approval apply")
        else:
            result = approve.json()
        record("receipt", result)
        stock_after = client.get("/merchant/listings?sku=AR-1301").json()["listing"]["stock"]
        record("stock_after", stock_after)
        after = sample("after_short_business", mlx_pid=mlx_pid, api_pid=api_pid, worker_pid=worker_pid)
        resource_gate(start_swap, "after_short_business")
        if not result.get("receipt_id") or stock_after != stock_before + 1:
            raise RuntimeError(f"oracle stock mismatch before={stock_before} after={stock_after} receipt={result}")
        return {
            "stock_before": stock_before,
            "stock_after": stock_after,
            "task_status": task["status"],
            "proposal_items": items,
            "receipt_id": result.get("receipt_id"),
            "sample": after,
        }


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=False)
    start_swap = swap_used_mib()
    resident = ollama_ps().get("models") or []
    record("config", {
        "hypothesis": "verified-clean Ollama residency; MLX loaded before API/Worker; free memory higher than RT-01",
        "snapshot": str(SNAPSHOT),
        "context_window": CONTEXT_WINDOW,
        "profile_id": PROFILE_ID,
        "mlx_python": str(MLX_PYTHON),
        "db": DB_NAME,
        "api": API_URL,
        "out": str(OUT),
        "start_swap_mib": start_swap,
        "pressure_level": pressure_level(),
        "ollama_resident": resident,
        "rt01_difference": {
            "rt01_started_api_worker_before_mlx": True,
            "this_run_loads_mlx_first": True,
            "rt01_free_pct": 56,
            "rt01_did_not_record_ollama_api_ps": True,
        },
    })
    if resident:
        record("blocked", {"reason": "ollama_models_still_resident", "models": resident})
        raise RuntimeError("P0.3 requires empty Ollama residency")
    if pressure_level() != 1:
        record("blocked", {"reason": "pressure_not_1", "pressure_level": pressure_level()})
        raise RuntimeError("E9-02 baseline pressure is not 1")
    versions = subprocess.check_output(
        [str(MLX_PYTHON), "-c", "from importlib.metadata import version; print(version('mlx-lm')); print(version('mlx'))"],
        text=True,
    ).strip().splitlines()
    record("runtime_versions", {"mlx_lm": versions[0], "mlx": versions[1]})
    sample("baseline_system")
    resource_gate(start_swap, "baseline")

    mlx_proc = api_proc = worker_proc = None
    try:
        mlx_proc = start_logged(
            [str(MLX_PYTHON), str(LAUNCHER), str(SNAPSHOT), "--context-window", str(CONTEXT_WINDOW)],
            OUT / "mlx.log", os.environ.copy(),
        )
        identity = wait_http(f"{MLX_URL}/cartremedy/model", LOAD_TIMEOUT_S)
        record("mlx_identity", identity | {"pid": mlx_proc.pid})
        idle_spike = sample("mlx_loaded_idle_immediate", mlx_pid=mlx_proc.pid)
        settle_deadline = time.time() + SETTLE_TIMEOUT_S
        while time.time() < settle_deadline:
            if pressure_level() == 1:
                break
            time.sleep(SETTLE_POLL_S)
        idle = sample("mlx_loaded_idle_settled", mlx_pid=mlx_proc.pid)
        record("mlx_load_settle", {
            "immediate_pressure": idle_spike["pressure_level"],
            "settled_pressure": idle["pressure_level"],
            "immediate_mlx_memory": idle_spike["mlx_memory"],
            "settled_mlx_memory": idle["mlx_memory"],
        })
        resource_gate(start_swap, "mlx_loaded_idle_settled")

        messages = [{"role": "user", "content": "Reply with the single word pong."}]
        requests = []
        for index, kind in enumerate(["cold", "warm1", "warm2"][: 1 + WARM_REQUESTS]):
            resource_gate(start_swap, f"before_{kind}")
            before = sample(f"before_{kind}", mlx_pid=mlx_proc.pid)
            result = stream_complete(identity["model_id"], messages, max_tokens=MAX_OUTPUT)
            after = sample(f"after_{kind}", mlx_pid=mlx_proc.pid)
            row = {"kind": kind, "index": index, "result": result, "before": before, "after": after}
            requests.append(row)
            record("request", row)
            resource_gate(start_swap, f"after_{kind}")
            if "pong" not in (result["output_text"] or "").lower():
                raise RuntimeError(f"short generation did not contain pong: {result['output_text']!r}")

        resource_gate(start_swap, "before_tool_call")
        tool_before = sample("before_tool_call", mlx_pid=mlx_proc.pid)
        tool_messages = [{
            "role": "user",
            "content": "Call get_stock for SKU AR-1301. Do not invent the stock. Use the tool.",
        }]
        tool_result = stream_complete(identity["model_id"], tool_messages, max_tokens=TOOL_MAX_OUTPUT, tools=TOOL_SCHEMA)
        tool_after = sample("after_tool_call", mlx_pid=mlx_proc.pid)
        record("tool_call", {"result": tool_result, "before": tool_before, "after": tool_after})
        resource_gate(start_swap, "after_tool_call")
        if not tool_result["tool_calls"] or tool_result["tool_calls"][0]["name"] != "get_stock":
            raise RuntimeError(f"native tool call missing: {tool_result}")

        call = tool_result["tool_calls"][0]
        follow_messages = tool_messages + [
            {
                "role": "assistant",
                "content": tool_result["output_text"] or "",
                "tool_calls": [{
                    "id": call["id"] or "call_rt04_p03",
                    "type": "function",
                    "function": {"name": call["name"], "arguments": call["arguments"] or '{"sku":"AR-1301"}'},
                }],
            },
            {
                "role": "tool",
                "tool_call_id": call["id"] or "call_rt04_p03",
                "content": json.dumps({"sku": "AR-1301", "stock": 40}),
            },
        ]
        resource_gate(start_swap, "before_tool_result")
        follow_before = sample("before_tool_result", mlx_pid=mlx_proc.pid)
        follow = stream_complete(identity["model_id"], follow_messages, max_tokens=TOOL_MAX_OUTPUT, tools=TOOL_SCHEMA)
        follow_after = sample("after_tool_result", mlx_pid=mlx_proc.pid)
        record("tool_result_return", {"result": follow, "before": follow_before, "after": follow_after})
        resource_gate(start_swap, "after_tool_result")
        if "40" not in (follow["output_text"] or ""):
            raise RuntimeError(f"tool result was not reflected in model output: {follow['output_text']!r}")

        ensure_db()
        env = os.environ.copy()
        env.update({
            "CARTREMEDY_DATABASE_URL": DB_URL,
            "CARTREMEDY_MODEL_PROFILE": PROFILE_ID,
            "CARTREMEDY_SHOPPER_TOKEN": "rt04-p03-shopper",
            "CARTREMEDY_MERCHANT_TOKEN": "rt04-p03-merchant",
            "CARTREMEDY_OPERATOR_TOKEN": "rt04-p03-operator",
            "CARTREMEDY_DEMO_MODE": "1",
        })
        api_proc = start_logged(
            ["uv", "run", "--locked", "cartremedy", "serve", "--storage", "postgres",
             "--external-worker", "--port", str(API_PORT), "--model-profile", PROFILE_ID],
            OUT / "api.log", env,
        )
        worker_proc = start_logged(
            ["uv", "run", "--locked", "cartremedy", "worker", "--worker-id", WORKER_ID,
             "--model-profile", PROFILE_ID],
            OUT / "worker.log", env,
        )
        wait_http(f"{API_URL}/health/ready", 60)
        sample("pg_api_worker_with_27b", mlx_pid=mlx_proc.pid, api_pid=api_proc.pid, worker_pid=worker_proc.pid)
        resource_gate(start_swap, "pg_api_worker_with_27b")
        business = run_short_business(start_swap, mlx_proc.pid, api_proc.pid, worker_proc.pid)
        summary = {
            "identity": identity,
            "idle": idle,
            "requests": [
                {"kind": row["kind"], "ttft_s": row["result"]["ttft_s"], "elapsed_s": row["result"]["elapsed_s"],
                 "output_text": row["result"]["output_text"], "usage": row["result"]["usage"]}
                for row in requests
            ],
            "tool_call": tool_result,
            "tool_result_return": follow,
            "business": {k: business[k] for k in business if k != "sample"},
            "end_pressure_level": pressure_level(),
            "end_swap_mib": swap_used_mib(),
            "swap_delta_mib": swap_used_mib() - start_swap,
        }
        (OUT / "summary.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False) + "\n")
        record("summary", summary)
        return 0
    finally:
        stop_owned(worker_proc, "worker")
        stop_owned(api_proc, "api")
        stop_owned(mlx_proc, "mlx")


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        record("failed", {"error": type(exc).__name__, "detail": str(exc)})
        raise
