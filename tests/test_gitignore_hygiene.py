"""Git ignore contract: private runtime stays out; curated evidence stays trackable."""
from pathlib import Path
import subprocess

ROOT = Path(__file__).resolve().parents[1]


def ignored(path: str) -> bool:
    result = subprocess.run(
        ["git", "-C", str(ROOT), "check-ignore", "--no-index", "-q", "--", path],
        check=False,
    )
    return result.returncode == 0


def test_private_runtime_paths_are_ignored():
    for path in (
        ".env",
        "model.gguf",
        ".cache/cartremedy/evidence/RT-04/raw.json",
        "apps/storefront/.next/server.js",
        "state.sqlite3",
        "logs/run.log",
    ):
        assert ignored(path), path


def test_curated_evidence_and_source_remain_trackable():
    for path in (
        "docs/evidence/T29/production/t29-2-global-manifest.json",
        "docs/evidence/T28/production/leaf-b1-cross-end-1797763220/b1-consumer-order-1440.png",
        "docs/evidence/T30/production/leaf-affected-regression-1797763915/full-pg-regression-after-isolation.log",
        "uv.lock",
        "src/cartremedy/api.py",
    ):
        assert not ignored(path), path
