import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from cartremedy.governance import Controller, Rejected, ToolDef, ToolRegistry
from cartremedy.runtime.loop import ToolCall
from cartremedy.runtime.state import Principal
from cartremedy.storage import Storage


OPERATOR = Principal(actor_id="alice", role="merchant", tenant_id="acme")
OTHER = Principal(actor_id="bob", role="merchant", tenant_id="acme")


@pytest.fixture
def setup(tmp_path):
    store = Storage(tmp_path / "state.db")
    with store.connection(write=True) as conn:
        conn.execute("CREATE TABLE sample (id TEXT PRIMARY KEY, quantity INTEGER, revision INTEGER)")
        conn.execute("INSERT INTO sample VALUES ('item', 2, 1)")
    session = store.create_session(OPERATOR)
    task = store.create_task(session.id, OPERATOR)
    registry = ToolRegistry()

    def read(conn, principal, args):
        return {"quantity": conn.execute("SELECT quantity FROM sample").fetchone()[0]}

    def version(conn, principal, args):
        return {"item": conn.execute("SELECT revision FROM sample").fetchone()[0]}

    def apply(conn, principal, args):
        conn.execute("UPDATE sample SET quantity = ?, revision = revision + 1", (args["quantity"],))
        return read(conn, principal, args)

    schema = {"type": "object", "properties": {"quantity": {"type": "integer", "minimum": 0}},
              "required": ["quantity"], "additionalProperties": False}
    registry.add(ToolDef("inventory", "Read inventory", {"type": "object", "additionalProperties": False},
                         frozenset({"merchant"}), read))
    registry.add(ToolDef("restock", "Set quantity", schema, frozenset({"merchant"}), apply, version=version))
    return store, task, Controller(store, registry, OPERATOR, task.id)


def call(controller, task, name, arguments, call_id="one", *, ready=True):
    task = controller.storage.get_task(task.id, controller.principal) or task
    result = asyncio.run(controller.invoke(
        ToolCall(call_id=call_id, name=name, arguments=arguments, task_id=task.id, revision=task.revision)
    ))
    if ready and result["status"] == "waiting_approval":
        controller.storage.checkpoint(task.model_copy(update={"status": "waiting_approval",
                                                              "pending_approval": result["proposal_id"]}),
                                      controller.principal, f"ready-{call_id}", "proposal_ready")
    return result


def test_validation_and_no_model_approval(setup):
    store, task, controller = setup
    assert call(controller, task, "missing", {})["status"] == "unknown_tool"
    assert call(controller, task, "approve", {})["status"] == "unknown_tool"
    assert call(controller, task, "restock", {"quantity": 3, "operator": "root"})["status"] == "invalid_schema"
    assert call(controller, task, "inventory", {})["data"] == {"quantity": 2}
    assert asyncio.run(Controller(store, controller.registry, OTHER, task.id).invoke(
        ToolCall(call_id="two", name="inventory", arguments={}, task_id=task.id, revision=0),
    ))["status"] == "denied"


def test_approval_is_scoped_bound_to_digest_and_idempotent_after_restart(setup):
    store, task, controller = setup
    staged = call(controller, task, "restock", {"quantity": 5})
    assert staged["status"] == "waiting_approval"
    assert call(controller, task, "inventory", {})["data"]["quantity"] == 2
    with pytest.raises(Rejected, match="not_found"):
        Controller(store, controller.registry, OTHER, task.id).decide(staged["proposal_id"], staged["digest"], True)
    with pytest.raises(Rejected, match="digest_mismatch"):
        controller.decide(staged["proposal_id"], "bad", True)
    receipt = controller.decide(staged["proposal_id"], staged["digest"], True)
    assert receipt["data"]["quantity"] == 5
    reopened = Controller(Storage(store.path), controller.registry, OPERATOR, task.id)
    assert reopened.decide(staged["proposal_id"], staged["digest"], True) == receipt
    assert call(controller, task, "restock", {"quantity": 6})["status"] == "idempotency_conflict"
    with store.connection() as conn:
        assert tuple(conn.execute("SELECT quantity, revision FROM sample").fetchone()) == (5, 2)


def test_prior_versions_rejection_and_expiry_prevent_apply(setup):
    store, task, controller = setup
    pending = call(controller, task, "restock", {"quantity": 5})
    with store.connection(write=True) as conn:
        conn.execute("UPDATE sample SET revision = 2")
    with pytest.raises(Rejected, match="stale_state"):
        controller.decide(pending["proposal_id"], pending["digest"], True)
    cancelled = call(controller, task, "restock", {"quantity": 6}, "cancel")
    assert controller.decide(cancelled["proposal_id"], cancelled["digest"], False)["status"] == "rejected"
    with pytest.raises(Rejected, match="rejected"):
        controller.decide(cancelled["proposal_id"], cancelled["digest"], True)
    now = datetime.now(UTC)
    limited = Controller(store, controller.registry, OPERATOR, task.id, clock=lambda: now, ttl_seconds=1)
    expired = call(limited, task, "restock", {"quantity": 7}, "expiry")
    now += timedelta(seconds=2)
    with pytest.raises(Rejected, match="expired"):
        limited.decide(expired["proposal_id"], expired["digest"], True)
    assert call(controller, task, "inventory", {})["data"]["quantity"] == 2


def test_proposal_staged_before_readiness_cannot_apply(setup):
    store, task, controller = setup
    staged = call(controller, task, "restock", {"quantity": 5}, ready=False)
    with pytest.raises(Rejected, match="proposal_not_ready"):
        controller.decide(staged["proposal_id"], staged["digest"], True)
    assert call(controller, task, "inventory", {})["data"]["quantity"] == 2


def test_read_only_batch_can_overlap_without_expanding_role_scope(setup):
    _, task, controller = setup

    async def check():
        entered = 0
        both = asyncio.Event()

        async def reader(conn, principal, arguments):
            nonlocal entered
            entered += 1
            if entered == 2:
                both.set()
            await asyncio.wait_for(both.wait(), 1)
            return {"actor": principal.actor_id}

        controller.registry.add(ToolDef("parallel", "Read fixture", {"type": "object"}, frozenset({"merchant"}),
                                        reader, parallel_read=True))
        calls = [ToolCall(call_id=key, name="parallel", arguments={}, task_id=task.id, revision=0)
                 for key in ("a", "b")]
        assert await controller.invoke_read_batch(calls) == [
            {"status": "ok", "data": {"actor": OPERATOR.actor_id}},
            {"status": "ok", "data": {"actor": OPERATOR.actor_id}},
        ]
        mixed = [calls[0], calls[1].model_copy(update={"name": "restock"})]
        assert await controller.invoke_read_batch(mixed) is None

    asyncio.run(check())


def test_large_tool_result_pages_are_readable_only_from_the_owning_task(setup):
    store, task, controller = setup
    store.append_event(task.id, OPERATOR, "large", "tool_result",
                       {"call_id": "retail-result", "data": {"items": "x" * 3000}})
    response = call(controller, task, "read_tool_page", {"ref": "retail-result", "offset": 0})
    assert response["status"] == "ok" and response["data"]["next_offset"] == 1000
    outsider = Controller(store, controller.registry, OTHER, task.id)
    assert call(outsider, task, "read_tool_page", {"ref": "retail-result", "offset": 0})["status"] == "denied"
