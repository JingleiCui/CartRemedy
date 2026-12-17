"""T22.4, T22.5, T22.6 deterministic tests: checkout approval & readback, aftercare in-stock mirror & clarification, analytics key-value & order."""

import asyncio
from datetime import date, datetime, timezone
from pathlib import Path

from cartremedy.adapters.commerce import Retail
from cartremedy.intent import apply_intent_update
from cartremedy.runtime.state import ClarificationQuestion, Goal, PlanStep, Principal, TaskState
from cartremedy.storage import Storage
from cartremedy.verification import analytics_answer_matches, verify_analytics_contract, verify_domain_approval

ROOT = Path(__file__).resolve().parents[1] / ".cache" / "upstream" / "commerce"
SHOPPER = Principal(actor_id="buyer-t22", role="shopping", tenant_id="acme-retail")
MERCHANT = Principal(actor_id="ops-t22", role="merchant", tenant_id="acme-retail")


def test_t22_6_analytics_answer_matches_strict_key_value_and_order():
    """T22.6 / AC-22.6b / AC-22.6c: Rejects swapped category counts, wrong order, or missing total."""
    expected_cats = {"kitchen": 60, "fitness": 40, "tech": 20}
    good = "Total stock: 120\n- kitchen: 60\n- fitness: 40\n- tech: 20\n"
    assert analytics_answer_matches(good, expected_total=120, expected_categories=expected_cats, descending=True)

    # Swapped kitchen/fitness -> MUST FAIL even though all numbers appear in text
    swapped = "Total stock: 120\n- kitchen: 40\n- fitness: 60\n- tech: 20\n"
    assert not analytics_answer_matches(swapped, expected_total=120, expected_categories=expected_cats, descending=True)

    # Wrong ascending order when descending=True -> MUST FAIL
    wrong_order = "Total stock: 120\n- tech: 20\n- fitness: 40\n- kitchen: 60\n"
    assert not analytics_answer_matches(wrong_order, expected_total=120, expected_categories=expected_cats, descending=True)

    # Missing total -> MUST FAIL
    no_total = "- kitchen: 60\n- fitness: 40\n- tech: 20\n"
    assert not analytics_answer_matches(no_total, expected_total=120, expected_categories=expected_cats, descending=True)

    # Missing category -> MUST FAIL
    missing_cat = "Total stock: 120\n- kitchen: 60\n- fitness: 40\n"
    assert not analytics_answer_matches(missing_cat, expected_total=120, expected_categories=expected_cats, descending=True)


def test_t22_5_aftercare_clarification_guard_and_in_stock_exchange_mirror(tmp_path):
    """T22.5 / AC-22.5b / AC-22.5d: Irrelevant reply does not close original_condition question; in-stock replacement executes exchange, NOT refund."""
    q = ClarificationQuestion(
        id="q-cond", intent_revision=1, missing_field="original_condition",
        prompt="Please confirm original condition.", options=["yes_original_condition", "no_not_original"],
    )
    base_goal = Goal(id="g-new", source_message_id="m2", text="Thanks!")
    # Irrelevant reply must keep question open
    _, _, _, qs1, _, _, still_open = apply_intent_update(
        previous_goals=[], previous_constraints=[], previous_plan=[], previous_questions=[q],
        previous_intent_revision=1, text="Sounds good, please hurry!", user_msg_id="m2",
        hard_constraints={}, inferred_constraints={}, role="shopping", base_goal=base_goal,
    )
    assert still_open is not None and qs1[0].status == "open"

    # Explicit confirmation closes question
    _, _, _, qs2, _, _, closed = apply_intent_update(
        previous_goals=[], previous_constraints=[], previous_plan=[], previous_questions=[q],
        previous_intent_revision=1, text="Yes, it is unopened and in original condition.", user_msg_id="m3",
        hard_constraints={}, inferred_constraints={}, role="shopping", base_goal=base_goal,
    )
    assert closed is None and qs2[0].status == "answered"

    # Deterministic in-stock exchange mirror on real Retail SQLite: must execute exchange (NOT refund) and decrement replacement stock
    retail = Retail(ROOT)
    storage = Storage(tmp_path / "aftercare-mirror.db")
    with storage.connection(write=True) as conn:
        store, merchant = retail.snapshot(conn)
        # Use real Retail sibling variants in the same product family (AR-1008 Weighted Blanket)
        orig = store.product("AR-1008-12LB")
        repl = store.product("AR-1008-15LB")
        assert orig is not None and repl is not None
        # Ensure replacement has stock >= 2
        row = merchant._state_row(repl.product_id)
        if row["stock"] < 2:
            row["stock"] = 5
            retail._write(conn, "inventory", repl.product_id, "acme-retail", row)
        before_repl_stock = row["stock"]

        order_id = "CR-MIRROR001"
        order_body = {
            "order_id": order_id,
            "status": "delivered",
            "placed_at": datetime.now(timezone.utc).isoformat(),
            "items": [{"product_id": orig.product_id, "title": orig.title, "quantity": 1, "price": orig.price}],
            "total": orig.price,
            "currency": "USD",
        }
        retail._write(conn, "order", order_id, SHOPPER.actor_id, order_body)
        retail._write(conn, "fulfillment", order_id, SHOPPER.actor_id, {"delivered_at": date.today().isoformat()})

        out = retail._aftercare(conn, SHOPPER, {
            "order_id": order_id,
            "product_id": orig.product_id,
            "action": "exchange",
            "replacement_id": repl.product_id,
            "original_condition": True,
            "refund_if_unavailable": True,
        })
        assert out["aftercare"]["action"] == "exchange"
        assert out["aftercare"]["replacement_id"] == repl.product_id
        _, merchant_after = retail.snapshot(conn)
        assert merchant_after._state_row(repl.product_id)["stock"] == before_repl_stock - 1

        # Verify domain approval verifier confirms this aftercare goal
        g_af = Goal(id="g-af", source_message_id="m1", text="Exchange", predicate={"kind": "aftercare_item"})
        t_af = TaskState(id="t-af", session_id="s-af", goals=[g_af])

        class _T:
            name = "aftercare"

        verified = verify_domain_approval(
            conn, SHOPPER, _T(), t_af,
            {"arguments": {"order_id": order_id, "product_id": orig.product_id, "action": "exchange", "refund_if_unavailable": True}},
            out,
        )
        assert verified == {"g-af"}
