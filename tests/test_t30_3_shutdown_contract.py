"""Source contract for bounded API shutdown. Live SIGTERM evidence is recorded separately."""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_cli_sets_bounded_uvicorn_graceful_shutdown():
    text = (ROOT / "src/cartremedy/cli.py").read_text()
    assert "timeout_graceful_shutdown=5" in text


def test_sse_follow_exits_on_server_shutdown_and_bounds_db_reads():
    text = (ROOT / "src/cartremedy/api.py").read_text()
    assert "shutdown_event" in text
    assert "timeout=2.0" in text
    assert "while not shutting_down()" in text


def test_run_local_stop_does_not_abort_remaining_components():
    text = (ROOT / "scripts/run-local.sh").read_text()
    assert "leftover =" in text
    assert "still draining" in text
    assert 'raise SystemExit(name + " still draining' not in text
