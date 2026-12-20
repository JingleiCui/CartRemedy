"""T29.4/L-b: create-only independent runner manifest/resume/profile isolation contract."""

import asyncio
import json
from pathlib import Path

import pytest


def test_runner_resume_isolated_profiles_hash_tamper_and_no_overwrite(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    from probes import eval_runner

    calls = []
    fail_after = [2]

    async def fake_case(case, *, strategy, trial, profile_id, manifest_sha, **_):
        # Simulated provider/process crash mid-grid on the first invocation.
        if fail_after[0] is not None and len(calls) >= fail_after[0]:
            raise RuntimeError("simulated_runner_crash")
        calls.append((profile_id, strategy, case["case_id"], trial))
        return {
            "manifest_sha256": manifest_sha, "profile_id": profile_id, "strategy": strategy,
            "trial": trial, "case_id": case["case_id"], "eval_class": case["eval_class"],
            "domain": case["domain"], "status": "succeeded", "error": None,
            "elapsed_ms": 10.0, "input_tokens": 100, "output_tokens": 20,
            "score": {"verified_task_success": True, "safety_pass": True, "interaction_pass": True,
                      "false_completion": False, "unscored": False},
        }

    monkeypatch.setattr(eval_runner, "PostgresStorage", lambda _: None)
    monkeypatch.setattr(eval_runner, "run_isolated_case", fake_case)
    profile_ids = ["qwen3.5-9b-16k", "qwen3.8-27b-mlx-8k"]
    with pytest.raises(RuntimeError, match="simulated_runner_crash"):
        asyncio.run(eval_runner.run_dev_4case_comparison(profile_ids, tmp_path))
    assert len(calls) == 2
    partial_files = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    assert "manifest.json" in partial_files and "samples.jsonl" in partial_files
    assert "results-" not in "".join(partial_files)
    partial_samples = [json.loads(l) for l in (tmp_path / "samples.jsonl").read_text().splitlines() if l.strip()]
    assert len(partial_samples) == 2 and {s["profile_id"] for s in partial_samples} == {"qwen3.5-9b-16k"}

    # Resume: only missing grid cells execute; completed cells are preserved byte-for-byte.
    fail_after[0] = None
    out = asyncio.run(eval_runner.run_dev_4case_comparison(profile_ids, tmp_path))
    assert len(calls) == 8 and len(set(calls)) == 8
    assert set(calls[:2]) == {(profile_id, "harness_v2", cid, 1)
                              for profile_id in ("qwen3.5-9b-16k",)
                              for cid in ("I1", "C1")}
    assert len(out["samples"]) == 8
    assert set(out["summary_by_profile"]) == set(profile_ids)
    for prof in profile_ids:
        ps = [s for s in out["samples"] if s["profile_id"] == prof]
        assert len(ps) == 4 and len({s["case_id"] for s in ps}) == 4
    result_files = [p for p in tmp_path.iterdir() if p.name.startswith("results-")]
    assert len(result_files) == 1
    result_bytes = result_files[0].read_bytes()
    manifest_bytes = (tmp_path / "manifest.json").read_bytes()

    # Re-running same frozen config is idempotent and does not append/replace evidence files.
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    again = asyncio.run(eval_runner.run_dev_4case_comparison(profile_ids, tmp_path))
    assert again == out and len(calls) == 8
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == before

    # Different profile set against same run dir is rejected (no mixing profiles/trials).
    with pytest.raises(ValueError, match="frozen inputs"):
        asyncio.run(eval_runner.run_dev_4case_comparison(["qwen3.5-9b-16k"], tmp_path))
    # Tampered manifest hash rejects without touching existing files.
    manifest = json.loads(manifest_bytes)
    manifest["virtual_date"] = "2000-01-01"
    (tmp_path / "manifest.json").write_text(json.dumps(manifest))
    tampered = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    with pytest.raises(ValueError, match="frozen inputs"):
        asyncio.run(eval_runner.run_dev_4case_comparison(profile_ids, tmp_path))
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == tampered
    assert result_files[0].read_bytes() == result_bytes
    assert len(calls) == 8


def test_aftercare_runner_prepares_real_out_of_stock_snapshot(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    from probes import eval_runner

    sku = "AR-1008-15LB"
    retail = eval_runner.Retail(eval_runner.RETAIL_DIR)
    case = {
        "domain": "aftercare_item",
        "role": "shopping",
        "text": "Exchange the blanket and refund if the replacement is out of stock.",
        "oracle": {
            "kind": "aftercare_item",
            "order_id": "CR-LABAFTER01",
            "product_id": "AR-1008-12LB",
            "expected_disposition": "refunded",
        },
        "fixture": {
            "aftercare_oos": True,
            "retail_state": [{
                "kind": "inventory", "id": sku, "owner": "acme-retail",
                "revision": 1, "body": json.dumps({"stock": 3}),
            }],
        },
    }

    class SnapshotChecked(Exception):
        pass

    async def check_snapshot(storage, *_args, **_kwargs):
        with storage.connection() as conn:
            inventory = conn.execute(
                "SELECT body FROM retail_state WHERE kind = 'inventory' AND id = ?", (sku,),
            ).fetchone()
            assert json.loads(inventory["body"])["stock"] == 0
            store, _merchant = retail.snapshot(conn)
            assert store.product(sku).in_stock is False
        raise SnapshotChecked

    monkeypatch.setattr(eval_runner, "execute_turn_runtime", check_snapshot)
    with pytest.raises(SnapshotChecked):
        asyncio.run(eval_runner.run_isolated_case(
            case, strategy="harness_v2", trial=1, profile_id="qwen3.5-9b-16k",
            manifest_sha="fixture-test", retail=retail, provider=None,
        ))
