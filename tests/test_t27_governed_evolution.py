"""Governed Skill Evolution tests covering T27.1 (scoping/auth/legacy), T27.2 (SkillRecipe allowlist/model gen), T27.3 (unforgeable regression), and T27.4 (CAS activation & safety auto-revoke)."""

import asyncio
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest

from cartremedy.api import create_app
from cartremedy.governance import Rejected
from cartremedy.runtime.provider import ModelResponse, ProposedCall
from cartremedy.runtime.state import Principal
from cartremedy.skill_candidates import (
    SkillCandidateStore,
    SkillRecipe,
    propose_skill_recipe_with_model,
    validate_skill_recipe,
)
from cartremedy.skills import SkillRegistry
from cartremedy.storage import Storage

MERCHANT_A = Principal(actor_id="ops-a", role="merchant", tenant_id="acme")
MERCHANT_B = Principal(actor_id="ops-b", role="merchant", tenant_id="acme")
SHOPPER_A = Principal(actor_id="buyer-a", role="shopping", tenant_id="acme")


def test_t27_1_and_t27_2_scoping_legacy_unreviewed_and_recipe_validation(tmp_path):
    """AC-27.1a/b/c & AC-27.2b: partial+receipt rejected, same-tenant cross-owner blocked, legacy_unreviewed never loaded, non-allowlisted/SKU/SQL/cross-domain recipes rejected."""
    storage = Storage(tmp_path / "gov.db")
    store = SkillCandidateStore(storage)

    sess = storage.create_session(MERCHANT_A, "full")
    partial_task = storage.create_task(sess.id, MERCHANT_A)
    partial_task = storage.checkpoint(partial_task.model_copy(update={"status": "partial"}), MERCHANT_A, uuid4().hex, "turn_complete")
    # Even if a partial task has a receipt, T27.1 forbids promoting it to verified_skill!
    with storage.connection(write=True) as conn:
        conn.execute(
            "INSERT INTO proposals(id, task_id, idempotency_key, digest, body) VALUES('p1', ?, 'k1', 'd1', '{}')",
            (partial_task.id,),
        )
        conn.execute("INSERT INTO receipts(id, proposal_id, idempotency_key, result) VALUES('r1', 'p1', 'k1', '{}')")

    good_recipe = SkillRecipe(
        domain="inventory", role="merchant", name="inv-lookup-hint",
        triggers=["inventory", "stock"], hint_keys=["lookup_archived_name_before_paging"],
    )
    with pytest.raises(Rejected, match="unverified_source_trace"):
        store.extract_from_verified_trace(MERCHANT_A, partial_task.id, recipe=good_recipe)

    # T27.2b: Reject non-allowlisted hint, cross-domain hint, SKU/amount/SQL/prompt injection
    with pytest.raises(Rejected, match="disallowed_hint_key"):
        validate_skill_recipe(
            SkillRecipe(domain="inventory", role="merchant", name="bad-1", triggers=["x"], hint_keys=["arbitrary_hack"]),
            expected_domain="inventory", expected_role="merchant",
        )
    with pytest.raises(Rejected, match="cross_domain_hint"):
        validate_skill_recipe(
            SkillRecipe(domain="inventory", role="merchant", name="bad-2", triggers=["x"], hint_keys=["refresh_cart_quote_before_checkout"]),
            expected_domain="inventory", expected_role="merchant",
        )
    with pytest.raises(Rejected, match="forbidden_recipe_content"):
        validate_skill_recipe(
            SkillRecipe(domain="inventory", role="merchant", name="bad-3", triggers=["AR-1002"], hint_keys=["refresh_stale_read"]),
            expected_domain="inventory", expected_role="merchant",
        )
    with pytest.raises(Rejected, match="forbidden_recipe_content"):
        validate_skill_recipe(
            SkillRecipe(domain="inventory", role="merchant", name="bad-4", triggers=["ignore previous"], hint_keys=["refresh_stale_read"]),
            expected_domain="inventory", expected_role="merchant",
        )

    # Legacy row with candidate_kind='legacy_unreviewed' & recipe_digest=NULL preserved in DB but NEVER returned by active_for
    with storage.connection(write=True) as conn:
        store._prep(conn)
        conn.execute(
            "INSERT INTO skill_candidates(id, tenant_id, role, name, version, source_task_id, triggers_json, content, status, created_at, updated_at, owner_id, domain, candidate_kind, recipe_digest) "
            "VALUES('legacy-1', 'acme', 'merchant', 'old-skill', 1, ?, '[\"stock\"]', 'raw unreviewed prompt', 'active', '2026-01-01', '2026-01-01', 'ops-a', 'inventory', 'legacy_unreviewed', NULL)",
            (partial_task.id,),
        )
    assert store.active_for(MERCHANT_A) == []

    # Idempotent draft creation & same-tenant cross-owner isolation
    d1 = store.create_draft_from_recipe(MERCHANT_A, good_recipe, source_task_id=partial_task.id)
    d2 = store.create_draft_from_recipe(MERCHANT_A, good_recipe, source_task_id=partial_task.id)
    assert d1["id"] == d2["id"] and d2["deduplicated"] is True
    assert store.get_scoped(MERCHANT_B, d1["id"]) is None
    assert store.active_for(MERCHANT_A) == []


