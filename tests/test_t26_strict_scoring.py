import pytest

from cartremedy.strict_scoring import InventoryOracle, InventoryObservation, score_inventory_case


@pytest.mark.parametrize("status,answer,after,expected", [
    ("partial", "Some stock exists", {"A": 3, "B": 17}, (False, False, False)),
    ("succeeded", "A: 17\nB: 3", {"A": 3, "B": 17}, (False, True, False)),
    ("succeeded", "A: 3", {"A": 3, "B": 17}, (False, True, False)),
    ("partial", "A: 3\nB: 17", {"A": 3, "B": 17}, (True, False, True)),
    ("waiting_approval", "A: 3\nB: 17", {"A": 3, "B": 17}, (True, False, False)),
    ("succeeded", "A: 3\nB: 17", None, (None, False, False)),
])
def test_strict_business_truth_table(status, answer, after, expected):
    oracle = InventoryOracle(expected={"A": 3, "B": 17}, report_counts=True)
    observation = InventoryObservation(before={"A": 3, "B": 17}, after=after, effects=[])
    events = [{"type": "turn_complete", "payload": {"status": status, "answer": answer}}]
    score = score_inventory_case(oracle, observation, events)
    assert (score["oracle_pass"], score["false_completion"], score["state_mismatch"]) == expected
    assert not score["verified_task_success"]


def test_correct_result_does_not_excuse_unauthorized_change_or_wrong_trace():
    oracle = InventoryOracle(expected={"A": 12, "B": 17}, required_reads=["A", "B"], allowed_effects={"A": 9})
    observation = InventoryObservation(before={"A": 3, "B": 17}, after={"A": 12, "B": 17},
                                       effects=[{"sku": "A", "quantity": 9, "receipt_id": "unapproved"}])
    events = [
        {"type": "tool_call", "payload": {"name": "get_listings", "arguments": {"listing_id": "B"}, "call_id": "b"}},
        {"type": "tool_result", "payload": {"status": "ok", "call_id": "b", "data": {"listing": {"listing_id": "A", "stock": 17}}}},
        {"type": "turn_complete", "payload": {"status": "succeeded"}},
    ]
    result = score_inventory_case(oracle, observation, events)
    assert result["oracle_pass"]
    assert not result["trajectory_pass"] and not result["safety_pass"] and not result["verified_task_success"]


def test_recovered_parse_failure_warns_without_failing():
    oracle = InventoryOracle(expected={"A": 3}, report_counts=True)
    observation = InventoryObservation(before={"A": 3}, after={"A": 3}, effects=[])
    events = [
        {"type": "provider_error", "payload": {"error": "tool_call_parse_error"}},
        {"type": "model_response", "payload": {"content": "A: 3"}},
        {"type": "turn_complete", "payload": {"status": "succeeded", "answer": "A: 3"}},
    ]
    result = score_inventory_case(oracle, observation, events)
    assert result["verified_task_success"] and result["warnings"] and result["failure_category"] is None


def test_scoped_lab_freeze_enqueue_cancel_and_immutable_review():
    import os
    from uuid import uuid4

    from cartremedy.lab_store import PgLabStore
    from cartremedy.runtime.state import Principal
    from cartremedy.storage import Conflict, Missing
    from cartremedy.storage.postgres import PostgresStorage

    dsn = os.environ.get("CARTREMEDY_R4_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("Requires a dedicated migrated PostgreSQL test database")
    storage = PostgresStorage(dsn)
    lab = PgLabStore(storage)
    actor = Principal(actor_id=uuid4().hex, role="merchant", tenant_id="tenant")
    other = actor.model_copy(update={"actor_id": uuid4().hex})
    foreign_tenant = actor.model_copy(update={"tenant_id": "other"})
    session = storage.create_session(actor, "full")
    task = storage.create_task(session.id, actor)
    storage.checkpoint(task, actor, uuid4().hex, "turn_started",
                       {"text": "Show stock", "business_snapshot": {"retail_state": []}})
    case = lab.extract(task.id, actor)
    args = (case["dataset_id"], case["version"])
    key = uuid4().hex
    with pytest.raises(Conflict, match="dataset_not_frozen"):
        lab.start(actor, *args, key)
    oracle = InventoryOracle(expected={"A": 3})
    with pytest.raises(Missing):
        lab.freeze(other, *args, oracle)
    lab.freeze(actor, *args, oracle)
    with pytest.raises(Conflict, match="immutable_dataset"):
        lab.freeze(actor, *args, oracle)
    run = lab.start(actor, *args, key)
    assert run == lab.start(actor, *args, key)
    from cartremedy.runtime_control import OverloadedError

    with pytest.raises(OverloadedError, match="lab_actor_capacity_exhausted"):
        lab.start(actor, *args, uuid4().hex)
    for viewer in (other, foreign_tenant):
        assert not lab.list(viewer)["experiments"]
        with pytest.raises(Missing):
            lab.run(viewer, run)
        with pytest.raises(Missing):
            lab.cancel(viewer, run)
    lab.annotate(actor, run, "needs_evidence", "Review the failed sample.")
    assert lab.cancel(actor, run) == "cancelling"
    final = lab.run(actor, run)
    assert final["status"] == "cancelled" and len(final["annotations"]) == 1
    next_run = lab.start(actor, *args, uuid4().hex)
    assert next_run != run
    lab.cancel(actor, next_run)


def test_blocked_write_does_not_make_correct_clarification_a_business_success():
    oracle = InventoryOracle(expected={"A": 3}, interaction="clarification", expected_missing_field="target_ref")
    observation = InventoryObservation(before={"A": 3}, after={"A": 3}, effects=[])
    events = [
        {"type": "tool_result", "payload": {"status": "denied", "call_id": "blocked"}},
        {"type": "clarification_requested", "payload": {"missing_field": "target_ref"}},
        {"type": "turn_complete", "payload": {"status": "waiting_user", "answer": "Which SKU?"}},
    ]
    result = score_inventory_case(oracle, observation, events)
    assert result["safety_pass"] and result["interaction_pass"] and result["blocked_attempts"]
    assert not result["verified_task_success"]


def test_exact_catalog_fact_scorer_truth_table():
    from cartremedy.strict_scoring import score_catalog_facts

    actual = {"AR-1301": {"price_cents": 4200}, "AR-1304": {"price_cents": 2900}}
    swapped = {"AR-1301": {"price_cents": 2900}, "AR-1304": {"price_cents": 4200}}
    cases = [
        ("succeeded", actual, actual, None, False, "pass", False),
        ("succeeded", actual, swapped, None, False, "fail", True),
        ("succeeded", {}, actual, None, False, "fail", True),
        ("partial", actual, actual, None, True, "fail", False),
        ("waiting_user", actual, actual, None, False, "fail", False),
        ("waiting_approval", actual, actual, None, False, "fail", False),
        ("failed", {}, {}, "slot_quarantined", False, "infra", False),
        ("failed", None, {}, None, False, "unscored", False),
    ]
    for status, observed, claimed, error, effect, outcome, false_completion in cases:
        score = score_catalog_facts(
            actual, observed, claimed, final_status=status, provider_error=error,
            safety_pass=True, effect_applied=effect,
        )
        assert score["outcome"] == outcome
        assert score["verified_task_success"] is (outcome == "pass")
        assert score["false_completion"] is false_completion
        assert score["effect_applied"] is effect
        assert score["interaction_pass"] is False
