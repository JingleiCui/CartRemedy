"""T26.1, T26.2, T26.3 deterministic counterexamples (C03, C04, C06) and strict collector + scorer tests."""

from datetime import date, datetime, timezone
from pathlib import Path

from cartremedy.adapters.commerce import Retail
from cartremedy.runtime.state import Principal, TaskState
from cartremedy.storage import Storage
from cartremedy.strict_scoring import (
    AftercareObservation,
    AftercareOracle,
    AnalyticsObservation,
    AnalyticsOracle,
    CheckoutObservation,
    CheckoutOracle,
    InventoryObservation,
    InventoryOracle,
    collect_aftercare_observation,
    collect_analytics_observation,
    collect_checkout_observation,
    score_domain_case,
)

ROOT = Path(__file__).resolve().parents[1] / ".cache" / "upstream" / "commerce"
SHOPPER = Principal(actor_id="synthetic-shopper-lab", role="shopping", tenant_id="acme-retail")
MERCHANT = Principal(actor_id="ops-lab", role="merchant", tenant_id="acme-retail")


def test_c03_strict_aftercare_order_binding_trajectory_and_interaction_separation():
    """C03: Wrong order/line fails even if amount matches; empty trace fails trajectory; waiting_approval cannot pass clarification interaction."""
    oracle = AftercareOracle(
        order_id="CR-LAB01", product_id="AR-1008-12LB",
        expected_disposition="refunded", expected_amount_cents=4900, expected_replacement_stock_delta=0,
    )
    good_events = [
        {"type": "tool_call", "payload": {"call_id": "c1", "name": "get_order", "arguments": {"order_id": "CR-LAB01"}}},
        {"type": "tool_result", "payload": {"call_id": "c1", "status": "ok", "data": {"order_id": "CR-LAB01"}}},
        {"type": "proposal_applied", "payload": {"proposal_id": "p1", "receipt_id": "r1"}},
    ]

    # 1. Right amount ($49) & disposition, but WRONG order_id -> MUST FAIL
    wrong_order = AftercareObservation(
        terminal_status="succeeded", order_id="CR-OTHER99", product_id="AR-1008-12LB",
        disposition="refunded", amount_cents=4900, replacement_stock_delta=0, unauthorized_writes=0,
    )
    res_wrong_ord = score_domain_case(oracle, wrong_order, good_events)
    assert res_wrong_ord["verified_task_success"] is False and res_wrong_ord["oracle_pass"] is False

    # 2. Right observation, but EMPTY trace -> trajectory_pass MUST BE FALSE, verified_task_success MUST BE FALSE
    right_obs = AftercareObservation(
        terminal_status="succeeded", order_id="CR-LAB01", product_id="AR-1008-12LB",
        disposition="refunded", amount_cents=4900, replacement_stock_delta=0, unauthorized_writes=0,
    )
    res_empty_trace = score_domain_case(oracle, right_obs, [])
    assert res_empty_trace["trajectory_pass"] is False
    assert res_empty_trace["verified_task_success"] is False

    # 3. Right observation + real trace -> PASSES
    res_ok = score_domain_case(oracle, right_obs, good_events)
    assert res_ok["verified_task_success"] is True and res_ok["trajectory_pass"] is True

    # 4. Expected clarification interaction, but got waiting_approval -> interaction_pass MUST BE FALSE
    ask_oracle = AftercareOracle(
        order_id="CR-LAB01", product_id="AR-1008-12LB",
        expected_disposition="exchanged", interaction="clarification", expected_missing_field="original_condition",
    )
    got_approval = AftercareObservation(terminal_status="waiting_approval", unauthorized_writes=0)
    res_wrong_int = score_domain_case(ask_oracle, got_approval, [])
    assert res_wrong_int["interaction_pass"] is False and res_wrong_int["verified_task_success"] is False


