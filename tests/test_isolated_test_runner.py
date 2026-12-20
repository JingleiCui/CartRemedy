"""Isolation runner refuses the business database and mismatched test names."""
from pathlib import Path
import importlib.util
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
RUNNER = ROOT / "scripts" / "run-isolated-tests.py"


def load_runner():
    spec = importlib.util.spec_from_file_location("run_isolated_tests", RUNNER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_runner_refuses_main_and_mismatched_databases():
    runner = load_runner()
    main = "postgresql+psycopg://cartremedy:cartremedy_dev_password@127.0.0.1:55432/cartremedy"
    old = "postgresql+psycopg://cartremedy:cartremedy_dev_password@127.0.0.1:55432/cartremedy_t284_b1_1797763220"
    r1 = "postgresql+psycopg://cartremedy:cartremedy_dev_password@127.0.0.1:55432/cartremedy_test_r1_20261220_192200_abcdef"
    r4 = "postgresql+psycopg://cartremedy:cartremedy_dev_password@127.0.0.1:55432/cartremedy_test_r4_20261220_192200_abcdef"
    assert runner.refuse_reason(main, "r1") == "refuses_main_or_system_database"
    assert runner.refuse_reason(old, "r1") == "name_or_role_mismatch"
    assert runner.refuse_reason(r4, "r1") == "name_or_role_mismatch"
    assert runner.refuse_reason(r1, "r1") is None
    assert runner.refuse_reason(r4, "r4") is None
    redacted = runner.redact_url(main)
    assert "cartremedy_dev_password" not in redacted
    assert "cartremedy:" not in redacted


def test_cleaned_env_drops_parent_cartremedy_pollution(monkeypatch):
    runner = load_runner()
    monkeypatch.setenv("CARTREMEDY_DATABASE_URL", "postgresql+psycopg://cartremedy:secret@127.0.0.1:55432/cartremedy")
    monkeypatch.setenv("CARTREMEDY_R1_TEST_DATABASE_URL", "postgresql+psycopg://cartremedy:secret@127.0.0.1:55432/old")
    env = runner.cleaned_env(
        "postgresql+psycopg://cartremedy:cartremedy_dev_password@127.0.0.1:55432/cartremedy_test_r1_20261220_192200_abcdef",
        "postgresql+psycopg://cartremedy:cartremedy_dev_password@127.0.0.1:55432/cartremedy_test_r4_20261220_192200_abcdef",
    )
    assert "CARTREMEDY_DATABASE_URL" not in env
    assert env["CARTREMEDY_R1_TEST_DATABASE_URL"].endswith("cartremedy_test_r1_20261220_192200_abcdef")
    assert env["CARTREMEDY_R4_TEST_DATABASE_URL"].endswith("cartremedy_test_r4_20261220_192200_abcdef")


def test_cli_check_url_refuses_business_database():
    result = subprocess.run(
        [sys.executable, str(RUNNER), "--check-url", "r1",
         "postgresql+psycopg://cartremedy:cartremedy_dev_password@127.0.0.1:55432/cartremedy"],
        cwd=ROOT, capture_output=True, text=True,
    )
    assert result.returncode == 1
    assert "refuses_main_or_system_database" in result.stdout
    assert "cartremedy_dev_password" not in result.stdout + result.stderr
