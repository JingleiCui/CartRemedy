from datetime import UTC, datetime, timedelta

import pytest

from cartremedy.context import (
    Document, Evidence, Memory, PolicyIndex, assemble_context, merge_constraints,
)
from cartremedy.runtime.state import Constraint, Principal
from cartremedy.storage import Storage


A = Principal(actor_id="one", tenant_id="acme", role="shopping")
B = Principal(actor_id="two", tenant_id="acme", role="shopping")


def test_context_retains_rules_and_explicit_constraints_and_unifies_evidence():
    constraint = Constraint(id="budget", source_message_id="user-1", text="Never go above $50.")
    evidence = {"id": "returns", "text": "Return within 30 days."}
    history = [{"role": "user", "content": "x" * 100} for _ in range(50)]
    messages = assemble_context("Require approval.", [constraint], [evidence, evidence], history, limit_bytes=600)
    assert "Require approval." in messages[0]["content"]
    assert "Never go above $50." in messages[0]["content"]
    assert messages[0]["content"].count("Return within 30 days.") == 1
    assert len(messages) < len(history)


def test_implicit_conflict_requests_clarification_and_explicit_revision_replaces_one_goal():
    initial = [Constraint(id="budget", source_message_id="user-1", text="$50"),
               Constraint(id="color", source_message_id="user-1", text="blue")]
    incoming = Constraint(id="budget", source_message_id="user-2", text="$60", explicit=False)
    kept, conflicts = merge_constraints(initial, [incoming])
    assert kept == initial
    assert conflicts == ["budget"]
    updated, conflicts = merge_constraints(initial, [incoming.model_copy(update={"explicit": True})])
    assert conflicts == []
    assert [constraint.text for constraint in updated] == ["$60", "blue"]
    assert updated[0].revision == 1


def test_expired_or_wrong_owner_evidence_never_matches():
    now = datetime.now(UTC)
    evidence = Evidence(id="v1", owner=A, ref="stock:123", object_version=2,
                        observed_at=now, ttl_seconds=3, digest="opaque", source="business")
    assert evidence.usable(A, now, 2)
    assert not evidence.usable(A, now, 3)
    assert not evidence.usable(B, now, 2)
    assert not evidence.usable(A, now + timedelta(seconds=3), 2)


def test_memory_per_owner_explicit_and_deletable(tmp_path):
    memory = Memory(Storage(tmp_path / "state.db"))
    with pytest.raises(ValueError):
        memory.save(A, "color", "blue", source="assistant", confirmed=False)
    memory.save(A, "color", "blue", source="user", confirmed=True)
    assert memory.list(A) == {"color": "blue"}
    assert memory.list(B) == {}
    memory.delete(A, "color")
    assert memory.list(A) == {}


def test_retrieval_filters_permissions_before_fusing_ranks():
    docs = [
        Document(id="returns", version="v1", body="Return policy for shipped products.", roles={"shopping"}),
        Document(id="internal", version="v1", body="Return inventory analytics.", roles={"merchant"}),
        Document(id="warranty", version="v1", body="Warranty details.", roles={"shopping"}),
    ]
    index = PolicyIndex(docs, [[1, 0], [1, 0], [0, 1]])
    ranks = index.rank("return policy", [1, 0], "shopping")
    assert ranks["lexical"][0] == ranks["dense"][0] == ranks["hybrid"][0] == "returns"
    assert all("internal" not in ids for ids in ranks.values())


def test_text_budget_keeps_strict_bound_and_ignores_non_usd_currency():
    from cartremedy.context import text_budget

    assert text_budget("Find a webcam under $100.") == 9999
    assert text_budget("Budget is USD 249.90.") == 24990
    assert text_budget("My budget is €100.") is None
    assert text_budget("Not under $10 and at most $120.") == 12000
    assert text_budget("Recommend in-stock products under 15 dollars.") == 1499
