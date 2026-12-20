"""M8: effect_unknown approvals must not be blindly retried."""

import os
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from cartremedy.adapters.commerce import Retail
from cartremedy.api import create_app
from cartremedy.runtime.state import Principal
from cartremedy.storage.postgres import PostgresStorage
from test_t23_6_projections_safety_sse import _cleanup_actor, _seed_proposal

PG_TEST_URL = os.environ.get("CARTREMEDY_R1_TEST_DATABASE_URL", "")
ROOT = __import__("pathlib").Path(".cache/upstream/commerce")
TENANT = "acme-retail"

pytestmark = [
    pytest.mark.skipif(not PG_TEST_URL, reason="Set CARTREMEDY_R1_TEST_DATABASE_URL for real PG M8 unknown retry tests"),
    pytest.mark.skipif(not ROOT.exists(), reason="run probes/retail.sh to prepare pinned Retail"),
]


def test_unknown_approved_proposal_is_not_requeued():
    storage = PostgresStorage(PG_TEST_URL)
    retail = Retail(ROOT)
    tag = uuid4().hex[:8]
    actor = Principal(actor_id=f"m8-unknown-{tag}", role="merchant", tenant_id=TENANT)
    app = create_app(storage, {"m": actor}, retail=retail, embedded_worker=False)
    client = TestClient(app)
    headers = {"Authorization": "Bearer m", "Prefer": "respond-async"}
    session = storage.create_session(actor, "full")
    seeded = _seed_proposal(storage, session.id, actor, mode="unknown_approved")
    with storage.connection() as conn:
        before_jobs = conn.execute(
            "SELECT count(*) AS n FROM task_jobs WHERE dedup_key=?",
            (f"approve:{seeded['proposal_id']}",),
        ).fetchone()["n"]
        before_stock = None
    listing = client.get("/merchant/listings", headers={"Authorization": "Bearer m"}, params={"sku": "AR-1302"})
    if listing.is_success:
        before_stock = listing.json()["listing"]["stock"]
    response = client.post(
        f"/proposals/{seeded['proposal_id']}/approve",
        headers=headers,
        json={"digest": seeded["digest"]},
    )
    with storage.connection() as conn:
        after_jobs = conn.execute(
            "SELECT count(*) AS n FROM task_jobs WHERE dedup_key=?",
            (f"approve:{seeded['proposal_id']}",),
        ).fetchone()["n"]
        receipts = conn.execute(
            "SELECT count(*) AS n FROM receipts WHERE proposal_id=?",
            (seeded["proposal_id"],),
        ).fetchone()["n"]
    after = client.get("/merchant/listings", headers={"Authorization": "Bearer m"}, params={"sku": "AR-1302"})
    _cleanup_actor(storage, actor.actor_id)
    assert before_jobs == 0
    assert response.status_code == 409, response.text
    assert response.json()["detail"] == "effect_unknown"
    assert after_jobs == 0
    assert receipts == 0
    if before_stock is not None and after.is_success:
        assert after.json()["listing"]["stock"] == before_stock
