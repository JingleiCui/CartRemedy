import asyncio
from pathlib import Path

import pytest

from cartremedy.adapters.commerce import Retail
from cartremedy.governance import Controller
from cartremedy.runtime.loop import ToolCall
from cartremedy.runtime.state import Principal
from cartremedy.storage import Storage


ROOT = Path(".cache/upstream/commerce")
OPERATOR = Principal(actor_id="operator", role="merchant", tenant_id="acme-retail")
pytestmark = pytest.mark.skipif(not ROOT.exists(), reason="run probes/retail.sh to prepare pinned Retail")


def invoke(controller, task, name, arguments, call_id="one"):
    return asyncio.run(controller.invoke(
        ToolCall(call_id=call_id, name=name, arguments=arguments, task_id=task.id, revision=task.revision)
    ))


def test_merchant_stage_and_approve_update_shared_stock(tmp_path):
    storage = Storage(tmp_path / "state.db")
    retail = Retail(ROOT)
    account = storage.create_session(OPERATOR)
    task = storage.create_task(account.id, OPERATOR)
    control = Controller(storage, retail.registry(), OPERATOR, task.id)
    staged = invoke(control, task, "manage_inventory", {"items": [
        {"listing_id": "AR-1002", "action": "restock", "quantity": 8},
        {"listing_id": "missing", "action": "restock", "quantity": 8},
    ]})
    assert staged["status"] == "waiting_approval"
    assert staged["proposal"]["preview"]["items"][1]["status"] == "rejected"
    with storage.connection() as conn:
        assert not retail.product(conn, "AR-1002")["in_stock"]
    storage.checkpoint(task.model_copy(update={"status": "waiting_approval", "pending_approval": staged["proposal_id"]}),
                       OPERATOR, "host-ready", "proposal_ready")
    receipt = control.decide(staged["proposal_id"], staged["digest"], True)
    assert receipt["data"]["status"] == "partial"
    with storage.connection() as conn:
        assert retail.product(conn, "AR-1002")["in_stock"]
        _, merchant = retail.snapshot(conn)
        assert merchant._state_row("AR-1002")["stock"] == 8


def test_analysis_result_matches_upstream_readonly_view_and_denies_unknown_tables(tmp_path):
    storage = Storage(tmp_path / "state.db")
    retail = Retail(ROOT)
    account = storage.create_session(OPERATOR)
    task = storage.create_task(account.id, OPERATOR)
    control = Controller(storage, retail.registry(), OPERATOR, task.id)
    sql = "SELECT SUM(stock) AS total FROM listings WHERE category = 'camping'"
    output = invoke(control, task, "analyze_sales", {"sql": sql})
    assert output["status"] == "ok"
    with storage.connection() as conn:
        _, merchant = retail.snapshot(conn)
        analytics = merchant._analysis_connection()
        try:
            value = analytics.execute(sql).fetchone()[0]
        finally:
            analytics.close()
    assert output["data"]["rows"] == [[value]]
    assert output["data"]["ui"]["payload"]["rows"] == [[value]]
    assert invoke(control, task, "analyze_sales", {"sql": "SELECT name FROM sqlite_master"})["status"] == "sql_denied"


def test_overlapping_stock_changes_do_not_exceed_reviewed_preview(tmp_path):
    storage = Storage(tmp_path / "state.db")
    retail = Retail(ROOT)
    account = storage.create_session(OPERATOR)
    task = storage.create_task(account.id, OPERATOR)
    control = Controller(storage, retail.registry(), OPERATOR, task.id)
    items = [{"listing_id": "AR-1002", "action": "restock", "quantity": 3}] * 2
    result = asyncio.run(control.invoke(
        ToolCall(call_id="overlap", name="manage_inventory", arguments={"items": items},
                 task_id=task.id, revision=task.revision), publish_for_host=True,
    ))
    preview = result["proposal"]["preview"]["items"]
    assert preview[1] == {"status": "rejected", "reason": "overlapping listing in batch"}
    receipt = control.decide(result["proposal_id"], result["digest"], True)
    assert receipt["data"]["status"] == "partial"
    with storage.connection() as conn:
        _, merchant = retail.snapshot(conn)
        assert merchant._state_row("AR-1002")["stock"] == 3


def test_active_approved_promotion_changes_the_shared_cart_quote(tmp_path):
    from datetime import date, timedelta

    storage = Storage(tmp_path / "state.db")
    retail = Retail(ROOT)
    merchant_session = storage.create_session(OPERATOR)
    task = storage.create_task(merchant_session.id, OPERATOR)
    controller = Controller(storage, retail.registry(), OPERATOR, task.id)
    shopper = Principal(actor_id="demo-user", role="shopping", tenant_id="acme-retail")
    with storage.connection(write=True) as conn:
        retail.update_cart(conn, shopper, "AR-1301", 1)
    today = date.today()
    result = asyncio.run(controller.invoke(
        ToolCall(call_id="promotion", name="manage_promotion",
                 arguments={"items": [{"listing_ids": ["AR-1301"], "name": "Winter",
                                        "discount_pct": 5, "starts": today.isoformat(),
                                        "ends": (today + timedelta(days=3)).isoformat()}]},
                 task_id=task.id, revision=task.revision), publish_for_host=True,
    ))
    assert result["status"] == "waiting_approval"
    with storage.connection() as conn:
        assert retail.cart(conn, shopper)["subtotal_cents"] == 4200
    assert controller.decide(result["proposal_id"], result["digest"], True)["status"] == "applied"
    with storage.connection() as conn:
        assert retail.cart(conn, shopper)["subtotal_cents"] == 3990
        assert retail._checkout_quote(conn, shopper, 7000)["total_cents"] == 4589