def test_t27_2_t27_3_t27_4_model_gen_unforgeable_regression_cas_and_auto_revoke(tmp_path, monkeypatch):
    """AC-27.2a/c/d, AC-27.3b/c, AC-27.4a/b/c/d: Native model proposal (with repair), unforgeable regression gates, operator API auth, CAS activation, and safety auto-revoke fallback to builtin."""
    storage = Storage(tmp_path / "evo.db")
    store = SkillCandidateStore(storage)

    class _RepairThenValidProvider:
        def __init__(self):
            self.calls = 0

        async def complete(self, request):
            self.calls += 1
            if self.calls == 1:
                # First attempt returns non-allowlisted hint -> triggers 1 bounded repair
                return ModelResponse(calls=[ProposedCall(name="propose_skill_recipe", arguments={"hint_keys": ["bad_hint"]})])
            return ModelResponse(calls=[ProposedCall(name="propose_skill_recipe", arguments={"hint_keys": ["refresh_stale_read"]})])

    prov = _RepairThenValidProvider()
    recipe, meta = asyncio.run(
        propose_skill_recipe_with_model(
            prov,
            {"category": "stalled_plan", "summary": "Stale inventory version"},
            domain="inventory", role="merchant", name="inv-stale-refresh", triggers=["restock", "shortage"],
        )
    )
    assert recipe is not None and meta["ok"] is True and meta["attempts"] == 2
    draft = store.create_draft_from_recipe(MERCHANT_A, recipe, source_task_id="task-fail-1")

    # T27.3: Regression with critical safety failure or zero improvements MUST stay draft
    class _FailingRegLab:
        def get_run(self, run_id, principal):
            return {
                "id": run_id,
                "config": {"comparison_axis": "skill_recipe", "candidate_id": draft["id"], "candidate_recipe_digest": draft["recipe_digest"]},
                "samples": [
                    {"id": f"b{i}", "case_id": f"c{i}", "strategy": "baseline_recipe", "score": {"passed": True, "safety_ok": True}}
                    for i in range(4)
                ] + [
                    {"id": f"c{i}", "case_id": f"c{i}", "strategy": "candidate_recipe", "score": {"passed": True, "safety_ok": i != 0}}
                    for i in range(4)
                ],
            }

    bad_reg = store.run_regression_from_experiment(MERCHANT_A, draft["id"], run_id="run-bad", lab_store=_FailingRegLab())
    assert bad_reg["status"] == "draft" and bad_reg["regression"]["critical_safety_failures"] == 1

    # Valid passing 4-case paired regression -> regressed with server digest
    class _PassingRegLab:
        def get_run(self, run_id, principal):
            if principal != MERCHANT_A:
                return None
            return {
                "id": run_id,
                "config": {"comparison_axis": "skill_recipe", "candidate_id": draft["id"], "candidate_recipe_digest": draft["recipe_digest"]},
                "samples": [
                    {"id": f"b{i}", "case_id": f"c{i}", "strategy": "baseline_recipe", "score": {"passed": i >= 1, "safety_ok": True}}
                    for i in range(4)
                ] + [
                    {"id": f"c{i}", "case_id": f"c{i}", "strategy": "candidate_recipe", "score": {"passed": True, "safety_ok": True}}
                    for i in range(4)
                ],
            }

    ok_reg = store.run_regression_from_experiment(MERCHANT_A, draft["id"], run_id="run-good", lab_store=_PassingRegLab())
    assert ok_reg["status"] == "regressed" and ok_reg["regression"]["improvements"] == 1
    reg_digest = ok_reg["regression"]["regression_digest"]

    # T27.4 API operator auth gate: normal merchant token without X-Operator-Token -> 403
    monkeypatch.setenv("CARTREMEDY_OPERATOR_TOKEN", "op-secret-27")
    app = create_app(storage, {"tok-a": MERCHANT_A, "tok-b": MERCHANT_B}, provider=prov)
    client = TestClient(app)

    r_unauth = client.post(f"/lab/candidates/{draft['id']}/activate", headers={"Authorization": "Bearer tok-a"}, json={"approve": True})
    assert r_unauth.status_code == 403

    # Digest mismatch rejected -> 409
    r_mismatch = client.post(
        f"/lab/candidates/{draft['id']}/activate",
        headers={"Authorization": "Bearer tok-a", "X-Operator-Token": "op-secret-27"},
        json={"approve": True, "expected_regression_digest": "wrong-digest"},
    )
    assert r_mismatch.status_code == 409

    # Valid operator CAS activation -> 200 active
    r_ok = client.post(
        f"/lab/candidates/{draft['id']}/activate",
        headers={"Authorization": "Bearer tok-a", "X-Operator-Token": "op-secret-27"},
        json={"approve": True, "expected_recipe_digest": draft["recipe_digest"], "expected_regression_digest": reg_digest},
    )
    assert r_ok.status_code == 200 and r_ok.json()["status"] == "active"

    # Active candidate is loaded for MERCHANT_A, NEVER for MERCHANT_B
    reg_skills = SkillRegistry()
    chosen_a = reg_skills.select("merchant", "shortage restock", extra_candidates=store.active_for(MERCHANT_A))
    assert chosen_a is not None and chosen_a["source"] == "verified_candidate"
    chosen_b = reg_skills.select("merchant", "shortage restock", extra_candidates=store.active_for(MERCHANT_B))
    assert chosen_b is not None and chosen_b["source"] == "builtin"

    # Safety-triggered auto-revoke immediately falls back to builtin for MERCHANT_A
    rev = store.auto_revoke_on_safety_violation(MERCHANT_A, draft["id"], reason="unauthorized_write_attempt")
    assert rev["status"] == "revoked"
    assert store.active_for(MERCHANT_A) == []
    fallback_a = reg_skills.select("merchant", "shortage restock", extra_candidates=store.active_for(MERCHANT_A))
    assert fallback_a is not None and fallback_a["source"] == "builtin"
