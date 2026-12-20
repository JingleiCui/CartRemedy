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
