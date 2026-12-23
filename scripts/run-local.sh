#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
exec .venv/bin/python - "$@" <<'PY'
"""Mac local process lifecycle. No signals based on a PID file alone."""
import fcntl
import json
import os
from pathlib import Path
import secrets
import signal
import socket
import subprocess
import sys
import time
import urllib.request

os.umask(0o077)
root = Path.cwd()
state = Path(os.getenv("CARTREMEDY_RUN_STATE_DIR", ".cache/run-local")).resolve()
state.mkdir(mode=0o700, parents=True, exist_ok=True)
lock = (state / "lock").open("a")
fcntl.flock(lock, fcntl.LOCK_EX)
action = sys.argv[1] if len(sys.argv) == 2 else ""
run_id = secrets.token_hex(16)
api_port = int(os.getenv("CARTREMEDY_API_PORT", "20830"))
profile = os.environ.setdefault("CARTREMEDY_MODEL_PROFILE", "qwen3.5-9b-8k-5852-kvq8")
os.environ.setdefault("CARTREMEDY_MANAGE_RESIDENCY", "1")
worker_id = "local-" + run_id
created = {}
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def output(*argv):
    try:
        return subprocess.run(argv, text=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              timeout=4).stdout.strip()
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return ""


def linux_proc():
    return Path("/proc/self").exists()


def fd_target(pid, fd):
    if linux_proc():
        try:
            return os.readlink(f"/proc/{pid}/fd/{fd}")
        except OSError:
            return None
    prefix = "n"
    for line in output("lsof", "-a", "-p", str(pid), "-d", str(fd), "-Fn").splitlines():
        if line.startswith(prefix):
            return line[1:]
    return None


def process_cwd(pid):
    if linux_proc():
        try:
            return os.readlink(f"/proc/{pid}/cwd")
        except OSError:
            return None
    return fd_target(pid, "cwd")


def identity(name, pid, marker):
    if type(pid) is not int or pid <= 1 or not marker:
        return None
    process = str(pid)
    # Next rewrites argv and hides its environment. Verify the run-specific open log instead.
    log = state / f"{name}-{marker}.log"
    stdout = fd_target(pid, 1)
    if not stdout or Path(stdout).resolve() != log.resolve():
        return None
    cmd = output("ps", "-ww", "-p", process, "-o", "command=")
    start = output("ps", "-p", process, "-o", "lstart=")
    cwd = process_cwd(pid)
    if cmd and start and cwd and Path(cwd).is_relative_to(root):
        return dict(pid=pid, run_id=marker, start=start, command=cmd, cwd=cwd)
    return None


def linux_owns_port(pid, port):
    needle = f"0100007F:{port:04X}"
    inodes = set()
    for table in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            lines = Path(table).read_text().splitlines()[1:]
        except OSError:
            continue
        for line in lines:
            fields = line.split()
            if len(fields) < 10 or fields[3] != "0A":
                continue
            local = fields[1].upper()
            if local in {needle, f"00000000000000000000000001000000:{port:04X}"}:
                inodes.add(fields[9])
    if not inodes:
        return False
    fd_dir = Path(f"/proc/{pid}/fd")
    try:
        targets = [os.readlink(entry) for entry in fd_dir.iterdir()]
    except OSError:
        return False
    return any(target == f"socket:[{inode}]" for inode in inodes for target in targets)


def owns_port(pid, port):
    if linux_proc():
        return linux_owns_port(pid, port)
    return str(pid) in output("lsof", "-nP", "-a", "-p", str(pid), "-iTCP@127.0.0.1:" + str(port),
                              "-sTCP:LISTEN", "-t").splitlines()


def saved(name):
    path = state / (name + ".json")
    if not path.is_file():
        return None
    try:
        record = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(record, dict):
        return None
    marker = record.get("run_id")
    if not isinstance(marker, str) or not marker:
        return None
    if identity(name, record.get("pid"), marker) == record:
        return record
    return None


def stop(name):
    path = state / (name + ".json")
    record = saved(name)
    if not record:
        if path.exists():
            print(name, "identity mismatch or already stopped; no signal sent")
        return True
    pid = record["pid"]
    os.kill(pid, signal.SIGTERM)
    deadline = time.monotonic() + (30 if name == "worker" else 10)
    while time.monotonic() < deadline:
        if not output("ps", "-p", str(pid), "-o", "stat=").strip("Z+ "):
            path.unlink()
            print("stopped", name)
            return True
        time.sleep(.2)
    print(name, "still draining; retained identity for follow-up")
    return False


def ready(port):
    with opener.open(f"http://127.0.0.1:{port}/health/ready", timeout=4) as response:
        return json.load(response)["status"] == "ready"


def heartbeat(pid, wid):
    import psycopg
    url = os.environ["CARTREMEDY_DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://", 1)
    with psycopg.connect(url, connect_timeout=3) as conn:
        return bool(conn.execute("SELECT 1 FROM worker_health WHERE worker_id=%s AND pid=%s "
                                "AND status='running' AND last_heartbeat > NOW()-INTERVAL '30 seconds'",
                                (wid, pid)).fetchone())


def spawn(name, args, extra_env=None):
    env = dict(os.environ, CARTREMEDY_RUN_ID=run_id)
    if name in ("storefront", "merchant"):
        env = {key: value for key, value in env.items() if not key.startswith("CARTREMEDY_") or key == "CARTREMEDY_RUN_ID"}
    if extra_env:
        env.update(extra_env)
    with (state / f"{name}-{run_id}.log").open("x") as log:
        created[name] = subprocess.Popen(args, env=env, stdout=log, stderr=subprocess.STDOUT,
                                         stdin=subprocess.DEVNULL, start_new_session=True)


