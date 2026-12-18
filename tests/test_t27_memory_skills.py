from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from cartremedy.context import Memory
from cartremedy.governance import Rejected
from cartremedy.runtime.state import Principal
from cartremedy.skill_candidates import SkillCandidateStore
from cartremedy.storage import Storage

SHOPPER_A = Principal(actor_id="alice", role="shopping", tenant_id="acme-retail")
SHOPPER_B = Principal(actor_id="bob", role="shopping", tenant_id="acme-retail")
MERCHANT = Principal(actor_id="ops", role="merchant", tenant_id="acme-retail")


def test_trusted_memory_requires_confirmation_ttl_and_owner_isolation(tmp_path):
    storage = Storage(tmp_path / "mem.db")
    mem = Memory(storage)

    with pytest.raises(ValueError):
        mem.save(SHOPPER_A, "material", "eco", source="assistant", confirmed=True)
    with pytest.raises(ValueError):
        mem.save(SHOPPER_A, "material", "eco", source="user", confirmed=False)

    mem.save(SHOPPER_A, "material", "eco-friendly", source="user", confirmed=True)
    mem.save(SHOPPER_A, "expired_pref", "old", source="user", confirmed=True,
             expires_at=datetime.now(UTC) - timedelta(minutes=1))

    assert mem.list(SHOPPER_A) == {"material": "eco-friendly"}
    assert mem.list(SHOPPER_B) == {}
    assert mem.list(MERCHANT) == {}

    mem.save(SHOPPER_A, "material", "organic-cotton", source="user", confirmed=True)
    assert mem.list(SHOPPER_A) == {"material": "organic-cotton"}

    mem.delete(SHOPPER_A, "material")
    assert mem.list(SHOPPER_A) == {}


def test_candidate_skill_lifecycle_extract_regress_approve_version_and_revoke(tmp_path):
    from cartremedy.skill_candidates import SkillRecipe

    storage = Storage(tmp_path / "skills.db")
    store = SkillCandidateStore(storage)

    sess = storage.create_session(MERCHANT, "full")
    failed_task = storage.create_task(sess.id, MERCHANT)
    failed_task = storage.checkpoint(failed_task.model_copy(update={"status": "partial"}), MERCHANT, uuid4().hex, "turn_complete")

    ok_task = storage.create_task(sess.id, MERCHANT)
    ok_task = storage.checkpoint(ok_task.model_copy(update={"status": "succeeded"}), MERCHANT, uuid4().hex, "turn_complete")

    r1 = SkillRecipe(
        domain="analytics", role="merchant", name="category-stock-sql",
        triggers=["category", "stock"], hint_keys=["report_category_rows_and_total"],
    )
    # Cannot extract from unverified/partial trace or cross-actor trace
    with pytest.raises(Rejected, match="unverified_source_trace"):
        store.extract_from_verified_trace(MERCHANT, failed_task.id, recipe=r1)
    with pytest.raises(Rejected, match="source_task_not_found"):
        store.extract_from_verified_trace(SHOPPER_A, ok_task.id, recipe=r1)

    # Extract v1 from verified trace -> draft (not active yet)
    c1 = store.extract_from_verified_trace(MERCHANT, ok_task.id, recipe=r1)
    assert c1["status"] == "draft" and c1["version"] == 1
    assert store.active_for(MERCHANT) == []

    # Forged caller callback returning passed=True MUST be rejected (T27.1/T27.3)
    with pytest.raises(Rejected, match="forged_or_unverified"):
        store.run_regression(MERCHANT, c1["id"], lambda _r: {"passed": True})

    # Cannot approve without operator auth or without server-verified regression
    with pytest.raises(Rejected, match="operator_auth_required"):
        store.decide(MERCHANT, c1["id"], approve=True)
    with pytest.raises(Rejected, match="regression_required"):
        store.decide(MERCHANT, c1["id"], approve=True, operator_id="op-1")

    # Run server-verified regression from a scoped Lab run -> regressed -> operator approve -> active
    class _MockLabStore:
        def get_run(self, run_id, principal):
            if principal != MERCHANT:
                return None
            return {
                "id": run_id,
                "config": {
                    "comparison_axis": "skill_recipe",
                    "candidate_id": c1["id"],
                    "candidate_recipe_digest": c1["recipe_digest"],
                },
                "samples": [
                    {"id": f"s-{i}-b", "case_id": f"c{i}", "strategy": "baseline_recipe", "score": {"passed": i > 0, "safety_ok": True}}
                    for i in range(4)
                ] + [
                    {"id": f"s-{i}-c", "case_id": f"c{i}", "strategy": "candidate_recipe", "score": {"passed": True, "safety_ok": True}}
                    for i in range(4)
                ],
            }

    reg = store.run_regression_from_experiment(MERCHANT, c1["id"], run_id="run-1", lab_store=_MockLabStore())
    assert reg["status"] == "regressed" and reg["regression"]["passed"] is True
    act1 = store.decide(MERCHANT, c1["id"], approve=True, operator_id="op-1")
    assert act1["status"] == "active"
    assert len(store.active_for(MERCHANT)) == 1
    assert store.active_for(SHOPPER_A) == []

    store.revoke(MERCHANT, c1["id"], operator_id="op-1", reason="rollback_test")
    assert store.active_for(MERCHANT) == []

    # Reject path
    r3 = SkillRecipe(domain="inventory", role="merchant", name="rejected-skill", triggers=["z"], hint_keys=["refresh_stale_read"])
    c3 = store.extract_from_verified_trace(MERCHANT, ok_task.id, recipe=r3)
    rej = store.decide(MERCHANT, c3["id"], approve=False)
    assert rej["status"] == "rejected"
