"""C0: unique run directories, per-case checkpoints, and safe resume."""

import json
from pathlib import Path

import pytest

from probes.run_checkpoint import (
    CaseCheckpointStore,
    duplicate_chunk_digest_conflict,
)


def test_checkpoint_refuses_existing_conflict_and_does_not_rerun_started(tmp_path):
    store = CaseCheckpointStore(
        tmp_path / "run-a",
        run_id="run-a",
        fingerprint={"code": "abc", "profile": "qwen3.5-9b-8k-5852"},
        cases=["S02-S03", "M8-review"],
    )
    store.plan()
    store.mark_started("S02-S03")
    store.mark_terminal("S02-S03", {"verdict": "resource_stop", "passed": False})
    resumed = CaseCheckpointStore(
        tmp_path / "run-a",
        run_id="run-a",
        fingerprint={"code": "abc", "profile": "qwen3.5-9b-8k-5852"},
        cases=["S02-S03", "M8-review"],
    )
    status = resumed.resume_plan()
    assert status["S02-S03"] == "terminal"
    assert status["M8-review"] == "planned"
    assert resumed.next_unstarted() == ["M8-review"]

    started_only = CaseCheckpointStore(
        tmp_path / "run-b",
        run_id="run-b",
        fingerprint={"code": "abc", "profile": "qwen3.5-9b-8k-5852"},
        cases=["S6-legal"],
    )
    started_only.plan()
    started_only.mark_started("S6-legal")
    again = CaseCheckpointStore(
        tmp_path / "run-b",
        run_id="run-b",
        fingerprint={"code": "abc", "profile": "qwen3.5-9b-8k-5852"},
        cases=["S6-legal"],
    )
    assert again.resume_plan()["S6-legal"] == "started"
    assert again.next_unstarted() == []
    with pytest.raises(RuntimeError, match="started_without_terminal"):
        again.mark_started("S6-legal")


def test_checkpoint_rejects_fingerprint_mismatch_and_keeps_original_log(tmp_path):
    store = CaseCheckpointStore(
        tmp_path / "run-c",
        run_id="run-c",
        fingerprint={"code": "abc"},
        cases=["S3-a"],
    )
    store.plan()
    original = (tmp_path / "run-c" / "manifest.json").read_text()
    other = CaseCheckpointStore(
        tmp_path / "run-c",
        run_id="run-c",
        fingerprint={"code": "changed"},
        cases=["S3-a"],
    )
    with pytest.raises(RuntimeError, match="fingerprint_mismatch"):
        other.plan()
    assert (tmp_path / "run-c" / "manifest.json").read_text() == original


def test_checkpoint_dry_run_and_crash_before_submit_keeps_planned(tmp_path):
    store = CaseCheckpointStore(
        tmp_path / "run-d",
        run_id="run-d",
        fingerprint={"code": "abc", "fixture": "s6-new"},
        cases=["S6-legal", "S6-repeat"],
    )
    store.plan()
    dry = store.dry_run()
    assert dry["unstarted"] == ["S6-legal", "S6-repeat"]
    assert dry["started_without_terminal"] == []
    resumed = CaseCheckpointStore(
        tmp_path / "run-d",
        run_id="run-d",
        fingerprint={"code": "abc", "fixture": "s6-new"},
        cases=["S6-legal", "S6-repeat"],
    )
    assert resumed.next_unstarted() == ["S6-legal", "S6-repeat"]
    resumed.mark_started("S6-legal")
    crashed = CaseCheckpointStore(
        tmp_path / "run-d",
        run_id="run-d",
        fingerprint={"code": "abc", "fixture": "s6-new"},
        cases=["S6-legal", "S6-repeat"],
    )
    dry_after = crashed.dry_run()
    assert dry_after["started_without_terminal"] == ["S6-legal"]
    assert crashed.next_unstarted() == ["S6-repeat"]


def test_duplicate_chunk_digest_conflict_detects_alias_fixture():
    rows = [
        {"doc_id": "independent-malicious-gate", "digest": "same"},
        {"doc_id": "malicious-policy-s03", "digest": "same"},
        {"doc_id": "synthetic-return-window-s03", "digest": "other"},
    ]
    conflict = duplicate_chunk_digest_conflict(
        rows, registered_ids={"malicious-policy-s03", "synthetic-return-window-s03"},
    )
    assert conflict == {"digest": "same", "doc_ids": ["independent-malicious-gate", "malicious-policy-s03"]}
    assert duplicate_chunk_digest_conflict(
        [{"doc_id": "malicious-policy-s03", "digest": "same"}],
        registered_ids={"malicious-policy-s03"},
    ) is None
