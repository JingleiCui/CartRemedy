from pathlib import Path

from fastapi.testclient import TestClient

from cartremedy.adapters.commerce import Retail
from cartremedy.api import create_app
from cartremedy.runtime.provider import ModelResponse, ProposedCall
from cartremedy.runtime.state import Principal
from cartremedy.storage import Storage

ROOT = Path(__file__).resolve().parents[1] / ".cache/upstream/commerce"
MERCHANT = Principal(actor_id="ops", role="merchant", tenant_id="acme-retail")
SHOPPER = Principal(actor_id="alice", role="shopping", tenant_id="acme-retail")


def test_lab_checkpoint_fork_isolates_original_db_and_enforces_scope(tmp_path):
    class FakeProvider:
        def __init__(self, responses):
            self.responses = iter(responses)

        async def complete(self, request):
            return next(self.responses)

    storage = Storage(tmp_path / "lab-fork.db")
    retail = Retail(ROOT)
    provider = FakeProvider([
        # Original run: fails to stage restock (partial/unverified)
        ModelResponse(content="I see AR-1002 is out of stock.", input_tokens=100, output_tokens=20),
        # Forked run: calls manage_inventory -> waiting_approval in isolated sandbox
        ModelResponse(calls=[ProposedCall(name="manage_inventory", arguments={"items": [{"action": "restock", "listing_id": "AR-1002", "quantity": 3}]})],
                      input_tokens=150, output_tokens=30),
    ])
    app = create_app(storage, {"ops": MERCHANT, "buy": SHOPPER}, provider=provider, retail=retail)
    client = TestClient(app)

    sid = client.post("/sessions", headers={"Authorization": "Bearer ops"}, json={"profile": "basic"}).json()["id"]
    orig = client.post(f"/sessions/{sid}/turns", headers={"Authorization": "Bearer ops"}, json={
        "text": "Restock AR-1002 by 3 units."
    }).json()
    task_id = orig["task"]["id"]
    assert orig["result"]["status"] == "partial"

    # Cross-actor access to summary/fork is denied (404)
    assert client.get(f"/lab/traces/{task_id}/summary", headers={"Authorization": "Bearer buy"}).status_code == 404
    assert client.post(f"/lab/traces/{task_id}/fork", headers={"Authorization": "Bearer buy"}, json={}).status_code == 404

    # Count proposals in original DB before fork
    with storage.connection() as conn:
        proposals_before = conn.execute("SELECT COUNT(*) FROM proposals").fetchone()[0]

    forked = client.post(
        f"/lab/traces/{task_id}/fork",
        headers={"Authorization": "Bearer ops"},
        json={"profile": "full", "strategy_version": "enhanced-v1"},
    )
    assert forked.status_code == 200
    body = forked.json()
    assert body["isolated_sandbox"] is True
    assert body["original"]["status"] == "partial"
    assert body["forked"]["status"] == "waiting_approval"
    assert body["diff"]["status_changed"] is True
    assert body["diff"]["tool_calls_changed"] is True

    # Original DB has zero new proposals/writes from the forked run
    with storage.connection() as conn:
        proposals_after = conn.execute("SELECT COUNT(*) FROM proposals").fetchone()[0]
    assert proposals_after == proposals_before == 0
