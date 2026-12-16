"""T26 tests: Historical Checkpoint Fork (state A vs live state B), explicit rejection of legacy checkpoints, and scope filtering."""

import asyncio
import json
from pathlib import Path
from uuid import uuid4

import pytest

from cartremedy.adapters.commerce import Retail
from cartremedy.lab import Divergence, capture_scoped_snapshot, fork_task
from cartremedy.runtime.provider import ModelResponse, ProposedCall
from cartremedy.runtime.state import Principal
from cartremedy.storage import Missing, Storage

RETAIL_ROOT = Path(".cache/upstream/commerce")
MERCHANT = Principal(actor_id="demo-operator", role="merchant", tenant_id="acme-retail")
SHOPPER_A = Principal(actor_id="shopper-a", role="shopping", tenant_id="acme-retail")
SHOPPER_B = Principal(actor_id="shopper-b", role="shopping", tenant_id="acme-retail")


class _ScriptedStockProvider:
    def __init__(self):
        self.observed_tool_results = []

    async def complete(self, request):
        if not any(m.get("role") == "tool" for m in request.messages):
            return ModelResponse(
                content="",
                calls=[ProposedCall(
                    name="analyze_sales",
                    arguments={"sql": "SELECT listing_id, stock FROM listings WHERE listing_id = 'AR-1002'"},
                    provider_id="call-1",
                )],
                input_tokens=50, output_tokens=15,
            )
        tool_msg = next(m["content"] for m in reversed(request.messages) if m.get("role") == "tool")
        self.observed_tool_results.append(tool_msg)
        return ModelResponse(content="Checked AR-1002 stock.", calls=[], input_tokens=60, output_tokens=10)


def test_historical_checkpoint_fork_reads_state_a_while_live_db_is_state_b(tmp_path):
    storage = Storage(tmp_path / "hist.db")
    retail = Retail(RETAIL_ROOT)

    # State A: AR-1002 inventory = 2
    with storage.connection(write=True) as conn:
        Retail._write(conn, "inventory", "AR-1002", "acme-retail", {"stock": 2})

    session = storage.create_session(MERCHANT, profile="full")
    task = storage.create_task(session.id, MERCHANT)
    snap_a = capture_scoped_snapshot(storage, MERCHANT)
    task = storage.checkpoint(
        task.model_copy(update={"status": "succeeded"}), MERCHANT, uuid4().hex, "turn_started",
        {"text": "Check stock of AR-1002", "image": False, "business_snapshot": snap_a},
    )

    # Mutate live DB to State B: AR-1002 inventory = 19
    with storage.connection(write=True) as conn:
        Retail._write(conn, "inventory", "AR-1002", "acme-retail", {"stock": 19})

    # Fork from historical checkpoint -> must observe State A (stock=2), while live DB stays State B (stock=19)
    provider = _ScriptedStockProvider()
    res = asyncio.run(fork_task(storage, retail, provider, task.id, MERCHANT, mode="historical_checkpoint"))
    assert res["snapshot_mode"] == "historical_checkpoint_isolated"
    assert res["isolated_sandbox"] is True
    assert '["AR-1002", 2]' in provider.observed_tool_results[0]

    # Live DB must remain untouched at State B (stock=19)
    with storage.connection() as conn:
        live_row = conn.execute("SELECT body FROM retail_state WHERE kind='inventory' AND id='AR-1002'").fetchone()
    assert json.loads(live_row["body"])["stock"] == 19

    # Cross-actor fork must be denied
    with pytest.raises(Missing):
        asyncio.run(fork_task(storage, retail, provider, task.id, SHOPPER_A, mode="historical_checkpoint"))


def test_historical_fork_rejects_legacy_checkpoint_without_snapshot(tmp_path):
    storage = Storage(tmp_path / "legacy.db")
    retail = Retail(RETAIL_ROOT)
    session = storage.create_session(MERCHANT, profile="full")
    task = storage.create_task(session.id, MERCHANT)
    task = storage.checkpoint(
        task.model_copy(update={"status": "succeeded"}), MERCHANT, uuid4().hex, "turn_started",
        {"text": "Legacy task without snapshot", "image": False},
    )
    with pytest.raises(Divergence, match="historical_snapshot_unavailable"):
        asyncio.run(fork_task(storage, retail, _ScriptedStockProvider(), task.id, MERCHANT, mode="historical_checkpoint"))


def test_capture_scoped_snapshot_filters_other_shoppers_orders(tmp_path):
    storage = Storage(tmp_path / "scope.db")
    with storage.connection(write=True) as conn:
        Retail._write(conn, "inventory", "AR-1002", "acme-retail", {"stock": 5})
        Retail._write(conn, "order", "ORD-A", SHOPPER_A.actor_id, {"order_id": "ORD-A"})
        Retail._write(conn, "order", "ORD-B", SHOPPER_B.actor_id, {"order_id": "ORD-B"})
        Retail._write(conn, "campaign", "CAMP-1", "acme-retail", {"title": "Internal draft"})

    snap_a = capture_scoped_snapshot(storage, SHOPPER_A)
    ids = {(r["kind"], r["id"]) for r in snap_a["retail_state"]}
    assert ("inventory", "AR-1002") in ids
    assert ("order", "ORD-A") in ids
    assert ("order", "ORD-B") not in ids
    assert ("campaign", "CAMP-1") not in ids
