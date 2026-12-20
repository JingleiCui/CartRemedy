#!/usr/bin/env python3
"""Create fresh migrated R1/R4 test databases and run pytest in a cleaned subprocess.

Edit the config block, then run this file. CLI flags may override runs/output.
Never connects tests to the normal `cartremedy` business database.
"""
from __future__ import annotations

from pathlib import Path
from urllib.parse import urlparse, urlunparse
import argparse
import os
import re
import secrets
import subprocess
import sys
import time

# --- user-editable config ---
ROOT = Path(__file__).resolve().parents[1]
PG_CONTAINER = "cartremedy-pg17"
PG_ADMIN_DB = "cartremedy"
PG_USER = "cartremedy"
PG_HOST = "127.0.0.1"
PG_PORT = 55432
PG_PASSWORD = "cartremedy_dev_password"
RUNS = 2
DESELECT = [
    "tests/test_t28_2_security_matrix.py::test_t28_2_e9_05_security_matrix_s01_to_s08",
]
DEFAULT_OUT = ROOT / ".cache/cartremedy/evidence/T30"
# ---------------------------

MAIN_DB_NAMES = {"cartremedy", "postgres", "template0", "template1"}
TEST_DB = re.compile(r"^cartremedy_test_(r1|r4)_[0-9]{8}_[0-9]{6}_[0-9a-f]{6}$")


def redact_url(url: str) -> str:
    parsed = urlparse(url.replace("postgresql+psycopg://", "postgresql://", 1))
    host = parsed.hostname or PG_HOST
    port = parsed.port or PG_PORT
    db = (parsed.path or "/").lstrip("/")
    return f"postgresql://{host}:{port}/{db}"


def database_name(url: str) -> str:
    parsed = urlparse(url.replace("postgresql+psycopg://", "postgresql://", 1))
    return (parsed.path or "/").lstrip("/")


def refuse_reason(url: str, role: str) -> str | None:
    name = database_name(url)
    if not name:
        return "missing_database_name"
    if name in MAIN_DB_NAMES:
        return "refuses_main_or_system_database"
    match = TEST_DB.fullmatch(name)
    if match is None or match.group(1) != role:
        return "name_or_role_mismatch"
    return None


def admin_sql(sql: str) -> str:
    result = subprocess.run(
        ["docker", "exec", PG_CONTAINER, "psql", "-U", PG_USER, "-d", PG_ADMIN_DB, "-Atc", sql],
        check=True, capture_output=True, text=True,
    )
    return result.stdout.strip()


def database_exists(name: str) -> bool:
    return admin_sql(f"SELECT 1 FROM pg_database WHERE datname='{name}'") == "1"


def create_database(name: str) -> None:
    if name in MAIN_DB_NAMES or TEST_DB.fullmatch(name) is None:
        raise SystemExit(f"refusing to create unsafe database name: {name}")
    if database_exists(name):
        raise SystemExit(f"refusing existing database: {name}")
    admin_sql(f'CREATE DATABASE "{name}"')


def make_url(name: str) -> str:
    return f"postgresql+psycopg://{PG_USER}:{PG_PASSWORD}@{PG_HOST}:{PG_PORT}/{name}"


def cleaned_env(r1_url: str, r4_url: str) -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if not key.startswith("CARTREMEDY_")}
    env["CARTREMEDY_R1_TEST_DATABASE_URL"] = r1_url
    env["CARTREMEDY_R4_TEST_DATABASE_URL"] = r4_url
    return env


def migrate(url: str, env: dict[str, str]) -> None:
    migrate_env = dict(env)
    migrate_env["CARTREMEDY_DATABASE_URL"] = url
    subprocess.run(
        ["uv", "run", "--locked", "alembic", "upgrade", "head"],
        cwd=ROOT, env=migrate_env, check=True,
    )


def run_once(out: Path, run_index: int) -> int:
    stamp = time.strftime("%Y%m%d_%H%M%S")
    suffix = secrets.token_hex(3)
    r1_name = f"cartremedy_test_r1_{stamp}_{suffix}"
    r4_name = f"cartremedy_test_r4_{stamp}_{suffix}"
    r1_url, r4_url = make_url(r1_name), make_url(r4_name)
    for role, url in (("r1", r1_url), ("r4", r4_url)):
        reason = refuse_reason(url, role)
        if reason:
            raise SystemExit(reason)
    if database_name(r1_url) == database_name(r4_url):
        raise SystemExit("r1_r4_must_be_separate")
    create_database(r1_name)
    create_database(r4_name)
    env = cleaned_env(r1_url, r4_url)
    migrate(r1_url, env)
    migrate(r4_url, env)
    for url in (r1_url, r4_url):
        current = subprocess.run(
            ["docker", "exec", PG_CONTAINER, "psql", "-U", PG_USER, "-d", database_name(url), "-Atc", "SELECT current_database()"],
            check=True, capture_output=True, text=True,
        ).stdout.strip()
        if current != database_name(url) or current in MAIN_DB_NAMES:
            raise SystemExit("migrated_database_mismatch")
    run_dir = out / f"isolated-run-{run_index}-{stamp}-{suffix}"
    run_dir.mkdir(parents=True, exist_ok=True)
    command = ["uv", "run", "--locked", "pytest", "-q", "-rs", *[f"--deselect={item}" for item in DESELECT]]
    print(f"run={run_index} r1={redact_url(r1_url)} r4={redact_url(r4_url)}")
    print("command:", " ".join(command))
    print("deselect:", ", ".join(DESELECT), "(real 9B 16K security matrix; resource gate)")
    print("deselect: local_model via pytest addopts")
    log_path = run_dir / "pytest.log"
    with log_path.open("w") as log:
        result = subprocess.run(command, cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT, text=True)
    summary = log_path.read_text(encoding="utf-8", errors="replace").strip().splitlines()
    print(summary[-1] if summary else f"pytest_exit={result.returncode}")
    (run_dir / "meta.json").write_text(
        "{\n"
        f'  "run": {run_index},\n'
        f'  "r1": "{redact_url(r1_url)}",\n'
        f'  "r4": "{redact_url(r4_url)}",\n'
        f'  "returncode": {result.returncode},\n'
        f'  "deselect": {DESELECT!r}\n'
        "}\n"
    )
    return result.returncode


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--runs", type=int, default=RUNS)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT / time.strftime("isolated-tests-%Y%m%d-%H%M%S"))
    parser.add_argument("--check-url", nargs=2, metavar=("ROLE", "URL"))
    args = parser.parse_args()
    if args.check_url:
        role, url = args.check_url
        reason = refuse_reason(url, role)
        print(reason or "accepted")
        return 1 if reason else 0
    args.out.mkdir(parents=True, exist_ok=True)
    codes = [run_once(args.out, index) for index in range(1, args.runs + 1)]
    return 0 if all(code == 0 for code in codes) else 1


if __name__ == "__main__":
    raise SystemExit(main())
