"""Only disposable processes owned by this test may be signalled."""
import os
import subprocess
import sys


def test_stop_ignores_foreign_process_with_next_in_argv(tmp_path):
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", "next"])
    try:
        (tmp_path / "merchant.pid").write_text(str(proc.pid))
        subprocess.run(["bash", "scripts/run-local.sh", "stop"], check=True, timeout=8,
                       env={**os.environ, "CARTREMEDY_RUN_STATE_DIR": str(tmp_path)})
        assert proc.poll() is None
    finally:
        if proc.poll() is None:
            proc.terminate()
        proc.wait(timeout=5)


def test_stop_skips_corrupt_record_and_stops_verified_sibling(tmp_path):
    import json
    from pathlib import Path

    marker = "test-owned-worker"
    log = tmp_path / f"worker-{marker}.log"
    with log.open("w") as out:
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], stdout=out)
    try:
        def ps(*args):
            return subprocess.check_output(["ps", *args], text=True).strip()

        (tmp_path / "merchant.json").write_text('{"pid":')
        (tmp_path / "worker.json").write_text(json.dumps({
            "pid": proc.pid,
            "run_id": marker,
            "start": ps("-p", str(proc.pid), "-o", "lstart="),
            "command": ps("-ww", "-p", str(proc.pid), "-o", "command="),
            "cwd": str(Path.cwd().resolve()),
        }))
        result = subprocess.run(["bash", "scripts/run-local.sh", "stop"], timeout=8,
                                capture_output=True, text=True,
                                env={**os.environ, "CARTREMEDY_RUN_STATE_DIR": str(tmp_path)})
        assert result.returncode == 0, result.stderr
        assert proc.wait(timeout=5) != 0
        assert (tmp_path / "merchant.json").read_text() == '{"pid":'
        assert not (tmp_path / "worker.json").exists()
    finally:
        if proc.poll() is None:
            proc.terminate()
        proc.wait(timeout=5)


def test_stop_continues_other_owned_components_when_one_ignores_sigterm(tmp_path):
    import json
    from pathlib import Path

    def ps(*args):
        return subprocess.check_output(["ps", *args], text=True).strip()

    def record(name, proc, marker):
        (tmp_path / f"{name}.json").write_text(json.dumps({
            "pid": proc.pid,
            "run_id": marker,
            "start": ps("-p", str(proc.pid), "-o", "lstart="),
            "command": ps("-ww", "-p", str(proc.pid), "-o", "command="),
            "cwd": str(Path.cwd().resolve()),
        }))

    merchant_marker = "owned-merchant-hang"
    worker_marker = "owned-worker-stop"
    merchant_log = tmp_path / f"merchant-{merchant_marker}.log"
    worker_log = tmp_path / f"worker-{worker_marker}.log"
    with merchant_log.open("w") as merchant_out, worker_log.open("w") as worker_out:
        merchant = subprocess.Popen(
            [sys.executable, "-c", "import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(30)"],
            stdout=merchant_out,
        )
        worker = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            stdout=worker_out,
        )
    try:
        record("merchant", merchant, merchant_marker)
        record("worker", worker, worker_marker)
        result = subprocess.run(
            ["bash", "scripts/run-local.sh", "stop"], timeout=20,
            capture_output=True, text=True,
            env={**os.environ, "CARTREMEDY_RUN_STATE_DIR": str(tmp_path)},
        )
        assert result.returncode != 0
        assert "merchant" in (result.stdout + result.stderr)
        assert merchant.poll() is None
        assert worker.wait(timeout=5) != 0
        assert (tmp_path / "merchant.json").exists()
        assert not (tmp_path / "worker.json").exists()
        repeat = subprocess.run(
            ["bash", "scripts/run-local.sh", "stop"], timeout=20,
            capture_output=True, text=True,
            env={**os.environ, "CARTREMEDY_RUN_STATE_DIR": str(tmp_path)},
        )
        assert repeat.returncode != 0
        assert merchant.poll() is None
    finally:
        for proc in (merchant, worker):
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=5)