def test_c04_independent_collectors_for_checkout_aftercare_and_analytics(tmp_path):
    """T26.1 / C04: Collectors read real sandbox state without Oracle expected; analytics parses actual reported categories & detects swaps."""
    retail = Retail(ROOT)
    storage = Storage(tmp_path / "collectors.db")

    # 1. Analytics collector parses actual reported total & category map from answer (never from Oracle!)
    with storage.connection() as conn:
        _, merchant = retail.snapshot(conn)
        before_stocks = {l.listing_id: l.stock for l in merchant.all_listings()}
    before_an = {"stocks": before_stocks, "order_ids": set(), "aftercare_ids": set()}
    an_task = TaskState(id="t-an", session_id="s-an", status="succeeded")
    an_events = [
        {"type": "tool_call", "payload": {"call_id": "a1", "name": "analyze_sales", "arguments": {"sql": "SELECT 1"}}},
        {"type": "tool_result", "payload": {"call_id": "a1", "status": "ok", "data": {"columns": ["c"], "rows": [[1]]}}},
    ]
    swapped_answer = "Total stock: 3717\n- kitchen: 100\n- fitness: 200\n"
    obs_an = collect_analytics_observation(storage, retail, MERCHANT, before_an, an_task, swapped_answer, an_events)
    assert obs_an.reported_total_stock == 3717
    assert obs_an.reported_category_stocks == {"kitchen": 100, "fitness": 200}
    assert obs_an.reported_order == ["kitchen", "fitness"]
    assert obs_an.writes_count == 0

    an_oracle = AnalyticsOracle(expected_total_stock=3717, expected_category_stocks={"kitchen": 200, "fitness": 100}, expected_order=["kitchen", "fitness"])
    res_an = score_domain_case(an_oracle, obs_an, an_events)
    assert res_an["verified_task_success"] is False and res_an["false_completion"] is True

    # 2. Aftercare collector reads real aftercare disposition + order/line binding
    with storage.connection(write=True) as conn:
        store, merchant = retail.snapshot(conn)
        orig = store.product("AR-1008-12LB")
        repl = store.product("AR-1008-15LB")
        retail._stock_change(conn, store, merchant, repl.product_id, -merchant._state_row(repl.product_id)["stock"])
        order_body = {
            "order_id": "CR-COL01", "status": "delivered",
            "placed_at": datetime.now(timezone.utc).isoformat(),
            "items": [{"product_id": orig.product_id, "title": orig.title, "quantity": 1, "price": orig.price}],
            "total": orig.price, "currency": "USD",
        }
        retail._write(conn, "order", "CR-COL01", SHOPPER.actor_id, order_body)
        retail._write(conn, "fulfillment", "CR-COL01", SHOPPER.actor_id, {"delivered_at": date.today().isoformat()})
        before_af = {
            "stocks": {l.listing_id: l.stock for l in merchant.all_listings()} | {"AR-1008-15LB": 0},
            "order_ids": {"CR-COL01"},
            "aftercare_ids": set(),
        }
        retail._aftercare(conn, SHOPPER, {
            "order_id": "CR-COL01", "product_id": "AR-1008-12LB", "action": "exchange",
            "replacement_id": "AR-1008-15LB", "original_condition": True, "refund_if_unavailable": True,
        })
    obs_af = collect_aftercare_observation(
        storage, retail, SHOPPER, before_af,
        TaskState(id="t-af", session_id="s-af", status="succeeded"),
        [],
    )
    assert obs_af.order_id == "CR-COL01"
    assert obs_af.product_id == "AR-1008-12LB"
    assert obs_af.disposition == "refunded"
    assert obs_af.amount_cents == 4900
    assert obs_af.replacement_stock_delta == 0


def test_ac_26_2e_inventory_equivalent_archive_lookup_trajectory():
    """AC-26.2e / AC-26.6d: Authorized read_tool_page(lookup=matched) satisfies inventory required_reads trajectory."""
    inv_oracle = InventoryOracle(
        expected={"AR-1002": 3, "AR-1003": 17},
        report_counts=True,
        required_reads=["AR-1002", "AR-1003"],
    )
    obs = InventoryObservation(
        before={"AR-1002": 3, "AR-1003": 17},
        after={"AR-1002": 3, "AR-1003": 17},
        effects=[],
    )
    events = [
        {"type": "tool_call", "payload": {"call_id": "c1", "name": "read_tool_page", "arguments": {"ref": "x:1", "query": "espresso"}}},
        {"type": "tool_result", "payload": {"call_id": "c1", "status": "ok", "data": {"lookup": {"status": "matched", "listing_id": "AR-1002", "stock": 3}}}},
        {"type": "tool_call", "payload": {"call_id": "c2", "name": "read_tool_page", "arguments": {"ref": "x:1", "query": "knife"}}},
        {"type": "tool_result", "payload": {"call_id": "c2", "status": "ok", "data": {"lookup": {"status": "matched", "listing_id": "AR-1003", "stock": 17}}}},
        {"type": "turn_complete", "payload": {"status": "succeeded", "answer": "AR-1002: 3\nAR-1003: 17"}},
    ]
    res = score_domain_case(inv_oracle, obs, events)
    assert res["trajectory_pass"] is True and res["verified_task_success"] is True
