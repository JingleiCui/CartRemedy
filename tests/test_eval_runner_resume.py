"""Frozen development diagnostics preserve completed samples on resume."""

import asyncio
import json
from pathlib import Path

import pytest

def test_resume_checks_manifest_and_preserves_results(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    from probes import eval_runner

    calls = []

    async def fake_case(case, *, strategy, trial, profile_id, manifest_sha, **_):
        calls.append(case["case_id"])
        return {
            "manifest_sha256": manifest_sha,
            "profile_id": profile_id,
            "strategy": strategy,
            "trial": trial,
            "case_id": case["case_id"],
            "eval_class": case["eval_class"],
            "score": {},
            "status": "failed",
            "error": "timeout",
            "input_tokens": 0,
            "output_tokens": 0,
            "elapsed_ms": 0,
        }

    monkeypatch.setattr(eval_runner, "PostgresStorage", lambda _: None)
    monkeypatch.setattr(eval_runner, "run_isolated_case", fake_case)
    profile_ids = ["qwen3.8-27b-mlx-8k"]
    first = asyncio.run(eval_runner.run_dev_4case_comparison(profile_ids, tmp_path))
    files = {file.name: file.read_bytes() for file in tmp_path.iterdir()}
    assert asyncio.run(eval_runner.run_dev_4case_comparison(profile_ids, tmp_path)) == first
    assert calls == ["I1", "C1", "A1", "M1"]
    assert {file.name: file.read_bytes() for file in tmp_path.iterdir()} == files

    with pytest.raises(ValueError, match="frozen inputs"):
        asyncio.run(eval_runner.run_dev_4case_comparison(["qwen3.8-27b-mlx-16k"], tmp_path))

    manifest_path = tmp_path / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["virtual_date"] = "2000-01-01"
    manifest_path.write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match="frozen inputs"):
        asyncio.run(eval_runner.run_dev_4case_comparison(profile_ids, tmp_path))
    assert len(calls) == 4
