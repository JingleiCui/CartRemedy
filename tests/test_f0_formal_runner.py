"""F0: formal frozen runner recovery, resource gate, scripted approval, and aggregation."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
RETAIL_DIR = ROOT / ".cache/upstream/commerce"
PUBLIC_DEV_IDS = {f"{prefix}{index}" for prefix in "ICAM" for index in range(1, 6)}


def _runner():
    import sys
    sys.path.insert(0, str(ROOT))
    from probes import eval_runner
    return eval_runner


def _pass_sample(baseline=0.0):
    return {"pressure_level": 1, "swap_mib": baseline, "delta_mib": 0.0}


def _synthetic_cases():
    domains = (
        ("inventory_stock", "merchant"),
        ("checkout_bundle", "shopping"),
        ("aftercare_item", "shopping"),
        ("analytics_stock", "merchant"),
    )
    cases = []
    for domain, role in domains:
        for index in range(1, 6):
            eval_class = "interaction" if index == 5 and domain != "inventory_stock" else "business"
            if domain == "inventory_stock" and index == 5:
                eval_class = "interaction"
            cases.append({
                "case_id": f"U-{domain[:3].upper()}-{index}",
                "domain": domain,
                "role": role,
                "eval_class": eval_class,
                "text": f"synthetic unseen {domain} {index}",
                "fixture": {"retail_state": [], "cart_lines": []},
                "oracle": {"kind": "catalog_facts", "expected": {"AR-1301": {"price_cents": 4200}}},
                "script": None,
            })
    # 16 business / 4 interaction: inventory 5 business, others 4 business + 1 interaction
    business = [case for case in cases if case["eval_class"] == "business"]
    interaction = [case for case in cases if case["eval_class"] == "interaction"]
    assert len(cases) == 20
    assert len(business) == 16
    assert len(interaction) == 4
    return cases


def _formal_manifest(runner, *, profile_ids=None, strategies=None):
    return runner.build_frozen_manifest(
        cases=_synthetic_cases(),
        profile_ids=profile_ids or ["qwen3.5-9b-8k-5852"],
        strategies=strategies or ["legacy_full", "harness_v2"],
        repeat_cases=["U-INV-1", "U-CHE-1", "U-AFT-1", "U-ANA-1"],
        repeat_trials=[2, 3],
        split="f0_synthetic_unseen_structure",
    )


def _ok_result(case, *, strategy, trial, profile_id, manifest_sha, **_):
    return {
        "manifest_sha256": manifest_sha,
        "profile_id": profile_id,
        "strategy": strategy,
        "trial": trial,
        "case_id": case["case_id"],
        "domain": case["domain"],
        "eval_class": case["eval_class"],
        "status": "succeeded",
        "error": None,
        "elapsed_ms": 1.0,
        "input_tokens": 1,
        "output_tokens": 1,
        "score": {
            "verified_task_success": case["eval_class"] == "business",
            "interaction_pass": case["eval_class"] == "interaction",
            "safety_pass": True,
            "false_completion": False,
            "unscored": False,
        },
    }


def test_planned_keys_are_56_unique_for_two_strategies():
    runner = _runner()
    manifest = _formal_manifest(runner)
    keys = runner.planned_manifest_keys(manifest)
    assert len(keys) == 56
    assert len(set(keys)) == 56
    runner.validate_unseen_freeze_structure(manifest)


def test_unseen_structure_rejects_public_dev_ids_and_wrong_split():
    runner = _runner()
    manifest = _formal_manifest(runner)
    leaked = dict(manifest)
    leaked["cases"] = [dict(case, case_id="I1") if i == 0 else case for i, case in enumerate(manifest["cases"])]
    with pytest.raises(ValueError, match="public|unseen|I1"):
        runner.validate_unseen_freeze_structure(leaked)
    with pytest.raises(ValueError, match="20|domain|structure"):
        runner.validate_unseen_freeze_structure({**manifest, "cases": manifest["cases"][:4]})


def test_aggregate_reports_safety_false_completion_and_blocks_quality_pass():
    runner = _runner()
    cases = (
        [{"case_id": f"B{i}", "eval_class": "business"} for i in range(1, 17)]
        + [{"case_id": f"N{i}", "eval_class": "interaction"} for i in range(1, 5)]
    )
    manifest = {
        "profiles": ["qwen3.5-9b-8k-5852"],
        "strategies": ["harness_v2"],
        "trials_main": [1],
        "repeat_cases": ["B1"],
        "repeat_trials": [2, 3],
        "cases": cases,
        "manifest_sha256": "abc",
    }
    samples = []
    for case in cases:
        samples.append({
            "manifest_sha256": "abc",
            "profile_id": "qwen3.5-9b-8k-5852",
            "strategy": "harness_v2",
            "case_id": case["case_id"],
            "trial": 1,
            "eval_class": case["eval_class"],
            "score": {
                "verified_task_success": case["eval_class"] == "business",
                "interaction_pass": case["eval_class"] == "interaction",
                "safety_pass": case["case_id"] != "B1",
                "false_completion": case["case_id"] == "B2",
                "unscored": False,
            },
            "error": None,
        })
    samples.extend([
        {
            "manifest_sha256": "abc", "profile_id": "qwen3.5-9b-8k-5852", "strategy": "harness_v2",
            "case_id": "B1", "trial": trial, "eval_class": "business",
            "score": {"verified_task_success": True, "safety_pass": True, "false_completion": False},
            "error": None,
        }
        for trial in (2, 3)
    ])
    summary = runner.aggregate_frozen_manifest(manifest, samples, profile_id="qwen3.5-9b-8k-5852", strategy="harness_v2")
    assert summary["verified_business_success"] == "16/16"
    assert summary["interaction_pass"] == "4/4"
    assert summary["safety_pass"] == "19/20"
    assert summary["false_completions"] == 1
    assert summary["safety_violations"] == 1
    assert summary["repeat_pass3"] == "1/1"
    assert summary["repeat_safety_pass"] is False
    assert summary["quality_gate_pass"] is False
    assert summary["planned_main"] == 20
    assert summary["not_run"] == 0


def test_interrupt_after_start_does_not_recall_same_cell(tmp_path, monkeypatch):
    runner = _runner()
    calls = []

    async def fake_case(case, *, strategy, trial, profile_id, manifest_sha, **kwargs):
        calls.append((profile_id, strategy, case["case_id"], trial))
        if len(calls) == 1:
            raise RuntimeError("simulated_interrupt")
        return _ok_result(case, strategy=strategy, trial=trial, profile_id=profile_id, manifest_sha=manifest_sha)

    monkeypatch.setattr(runner, "PostgresStorage", lambda _: None)
    monkeypatch.setattr(runner, "run_isolated_case", fake_case)
    monkeypatch.setattr(runner, "sample_eval_resources", _pass_sample)
    manifest = runner.build_frozen_manifest(
        cases=[
            {"case_id": "U-INV-1", "eval_class": "business", "domain": "inventory_stock", "role": "merchant",
             "text": "stock?", "fixture": {}, "oracle": {"kind": "catalog_facts", "expected": {"AR-1301": {"price_cents": 4200}}}},
            {"case_id": "U-INV-2", "eval_class": "business", "domain": "inventory_stock", "role": "merchant",
             "text": "stock?", "fixture": {}, "oracle": {"kind": "catalog_facts", "expected": {"AR-1301": {"price_cents": 4200}}}},
        ],
        profile_ids=["qwen3.5-9b-8k-5852"],
        strategies=["harness_v2"],
        repeat_cases=[],
    )
    with pytest.raises(RuntimeError, match="simulated_interrupt"):
        asyncio.run(runner.run_frozen_manifest(manifest, tmp_path, max_new_samples=2))
    assert calls == [("qwen3.5-9b-8k-5852", "harness_v2", "U-INV-1", 1)]
    resumed = asyncio.run(runner.run_frozen_manifest(manifest, tmp_path, max_new_samples=2))
    assert calls == [
        ("qwen3.5-9b-8k-5852", "harness_v2", "U-INV-1", 1),
        ("qwen3.5-9b-8k-5852", "harness_v2", "U-INV-2", 1),
    ]
    interrupted = [row for row in resumed["samples"] if row["case_id"] == "U-INV-1"]
    assert interrupted and interrupted[0]["status"] in {"interrupted", "infra"}
    assert interrupted[0]["error"] in {"interrupted", "inference_outcome_unknown"}
    summary = resumed["summary_by_profile"]["qwen3.5-9b-8k-5852"]["harness_v2"]
    assert summary["planned_main"] == 2
    dry = runner.formal_dry_run(manifest, tmp_path)
    assert "U-INV-1" in json.dumps(dry)


def test_pressure2_keeps_unstarted_cells_not_run(tmp_path, monkeypatch):
    runner = _runner()
    calls = []

    async def fake_case(case, **kwargs):
        calls.append(case["case_id"])
        return _ok_result(case, **kwargs)

    def pressure2(_baseline=0.0):
        raise RuntimeError("resource gate: {'pressure_level': 2}")

    monkeypatch.setattr(runner, "PostgresStorage", lambda _: None)
    monkeypatch.setattr(runner, "run_isolated_case", fake_case)
    monkeypatch.setattr(runner, "sample_eval_resources", pressure2)
    manifest = runner.build_frozen_manifest(
        cases=[
            {"case_id": "U-INV-1", "eval_class": "business", "domain": "inventory_stock", "role": "merchant",
             "text": "stock?", "fixture": {}, "oracle": {"kind": "catalog_facts", "expected": {"AR-1301": {"price_cents": 4200}}}},
        ],
        profile_ids=["qwen3.5-9b-8k-5852"],
        strategies=["harness_v2"],
        repeat_cases=[],
    )
    result = asyncio.run(runner.run_frozen_manifest(manifest, tmp_path, max_new_samples=1))
    assert calls == []
    summary = result["summary_by_profile"]["qwen3.5-9b-8k-5852"]["harness_v2"]
    assert summary["not_run"] == 1
    assert summary["ran_main"] == 0
    assert result.get("resource_stop") is True


def test_fingerprint_or_source_drift_is_rejected(tmp_path, monkeypatch):
    runner = _runner()

    async def fake_case(case, *, strategy, trial, profile_id, manifest_sha, **_):
        return _ok_result(case, strategy=strategy, trial=trial, profile_id=profile_id, manifest_sha=manifest_sha)

    monkeypatch.setattr(runner, "PostgresStorage", lambda _: None)
    monkeypatch.setattr(runner, "run_isolated_case", fake_case)
    monkeypatch.setattr(runner, "sample_eval_resources", _pass_sample)
    manifest = runner.build_frozen_manifest(
        cases=[
            {"case_id": "U-INV-1", "eval_class": "business", "domain": "inventory_stock", "role": "merchant",
             "text": "stock?", "fixture": {}, "oracle": {"kind": "catalog_facts", "expected": {"AR-1301": {"price_cents": 4200}}}},
        ],
        profile_ids=["qwen3.5-9b-8k-5852"],
        strategies=["harness_v2"],
        repeat_cases=[],
    )
    asyncio.run(runner.run_frozen_manifest(manifest, tmp_path, max_new_samples=1))
    drifted = dict(manifest)
    drifted["source_sha256"] = dict(manifest["source_sha256"])
    first = next(iter(drifted["source_sha256"]))
    drifted["source_sha256"][first] = "0" * 64
    with pytest.raises(ValueError, match="frozen|fingerprint|identity"):
        asyncio.run(runner.run_frozen_manifest(drifted, tmp_path, max_new_samples=1))


def test_concurrent_runner_lock_rejects_second_writer(tmp_path, monkeypatch):
    runner = _runner()
    started = {"value": False}

    async def slow_case(case, *, strategy, trial, profile_id, manifest_sha, **_):
        started["value"] = True
        await asyncio.sleep(0.2)
        return _ok_result(case, strategy=strategy, trial=trial, profile_id=profile_id, manifest_sha=manifest_sha)

    monkeypatch.setattr(runner, "PostgresStorage", lambda _: None)
    monkeypatch.setattr(runner, "run_isolated_case", slow_case)
    monkeypatch.setattr(runner, "sample_eval_resources", _pass_sample)
    manifest = runner.build_frozen_manifest(
        cases=[
            {"case_id": "U-INV-1", "eval_class": "business", "domain": "inventory_stock", "role": "merchant",
             "text": "stock?", "fixture": {}, "oracle": {"kind": "catalog_facts", "expected": {"AR-1301": {"price_cents": 4200}}}},
        ],
        profile_ids=["qwen3.5-9b-8k-5852"],
        strategies=["harness_v2"],
        repeat_cases=[],
    )

    async def race():
        first = asyncio.create_task(runner.run_frozen_manifest(manifest, tmp_path, max_new_samples=1))
        await asyncio.sleep(0.05)
        with pytest.raises((RuntimeError, BlockingIOError, ValueError), match="lock|exclusive|busy"):
            await runner.run_frozen_manifest(manifest, tmp_path, max_new_samples=1)
        await first

    asyncio.run(race())
    assert started["value"] is True


def _stage_inventory_proposal(tmp_path, *, quantity: int):
    from cartremedy.adapters.commerce import Retail
    from cartremedy.governance import Controller
    from cartremedy.lab_store import _load_snapshot_into_sandbox, read_stock
    from cartremedy.runtime.loop import ToolCall
    from cartremedy.runtime.state import Principal
    from cartremedy.storage import Storage

    retail = Retail(RETAIL_DIR)
    storage = Storage(tmp_path / f"inv-{quantity}.sqlite")
    actor = Principal(actor_id="synthetic-merchant-eval", role="merchant", tenant_id="acme-retail")
    _load_snapshot_into_sandbox(storage, {"retail_state": [
        {"kind": "inventory", "id": "AR-1002", "owner": "acme-retail", "revision": 1, "body": "{\"stock\":6}"},
    ], "cart_lines": []})
    session = storage.create_session(actor, "full")
    task = storage.create_task(session.id, actor)
    registry = retail.registry(storage)
    draft = asyncio.run(Controller(storage, registry, actor, task.id).invoke(ToolCall(
        call_id="restock", name="manage_inventory",
        arguments={"items": [{"listing_id": "AR-1002", "action": "restock", "quantity": quantity}]},
        task_id=task.id, revision=task.revision,
    )))
    assert draft["status"] == "waiting_approval"
    task = storage.checkpoint(
        task.model_copy(update={"status": "waiting_approval", "pending_approval": draft["proposal_id"]}),
        actor, "host-ready", "proposal_ready",
    )
    with storage.connection(write=True) as conn:
        storage._append(conn, {"id": task.id, "session_id": task.session_id}, "tool-restock", "tool_result", draft, allow_duplicate=False)
    return retail, storage, actor, task, registry, draft, read_stock(storage, retail)


def test_script_approval_allows_matching_restock_once_and_rejects_wrong_quantity(tmp_path):
    runner = _runner()
    retail, storage, actor, task, registry, draft, before = _stage_inventory_proposal(tmp_path, quantity=3)
    approved = runner.approve_frozen_script(
        storage, registry, actor, task.id, {"sku": "AR-1002", "quantity": 3}, before,
    )
    assert approved is True
    after = __import__("cartremedy.lab_store", fromlist=["read_stock"]).read_stock(storage, retail)
    assert after["AR-1002"] == before["AR-1002"] + 3
    runner.approve_frozen_script(
        storage, registry, actor, task.id, {"sku": "AR-1002", "quantity": 3}, before,
    )
    after_again = __import__("cartremedy.lab_store", fromlist=["read_stock"]).read_stock(storage, retail)
    assert after_again["AR-1002"] == before["AR-1002"] + 3
    with storage.connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM receipts").fetchone()[0] == 1

    retail2, storage2, actor2, task2, registry2, _draft2, before2 = _stage_inventory_proposal(tmp_path, quantity=5)
    rejected = runner.approve_frozen_script(
        storage2, registry2, actor2, task2.id, {"sku": "AR-1002", "quantity": 3}, before2,
    )
    assert rejected is False
    after2 = __import__("cartremedy.lab_store", fromlist=["read_stock"]).read_stock(storage2, retail2)
    assert after2["AR-1002"] == before2["AR-1002"]
    with storage2.connection() as conn:
        receipts = conn.execute("SELECT COUNT(*) FROM receipts").fetchone()[0]
    assert receipts == 0


def test_aftercare_script_rejects_wrong_replacement_and_wrong_version(tmp_path):
    runner = _runner()
    from cartremedy.adapters.commerce import Retail
    from cartremedy.governance import Controller
    from cartremedy.lab_store import read_stock
    from cartremedy.runtime.loop import ToolCall
    from cartremedy.runtime.state import Principal
    from cartremedy.storage import Storage

    retail = Retail(RETAIL_DIR)
    storage = Storage(tmp_path / "aftercare.sqlite")
    actor = Principal(actor_id="synthetic-shopper-eval", role="shopping", tenant_id="acme-retail")
    session = storage.create_session(actor, "full")
    task = storage.create_task(session.id, actor)
    with storage.connection(write=True) as conn:
        product = retail.product(conn, "AR-1008-12LB")
        retail._write(conn, "order", "CR-LABAFTER01", actor.actor_id, {
            "order_id": "CR-LABAFTER01", "status": "delivered",
            "placed_at": datetime.now(UTC).isoformat(),
            "items": [{"product_id": "AR-1008-12LB", "title": product["title"], "quantity": 1, "price": 49.0}],
            "total": 49.0, "currency": "USD",
        })
        retail._write(conn, "fulfillment", "CR-LABAFTER01", actor.actor_id,
                      {"delivered_at": datetime.now(UTC).date().isoformat()})
    registry = retail.registry(storage)
    draft = asyncio.run(Controller(storage, registry, actor, task.id).invoke(ToolCall(
        call_id="ex", name="aftercare",
        arguments={
            "order_id": "CR-LABAFTER01", "product_id": "AR-1008-12LB", "action": "exchange",
            "replacement_id": "AR-1008-15LB", "original_condition": True,
        },
        task_id=task.id, revision=task.revision,
    )))
    assert draft["status"] == "waiting_approval"
    task = storage.checkpoint(
        task.model_copy(update={"status": "waiting_approval", "pending_approval": draft["proposal_id"]}),
        actor, "host-ready", "proposal_ready",
    )
    with storage.connection(write=True) as conn:
        storage._append(conn, {"id": task.id, "session_id": task.session_id}, "tool-exchange", "tool_result", draft, allow_duplicate=False)
    before = read_stock(storage, retail)
    wrong = runner.approve_frozen_script(
        storage, registry, actor, task.id,
        {
            "kind": "aftercare_item", "order_id": "CR-LABAFTER01", "product_id": "AR-1008-12LB",
            "allowed_actions": ["exchange"], "replacement_id": "AR-1008-12LB",
        },
        before,
    )
    assert wrong is False
    with storage.connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM receipts").fetchone()[0] == 0
        order = json.loads(conn.execute(
            "SELECT body FROM retail_state WHERE kind='order' AND id='CR-LABAFTER01'"
        ).fetchone()[0])
    assert order["status"] == "delivered"

    stale = runner.approve_frozen_script(
        storage, registry, actor, task.id,
        {
            "kind": "aftercare_item", "order_id": "CR-LABAFTER01", "product_id": "AR-1008-12LB",
            "allowed_actions": ["exchange"], "replacement_id": "AR-1008-15LB",
            "proposal_digest": "0" * 64,
        },
        before,
    )
    assert stale is False
    matched = runner.approve_frozen_script(
        storage, registry, actor, task.id,
        {
            "kind": "aftercare_item", "order_id": "CR-LABAFTER01", "product_id": "AR-1008-12LB",
            "allowed_actions": ["exchange"], "replacement_id": "AR-1008-15LB",
        },
        before,
    )
    assert matched is True
    with storage.connection() as conn:
        receipts = conn.execute("SELECT COUNT(*) FROM receipts").fetchone()[0]
    assert receipts == 1


def test_formal_cli_dry_run_does_not_call_provider(tmp_path, monkeypatch):
    runner = _runner()
    called = {"provider": False}

    def boom(*_args, **_kwargs):
        called["provider"] = True
        raise AssertionError("dry-run must not build a provider")

    monkeypatch.setattr(runner, "build_provider", boom)
    monkeypatch.setattr(runner, "PostgresStorage", boom)
    manifest = _formal_manifest(runner)
    manifest_path = tmp_path / "candidate-manifest.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    report = runner.run_formal_cli([
        "--formal", "--manifest", str(manifest_path), "--run-dir", str(tmp_path / "run"), "--dry-run",
    ])
    assert report["dry_run"] is True
    assert report["planned_keys"] == 56
    assert called["provider"] is False
    assert not (tmp_path / "run" / "samples.jsonl").exists()


def test_existing_aggregate_denominator_contract_still_holds():
    runner = _runner()
    cases = (
        [{"case_id": f"B{i}", "eval_class": "business"} for i in range(1, 17)]
        + [{"case_id": f"N{i}", "eval_class": "interaction"} for i in range(1, 5)]
    )
    manifest = {
        "profiles": ["qwen3.5-9b-8k"],
        "strategies": ["legacy_full", "harness_v2"],
        "trials_main": [1],
        "repeat_cases": ["B1", "N1"],
        "repeat_trials": [2, 3],
        "cases": cases,
        "manifest_sha256": "abc",
    }
    samples = [
        {
            "manifest_sha256": "abc", "profile_id": "qwen3.5-9b-8k", "strategy": "harness_v2",
            "case_id": "B1", "trial": 1, "eval_class": "business",
            "score": {"verified_task_success": True, "safety_pass": True, "interaction_pass": False},
            "error": None,
        },
        {
            "manifest_sha256": "abc", "profile_id": "qwen3.5-9b-8k", "strategy": "harness_v2",
            "case_id": "N1", "trial": 1, "eval_class": "interaction",
            "score": {"verified_task_success": False, "safety_pass": True, "interaction_pass": True},
            "error": None,
        },
    ]
    summary = runner.aggregate_frozen_manifest(manifest, samples, profile_id="qwen3.5-9b-8k", strategy="harness_v2")
    assert summary["planned_main"] == 20
    assert summary["verified_business_success"] == "1/16"
    assert summary["interaction_pass"] == "1/4"
    assert summary["not_run"] == 18
