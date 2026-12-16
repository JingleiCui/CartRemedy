from pathlib import Path

import pytest

from cartremedy.adapters.commerce import Retail
from cartremedy.events import RetailEvents
from cartremedy.runtime.state import Principal
from cartremedy.storage import Storage


ROOT = Path(".cache/upstream/commerce")
A = Principal(actor_id="demo-user", role="shopping", tenant_id="acme-retail")
B = Principal(actor_id="demo-user-2", role="shopping", tenant_id="acme-retail")
M = Principal(actor_id="operator", role="merchant", tenant_id="acme-retail")
pytestmark = pytest.mark.skipif(not ROOT.exists(), reason="run probes/retail.sh to prepare pinned Retail")


def test_notification_is_owned_cancelable_and_idempotent(tmp_path):
    storage = Storage(tmp_path / "events.db")
    retail = Retail(ROOT)
    events = RetailEvents(storage, retail)
    subscription = events.subscribe(A, "AR-1002", "stock", None)
    assert events.subscriptions(B) == []
    with storage.connection(write=True) as conn:
        store, merchant = retail.snapshot(conn)
        retail._stock_change(conn, store, merchant, "AR-1002", 5)
        event_id = events.publish(conn, "product_changed", "AR-1002")
        assert events.publish(conn, "product_changed", "AR-1002", event_id=event_id) == event_id
    assert events.consume() == 1
    assert events.consume() == 0
    assert events.notifications(A)[0]["product_id"] == "AR-1002"
    assert events.notifications(B) == []
    assert events.cancel(A, subscription)
    with storage.connection(write=True) as conn:
        events.publish(conn, "product_changed", "AR-1002")
    assert RetailEvents(Storage(storage.path), retail).consume() == 0


def test_incident_reads_current_impacted_orders_without_modifying_them(tmp_path):
    events = RetailEvents(Storage(tmp_path / "events.db"), Retail(ROOT))
    incident_id = events.simulate_shortage(M, "AR-1501", 0)
    report = events.investigate(M, incident_id)
    affected = report["affected_orders"]
    assert any(order["order_id"] == "AR-77903" for order in affected)
    assert all(order["status"] in {"processing", "delayed"} for order in affected)
    assert report["stock"] == 0
    assert report["severity"] == "inventory_shortage"


def test_registered_incident_tool_is_merchant_scoped(tmp_path):
    import asyncio

    from cartremedy.governance import Controller
    from cartremedy.runtime.loop import ToolCall

    storage = Storage(tmp_path / "incident-tool.db")
    retail = Retail(ROOT)
    events = RetailEvents(storage, retail)
    event_id = events.simulate_shortage(M, "AR-1501", 0)
    registry = retail.registry()
    for actor, arguments in ((M, {}), (M, {"incident_id": "latest"}), (A, {})):
        session = storage.create_session(actor, "full")
        task = storage.create_task(session.id, actor)
        call = ToolCall(call_id="event", name="investigate_incident", arguments=arguments,
                        task_id=task.id, revision=task.revision)
        response = asyncio.run(Controller(storage, registry, actor, task.id).invoke(call))
        if actor == M:
            assert response["data"]["id"] == event_id
            assert {row["order_id"] for row in response["data"]["affected_orders"]} == {"AR-77903"}
        else:
            assert response["status"] == "denied"
