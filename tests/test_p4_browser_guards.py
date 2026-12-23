"""P4 deterministic unit tests for browser pre-approval scope guards."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import importlib.util
from pathlib import Path
import sys
import types


def _load_browser_probe():
    # Stub playwright & browser helper so unit tests stay 100% offline/zero-browser.
    fake_pw = types.ModuleType("playwright")
    fake_sync = types.ModuleType("playwright.sync_api")
    fake_sync.expect = None
    fake_sync.sync_playwright = None
    fake_browser = types.ModuleType("browser")
    fake_browser.sign_in = None
    fake_browser.web = None
    sys.modules.setdefault("playwright", fake_pw)
    sys.modules.setdefault("playwright.sync_api", fake_sync)
    sys.modules.setdefault("browser", fake_browser)
    path = Path(__file__).resolve().parents[1] / "probes/t28_4_browser_nl_write.py"
    spec = importlib.util.spec_from_file_location("p4_browser_probe", path)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)
    return module


def _valid_proposal(*, role="shopping", actor="demo-user", tool="set_cart_quantity", args=None, quote=None, expires_delta=300):
    now = datetime(2026, 12, 22, 16, 0, 0, tzinfo=UTC)
    return {
        "proposal_id": "prop-1",
        "task_id": "task-1",
        "digest": "abc123",
        "status": "pending",
        "proposal": {
            "tool": tool,
            "task_id": "task-1",
            "principal": {"actor_id": actor, "tenant_id": "acme-retail", "role": role},
            "arguments": args if args is not None else {"product_id": "AR-1108", "quantity": 1},
            "expected_versions": {"quote": quote or {}},
            "expires_at": (now + timedelta(seconds=expires_delta)).isoformat(),
        },
    }, now


def test_p4_browser_guard_accepts_exact_scope_and_rejects_mismatches():
    probe = _load_browser_probe()

    # Valid cart proposal
    item, now = _valid_proposal()
    assert probe.proposal_approval_blockers(
        item,
        expected_actor="demo-user", expected_tenant="acme-retail", expected_role="shopping",
        allowed_tools={"set_cart_quantity", "checkout"},
        expected_sku="AR-1108", expected_quantity=1, expected_task_ids={"task-1"}, now=now,
    ) == []

    # Wrong SKU rejected
    bad_sku, now = _valid_proposal(args={"product_id": "AR-9999", "quantity": 1})
    assert "wrong_sku" in probe.proposal_approval_blockers(
        bad_sku,
        expected_actor="demo-user", expected_tenant="acme-retail", expected_role="shopping",
        allowed_tools={"set_cart_quantity"}, expected_sku="AR-1108", expected_quantity=1, now=now,
    )

    # Wrong quantity rejected
    bad_qty, now = _valid_proposal(args={"product_id": "AR-1108", "quantity": 5})
    assert "wrong_quantity" in probe.proposal_approval_blockers(
        bad_qty,
        expected_actor="demo-user", expected_tenant="acme-retail", expected_role="shopping",
        allowed_tools={"set_cart_quantity"}, expected_sku="AR-1108", expected_quantity=1, now=now,
    )

    # Over-budget checkout rejected
    bad_checkout, now = _valid_proposal(
        tool="checkout",
        args={"max_total_cents": 9900},
        quote={"total_cents": 8500, "items": [{"product_id": "AR-1108"}]},
    )
    blockers = probe.proposal_approval_blockers(
        bad_checkout,
        expected_actor="demo-user", expected_tenant="acme-retail", expected_role="shopping",
        allowed_tools={"checkout"}, expected_sku="AR-1108", max_total_cents=7000, now=now,
    )
    assert "max_total_exceeded" in blockers and "quote_total_exceeded" in blockers

    # Wrong principal / role rejected
    bad_role, now = _valid_proposal(role="merchant", actor="demo-operator")
    assert "wrong_principal" in probe.proposal_approval_blockers(
        bad_role,
        expected_actor="demo-user", expected_tenant="acme-retail", expected_role="shopping",
        allowed_tools={"set_cart_quantity"}, now=now,
    )

    # Expired proposal rejected
    expired, now = _valid_proposal(expires_delta=-5)
    assert "expired" in probe.proposal_approval_blockers(
        expired,
        expected_actor="demo-user", expected_tenant="acme-retail", expected_role="shopping",
        allowed_tools={"set_cart_quantity"}, now=now,
    )

    # Missing digest rejected
    no_digest, now = _valid_proposal()
    no_digest["digest"] = ""
    assert "missing_digest" in probe.proposal_approval_blockers(
        no_digest,
        expected_actor="demo-user", expected_tenant="acme-retail", expected_role="shopping",
        allowed_tools={"set_cart_quantity"}, now=now,
    )

    # Merchant wrong delta rejected
    bad_restock, now = _valid_proposal(
        role="merchant", actor="demo-operator", tool="manage_inventory",
        args={"items": [{"action": "restock", "listing_id": "AR-1108", "quantity": 10}]},
    )
    assert "wrong_delta" in probe.proposal_approval_blockers(
        bad_restock,
        expected_actor="demo-operator", expected_tenant="acme-retail", expected_role="merchant",
        allowed_tools={"manage_inventory"},
        expected_sku="AR-1108", expected_delta=1, now=now,
    )
    good_restock, now = _valid_proposal(
        role="merchant", actor="demo-operator", tool="manage_inventory",
        args={"items": [{"action": "restock", "listing_id": "AR-1108", "quantity": 1}]},
    )
    assert probe.proposal_approval_blockers(
        good_restock,
        expected_actor="demo-operator", expected_tenant="acme-retail", expected_role="merchant",
        allowed_tools={"manage_inventory"},
        expected_sku="AR-1108", expected_delta=1, now=now,
    ) == []
