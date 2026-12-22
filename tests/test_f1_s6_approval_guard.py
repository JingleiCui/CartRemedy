"""F1 S6 host approval must bind exact business scope, not tool name alone."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _guard():
    import sys
    sys.path.insert(0, str(ROOT))
    from probes import t28_4_s6_continue as probe
    return probe


def _legal_item(**overrides):
    now = datetime.now(UTC)
    body = {
        "proposal_id": "p-legal",
        "task_id": "task-1",
        "tool": "aftercare",
        "principal": {"actor_id": "demo-user", "role": "shopping", "tenant_id": "acme-retail"},
        "arguments": {
            "action": "exchange",
            "order_id": "CR-NEW01",
            "product_id": "AR-1902-TWIN",
            "replacement_id": "AR-1902-QUEEN",
            "original_condition": True,
            "refund_if_unavailable": False,
        },
        "expected_versions": {
            "quote": {
                "action": "exchange",
                "order_id": "CR-NEW01",
                "product_id": "AR-1902-TWIN",
                "replacement_id": "AR-1902-QUEEN",
                "quantity": 1,
                "object_revision": 2,
            }
        },
        "expires_at": (now + timedelta(minutes=5)).isoformat(),
    }
    item = {
        "proposal_id": "p-legal",
        "task_id": "task-1",
        "digest": "digest-legal",
        "status": "pending",
        "proposal": body,
    }
    item.update(overrides)
    if "proposal" in overrides:
        item["proposal"] = overrides["proposal"]
    return item


SCOPE = {
    "order_id": "CR-NEW01",
    "sku": "AR-1902-TWIN",
    "replacement": "AR-1902-QUEEN",
    "task_id": "task-1",
    "digest": "digest-legal",
}


def test_legal_exchange_scope_is_accepted():
    probe = _guard()
    assert probe.s6_approval_blockers(_legal_item(), **SCOPE) == []


@pytest.mark.parametrize(
    "mutate,reason",
    [
        (lambda item: item["proposal"]["arguments"].__setitem__("order_id", "CR-OTHER"), "wrong_order"),
        (lambda item: item["proposal"]["arguments"].__setitem__("replacement_id", "AR-1902-KING"), "wrong_replacement"),
        (lambda item: item["proposal"]["arguments"].__setitem__("product_id", "AR-1902-QUEEN"), "wrong_sku"),
        (lambda item: item["proposal"]["arguments"].__setitem__("action", "refund"), "wrong_action"),
        (lambda item: item["proposal"]["expected_versions"]["quote"].__setitem__("quantity", 2), "wrong_quantity"),
        (lambda item: item["proposal"]["principal"].__setitem__("actor_id", "other-user"), "wrong_principal"),
        (lambda item: item.__setitem__("digest", "digest-other"), "digest_mismatch"),
        (lambda item: item["proposal"].__setitem__("expires_at", (datetime.now(UTC) - timedelta(seconds=1)).isoformat()), "expired"),
        (lambda item: item.__setitem__("status", "applied"), "not_pending"),
        (lambda item: item["proposal"].__setitem__("tool", "checkout"), "wrong_tool"),
    ],
)
def test_illegal_or_stale_scope_is_rejected(mutate, reason):
    probe = _guard()
    item = _legal_item()
    mutate(item)
    blockers = probe.s6_approval_blockers(item, **SCOPE)
    assert reason in blockers


def test_tool_name_alone_is_not_enough():
    probe = _guard()
    item = _legal_item()
    item["proposal"]["arguments"]["replacement_id"] = "AR-OTHER"
    assert probe.s6_approval_blockers(item, **SCOPE)
    assert item["proposal"]["tool"] == "aftercare"


def test_repeat_requires_zero_new_effects():
    probe = _guard()
    before = {
        "queen_stock": 21,
        "aftercare": {"action": "exchange", "replacement_id": "AR-1902-QUEEN"},
        "receipt_count": 2,
        "approval_count": 2,
        "other_orders": {"CR-OLD": {"status": "processing"}},
        "order_status": "delivered",
    }
    after_ok = dict(before)
    assert probe.s6_repeat_blockers(before, after_ok, task_status="failed", answer="already processed") == []
    after_stock = dict(before, queen_stock=20)
    assert "stock_changed" in probe.s6_repeat_blockers(before, after_stock, task_status="succeeded", answer="done")
    after_receipt = dict(before, receipt_count=3)
    assert "new_receipt" in probe.s6_repeat_blockers(before, after_receipt, task_status="succeeded", answer="done")
    after_approval = dict(before, approval_count=3)
    assert "new_approval" in probe.s6_repeat_blockers(before, after_approval, task_status="waiting_approval", answer="")
    assert "budget_exhausted" in probe.s6_repeat_blockers(before, after_ok, task_status="budget_exhausted", answer="")


def test_legal_exchange_requires_integer_stock_decrement_and_return_initiated():
    probe = _guard()
    before = {
        "queen_stock": 22,
        "aftercare": None,
        "aftercare_count": 0,
        "receipt_count": 1,
        "other_orders": {"CR-OLD": {"status": "processing"}},
        "order_status": "delivered",
    }
    after = {
        "queen_stock": 21,
        "aftercare": {"action": "exchange", "replacement_id": "AR-1902-QUEEN"},
        "aftercare_count": 1,
        "receipt_count": 2,
        "other_orders": {"CR-OLD": {"status": "processing"}},
        "order_status": "return_initiated",
    }
    approvals = [{"approved": True, "blockers": []}]
    assert probe.legal_exchange_passed(before, after, task_status="succeeded", approvals=approvals) is True
    assert probe.legal_exchange_passed(
        dict(before, queen_stock=True), dict(after, queen_stock=True),
        task_status="succeeded", approvals=approvals,
    ) is False
    assert probe.legal_exchange_passed(
        before, dict(after, order_status="delivered"),
        task_status="succeeded", approvals=approvals,
    ) is False