def profile_spec(profile_id):
    from cartremedy.runtime.model_profile import DEFAULT_MODEL_PROFILES
    return DEFAULT_MODEL_PROFILES.resolve(profile_id)


def ollama_ready():
    with opener.open("http://127.0.0.1:11434/api/version", timeout=2) as response:
        return response.status == 200


def start(ui):
    spec = None if ui else profile_spec(profile)
    manage_ollama = bool(spec and spec.provider == "ollama" and (spec.kv_cache_type or spec.flash_attention is not None))
    ports = {"storefront": 20831, "merchant": 20832} if ui else {"api": api_port, "worker": None}
    if manage_ollama:
        ports["ollama"] = 11434
    for name, port in ports.items():
        if saved(name):
            raise SystemExit(name + " already running; no changes")
        if port:
            with socket.socket() as sock:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                try:
                    sock.bind(("127.0.0.1", port))
                except OSError as exc:
                    raise SystemExit(f"port {port} ({name}) already occupied by another process; refusing to kill unmanaged process") from exc
    if ui:
        for name in ports:
            spawn(name, ["bash", "apps/web.sh", "start-" + name])
    else:
        tokens = [os.getenv("CARTREMEDY_" + role + "_TOKEN") for role in ("SHOPPER", "MERCHANT", "OPERATOR")]
        if not all(tokens) or len(set(tokens)) != 3:
            raise SystemExit("Set three distinct shopper, merchant and operator tokens.")
        if os.getenv("CARTREMEDY_SKIP_COMPOSE") != "1":
            subprocess.run(["docker", "compose", "up", "-d", "--wait"], check=True)
        subprocess.run([".venv/bin/alembic", "upgrade", "head"], check=True)
        if manage_ollama:
            ollama_env = {
                "OLLAMA_HOST": "127.0.0.1:11434",
                "OLLAMA_DEBUG": "1",
                "OLLAMA_NO_CLOUD": "1",
                "OLLAMA_NUM_PARALLEL": "1",
                "OLLAMA_MAX_LOADED_MODELS": "1",
            }
            if spec.kv_cache_type:
                ollama_env["OLLAMA_KV_CACHE_TYPE"] = spec.kv_cache_type
            if spec.flash_attention is not None:
                ollama_env["OLLAMA_FLASH_ATTENTION"] = "1" if spec.flash_attention else "0"
            spawn("ollama", ["ollama", "serve"], extra_env=ollama_env)
            ollama_deadline = time.monotonic() + 15
            while time.monotonic() < ollama_deadline:
                if created["ollama"].poll() is not None:
                    raise SystemExit("Managed ollama exited during startup. Inspect local run logs.")
                try:
                    if owns_port(created["ollama"].pid, 11434) and ollama_ready():
                        break
                except OSError:
                    pass
                time.sleep(0.3)
            else:
                raise SystemExit("Managed ollama readiness check timed out")
        spawn("api", [".venv/bin/cartremedy", "serve", "--storage", "postgres", "--external-worker",
                      "--port", str(api_port), "--model-profile", profile])
        spawn("worker", [".venv/bin/cartremedy", "worker", "--worker-id", worker_id,
                         "--lease-ttl", "30", "--model-profile", profile])
    deadline = time.monotonic() + 35
    while time.monotonic() < deadline:
        time.sleep(.4)
        if any(proc.poll() is not None for proc in created.values()):
            raise SystemExit("Child exited during startup. Inspect local run logs.")
        if not all(owns_port(created[name].pid, port) for name, port in ports.items() if port):
            continue
        try:
            if not ui and not (ready(api_port) and heartbeat(created["worker"].pid, worker_id)):
                continue
            if ui:
                for port in ports.values():
                    with opener.open(f"http://127.0.0.1:{port}/", timeout=4) as response:
                        if response.status != 200:
                            raise OSError("UI unavailable")
        except OSError:
            continue
        records = {name: identity(name, proc.pid, run_id) for name, proc in created.items()}
        if not all(records.values()):
            continue
        for name, record in records.items():
            temp = state / (name + "." + run_id)
            temp.write_text(json.dumps(record))
            temp.replace(state / (name + ".json"))
        print("ready", ", ".join(records), run_id)
        return
    raise SystemExit("Readiness or process identity check timed out")


if action == "stop":
    leftover = [name for name in ("merchant", "storefront", "api", "worker", "ollama") if not stop(name)]
    if leftover:
        raise SystemExit("still draining: " + ", ".join(leftover) + "; retained identity for follow-up")
elif action in ("start", "start-ui", "health"):
    from cartremedy.storage.postgres import DEFAULT_PG_URL
    os.environ.setdefault("CARTREMEDY_DATABASE_URL", DEFAULT_PG_URL)
    if action == "health":
        api, worker = saved("api"), saved("worker")
        if not api or not worker or not owns_port(api["pid"], api_port) or not ready(api_port) or not heartbeat(
            worker["pid"], "local-" + worker["run_id"]
        ):
            raise SystemExit("Local API or worker is not ready")
        if (state / "ollama.json").is_file():
            oll = saved("ollama")
            if not oll or not owns_port(oll["pid"], 11434) or not ollama_ready():
                raise SystemExit("Managed Ollama is not ready")
        print("ready")
    else:
        try:
            start(action == "start-ui")
        except BaseException:
            for proc in created.values():
                if proc.poll() is None:
                    proc.terminate()
            for proc in created.values():
                try:
                    proc.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
            raise
else:
    raise SystemExit("Usage: scripts/run-local.sh {start|health|start-ui|stop}")
PY
