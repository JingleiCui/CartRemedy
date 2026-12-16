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
    storage = Storage(tmp_path / "skills.db")
    store = SkillCandidateStore(storage)

    sess = storage.create_session(MERCHANT, "full")
    failed_task = storage.create_task(sess.id, MERCHANT)
    failed_task = storage.checkpoint(failed_task.model_copy(update={"status": "partial"}), MERCHANT, uuid4().hex, "turn_complete")

    ok_task = storage.create_task(sess.id, MERCHANT)
    ok_task = storage.checkpoint(ok_task.model_copy(update={"status": "succeeded"}), MERCHANT, uuid4().hex, "turn_complete")

    # Cannot extract from unverified/partial trace or cross-actor trace
    with pytest.raises(Rejected, match="unverified_source_trace"):
        store.extract_from_verified_trace(MERCHANT, failed_task.id, name="bad-skill", triggers=["x"], content="bad")
    with pytest.raises(Rejected, match="source_task_not_found"):
        store.extract_from_verified_trace(SHOPPER_A, ok_task.id, name="stolen", triggers=["x"], content="bad")

    # Extract v1 from verified trace -> draft (not active yet)
    c1 = store.extract_from_verified_trace(
        MERCHANT, ok_task.id, name="category-stock-sql", triggers=["category", "stock"],
        content="Use SELECT category, SUM(stock) FROM listings GROUP BY category ORDER BY SUM(stock) DESC.",
    )
    assert c1["status"] == "draft" and c1["version"] == 1
    assert store.active_for(MERCHANT) == []

    # Cannot approve before isolated regression
    with pytest.raises(Rejected, match="regression_required"):
        store.decide(MERCHANT, c1["id"], approve=True)

    # Run isolated regression -> regressed -> approve -> active
    reg = store.run_regression(MERCHANT, c1["id"], lambda row: {"passed": "GROUP BY" in row["content"], "cases": 3})
    assert reg["status"] == "regressed"
    act1 = store.decide(MERCHANT, c1["id"], approve=True)
    assert act1["status"] == "active"
    assert len(store.active_for(MERCHANT)) == 1
    assert store.active_for(SHOPPER_A) == []

    # Extract v2 -> regress -> approve supersedes v1 -> revoke rolls back
    c2 = store.extract_from_verified_trace(
        MERCHANT, ok_task.id, name="category-stock-sql", triggers=["category", "stock"],
        content="Always verify live listings with SUM(stock) grouped by category.",
    )
    assert c2["version"] == 2
    store.run_regression(MERCHANT, c2["id"], lambda _r: {"passed": True})
    store.decide(MERCHANT, c2["id"], approve=True)
    active = store.active_for(MERCHANT)
    assert len(active) == 1 and active[0]["version"] == 2

    store.revoke(MERCHANT, c2["id"])
    assert store.active_for(MERCHANT) == []

    # Reject path
    c3 = store.extract_from_verified_trace(MERCHANT, ok_task.id, name="rejected-skill", triggers=["z"], content="test")
    rej = store.decide(MERCHANT, c3["id"], approve=False)
    assert rej["status"] == "rejected"
