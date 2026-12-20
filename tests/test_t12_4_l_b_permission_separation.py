"""T12.4/L-b: normal business vs debug/fixture authorization boundary on real PG."""

import json
import os
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from cartremedy.adapters.commerce import Retail
from cartremedy.api import create_app
from cartremedy.runtime.state import Principal
from cartremedy.storage.postgres import PostgresStorage

PG_TEST_URL = os.environ.get("CARTREMEDY_R1_TEST_DATABASE_URL", "")
EVIDENCE_PATH = Path(os.environ["CARTREMEDY_PERMISSION_EVIDENCE_PATH"]) if os.environ.get("CARTREMEDY_PERMISSION_EVIDENCE_PATH") else None
ROOT = Path(".cache/upstream/commerce")
TENANT = "acme-retail"
OP_TOKEN = "op-perm-secret-123"

pytestmark = [
    pytest.mark.skipif(not PG_TEST_URL, reason="Set CARTREMEDY_R1_TEST_DATABASE_URL for real PG T12.4 tests"),
    pytest.mark.skipif(not ROOT.exists(), reason="run probes/retail.sh to prepare pinned Retail"),
]


def test_permission_separation_attack_matrix(monkeypatch):
    monkeypatch.setenv("CARTREMEDY_OPERATOR_TOKEN", OP_TOKEN)
    for key in ("CARTREMEDY_DEMO_MODE", "CARTREMEDY_LOCAL_DEBUG", "CARTREMEDY_SANDBOX_FIXTURES"):
        monkeypatch.delenv(key, raising=False)
    storage = PostgresStorage(PG_TEST_URL)
    retail = Retail(ROOT)
    tag = uuid4().hex[:8]
    shopper = Principal(actor_id=f"perm-s-{tag}", role="shopping", tenant_id=TENANT)
    shopper2 = Principal(actor_id=f"perm-s2-{tag}", role="shopping", tenant_id=TENANT)
    merchant = Principal(actor_id=f"perm-m-{tag}", role="merchant", tenant_id=TENANT)
    merchant2 = Principal(actor_id=f"perm-m2-{tag}", role="merchant", tenant_id=TENANT)
    alien = Principal(actor_id=f"perm-x-{tag}", role="shopping", tenant_id="tenant-beta")
    alien_m = Principal(actor_id=f"perm-xm-{tag}", role="merchant", tenant_id="tenant-beta")
    tokens = {"s": shopper, "s2": shopper2, "m": merchant, "m2": merchant2, "x": alien, "xm": alien_m}
    app = create_app(storage, tokens, retail=retail, embedded_worker=False)
    client = TestClient(app)
    H = lambda t: {"Authorization": f"Bearer {t}"}
    evidence = {"tag": tag, "checks": {}}

    # Build real scoped session/task/event with private sentinel and evidence call_id.
    app2 = create_app(storage, tokens, retail=retail, embedded_worker=False)
    c2 = TestClient(app2)
    sid = client.post("/sessions", headers=H("s"), json={"profile": "full"}).json()["id"]
    from cartremedy.storage.postgres import PostgresStorage as PS
    task = storage.create_task(sid, shopper)
    from cartremedy.runtime.state import TaskState
    task = storage.checkpoint(task.model_copy(update={"status": "running"}), shopper, uuid4().hex,
                              "turn_started", {"text": "where is my lamp"})
    private = "PERM-PRIVATE-TRACE-SENTINEL"
    storage.append_event(task.id, shopper, uuid4().hex, "tool_call", {"call_id": "perm-call-1", "name": "get_product",
                                                                     "arguments": {"product_id": "AR-1301", "secret": private}})
    storage.append_event(task.id, shopper, uuid4().hex, "tool_result", {"call_id": "perm-call-1", "status": "ok",
        "data": {"product_id": "AR-1301", "secret": private}})
    msid = storage.create_session(merchant, "basic")
    mtask = storage.create_task(msid.id, merchant)
    storage.append_event(mtask.id, merchant, uuid4().hex, "tool_call", {"call_id": "m-call-1", "name": "get_overview"})

    # 1. Normal shopping token never receives raw debug payloads.
    for path in (f"/lab/traces/{task.id}", f"/lab/traces/{task.id}/evidence/perm-call-1",
                 f"/lab/traces/{task.id}/summary", f"/lab/traces/{task.id}/inspect", "/lab/traces",
                 "/lab/fixtures", "/lab/experiments", "/lab/candidates", "/lab/diagnostics"):
        r = client.get(path, headers=H("s"))
        assert r.status_code == 403, (path, r.status_code, r.text)
        assert private not in r.text
    for path in (f"/lab/traces/{task.id}/replay", f"/lab/traces/{task.id}/extract-case", f"/lab/traces/{task.id}/fork"):
        r = client.post(path, headers=H("s"), json={})
        assert r.status_code == 403, (path, r.status_code, r.text)
        assert private not in r.text
    r_debug = client.get(f"/sessions/{sid}/events?view=debug", headers=H("s"))
    assert r_debug.status_code == 403 and private not in r_debug.text
    r_pub = client.get(f"/sessions/{sid}/events", headers=H("s"))
    assert r_pub.status_code == 200 and private not in r_pub.text
    assert all(item["type"] == "task_changed" and "payload" not in item for item in r_pub.json())
    evidence["checks"]["shopping_raw_denied"] = True

    # 2. Operator token alone/misconfig never opens shopper raw data; explicit local debug+operator+owner works.
    assert client.get(f"/lab/traces/{task.id}", headers=H("s") | {"X-Operator-Token": OP_TOKEN}).status_code == 403
    monkeypatch.setenv("CARTREMEDY_DEMO_MODE", "1")
    monkeypatch.setenv("CARTREMEDY_LOCAL_DEBUG", "1")
    assert client.get(f"/lab/traces/{task.id}", headers=H("s") | {"X-Operator-Token": "wrong"}).status_code == 403
    remote = TestClient(app, client=("192.0.2.10", 53412))
    denied = remote.get(f"/lab/traces/{task.id}", headers=H("s") | {"X-Operator-Token": OP_TOKEN})
    assert denied.status_code == 403 and private not in denied.text
    ok = client.get(f"/lab/traces/{task.id}", headers=H("s") | {"X-Operator-Token": OP_TOKEN})
    assert ok.status_code == 200 and private in ok.text
    assert client.get(f"/lab/traces/{task.id}/evidence/perm-call-1", headers=H("s") | {"X-Operator-Token": OP_TOKEN}).status_code == 200
    # operator header with another shopper remains 404 (operator does not widen owner scope)
    assert client.get(f"/lab/traces/{task.id}", headers=H("s2") | {"X-Operator-Token": OP_TOKEN}).status_code == 404
    # operator token cannot be used as a principal bearer
    assert client.get(f"/tasks/{task.id}/view", headers=H(OP_TOKEN)).status_code == 401
    evidence["checks"]["debug_requires_demo_debug_operator_owner"] = True

    # 3. Merchant own-scope raw Lab remains usable; other merchant/shopper/other tenant cannot read it.
    assert client.get(f"/lab/traces/{mtask.id}", headers=H("m")).status_code == 200
    assert client.get(f"/lab/traces/{mtask.id}", headers=H("m2")).status_code == 404
    assert client.get(f"/lab/traces/{mtask.id}", headers=H("s")).status_code == 404
    assert client.get(f"/lab/traces/{mtask.id}", headers=H("xm")).status_code == 404
    assert client.get("/lab/candidates", headers=H("m")).status_code == 200
    assert client.get("/lab/candidates", headers=H("s")).status_code == 403

    # 4. Normal safe projections / list endpoints never expose raw secret or other owners' rows.
    safe_calls = [
        (f"/tasks/{task.id}/view", "s", 200), (f"/tasks/{task.id}/view", "s2", 404), (f"/tasks/{task.id}/view", "x", 404),
        (f"/sessions/{sid}/snapshot", "s", 200), (f"/sessions/{sid}/snapshot", "s2", 404),
        (f"/sessions/{sid}/tasks", "s", 200), (f"/sessions/{sid}/tasks", "s2", 404),
        ("/proposals/pending?status=history", "s", 200), ("/sessions", "s", 200),
        ("/retail/orders", "s", 200), ("/retail/catalog", "s", 200),
        ("/retail/cart", "s", 200), ("/retail/subscriptions", "s", 200), ("/retail/notifications", "s", 200),
    ]
    for path, tok, code in safe_calls:
        r = client.get(path, headers=H(tok))
        assert r.status_code == code, (path, tok, r.status_code, r.text)
        assert private not in r.text, path
    # another user's task view / order / submission lookup denied without leaking existence
    assert client.get(f"/sessions/{sid}/submissions/missing?kind=turn", headers=H("s2")).status_code == 404
    assert client.get(f"/tasks/{task.id}", headers=H("s2")).status_code == 404
    assert client.get(f"/tasks/{mtask.id}/view", headers=H("s")).status_code == 404
    # other tenant principal cannot call merchant routes (403) or read merchant raw (404)
    assert client.get("/merchant/overview", headers=H("xm")).status_code == 403
    assert client.get("/merchant/incidents", headers=H("xm")).status_code == 403
    assert client.get("/merchant/campaign-drafts", headers=H("xm")).status_code == 403
    assert client.get("/merchant/overview", headers=H("s")).status_code == 403
    evidence["checks"]["safe_scoped_projections"] = True

    # 5. Sandbox fixture endpoints fail closed unless sandbox+loopback demo+operator token + merchant scope.
    with storage.connection() as conn:
        store, merchant_obj = retail.snapshot(conn)
        sku = next(p.product_id for p in store.products.values() if not p.has_options and merchant_obj._state_row(p.product_id)["stock"] > 0)
        current = merchant_obj._state_row(sku)["stock"]
    with storage.connection() as conn:
        before_events = conn.execute("SELECT COUNT(*) AS n FROM business_events WHERE kind='inventory_shortage'").fetchone()["n"]
        before_stock = current
    body = {"product_id": sku, "remaining": max(0, current - 1)}
    for headers in (H("m"), H("m") | {"X-Operator-Token": OP_TOKEN}, H("s") | {"X-Operator-Token": OP_TOKEN}):
        before_events = _count_events(storage)
        rr = client.post("/merchant/incidents", headers=headers, json=body)
        assert rr.status_code == 403, (headers, rr.status_code, rr.text)
        assert _count_events(storage) == before_events
    monkeypatch.setenv("CARTREMEDY_DEMO_MODE", "1")
    assert client.post("/merchant/incidents", headers=H("m") | {"X-Operator-Token": OP_TOKEN}, json=body).status_code == 403
    monkeypatch.setenv("CARTREMEDY_SANDBOX_FIXTURES", "1")
    assert client.post("/merchant/incidents", headers=H("m"), json=body).status_code == 403
    assert client.post("/merchant/incidents", headers=H("m") | {"X-Operator-Token": "wrong"}, json=body).status_code == 403
    assert client.post("/merchant/incidents", headers=H("s") | {"X-Operator-Token": OP_TOKEN}, json=body).status_code == 403
    before_events = _count_events(storage)
    allowed = client.post("/merchant/incidents", headers=H("m") | {"X-Operator-Token": OP_TOKEN}, json=body)
    assert allowed.status_code == 201, allowed.text
    assert allowed.json()["product_id"] == sku
    assert _count_events(storage) == before_events + 1
    with storage.connection() as conn:
        after_stock = retail.snapshot(conn)[1]._state_row(sku)["stock"]
    assert after_stock == before_stock - 1
    # Default authorized fixture cannot be called cross-tenant even with headers.
    monkeypatch.setenv("CARTREMEDY_DEMO_MODE", "1")
    assert client.post("/merchant/incidents", headers=H("xm") | {"X-Operator-Token": OP_TOKEN}, json=body).status_code == 403
    monkeypatch.setenv("CARTREMEDY_SANDBOX_FIXTURES", "1")
    assert client.post("/merchant/incidents", headers=H("xm") | {"X-Operator-Token": OP_TOKEN}, json=body).status_code == 403
    assert client.post(f"/merchant/fixtures/orders/CR-NOPE/delivery", headers=H("m"), json={}).status_code == 403
    evidence["checks"]["fixture_gate"] = {"sku": sku, "stock_before": before_stock, "stock_after": after_stock}

    # 6. Ops endpoints require independent operator bearer and never leak tokens/DSN.
    assert client.get("/ops/summary").status_code in (401, 403)
    assert client.get("/ops/summary", headers=H("m")).status_code == 403
    assert client.get("/ops/summary", headers=H("wrong")).status_code == 403
    ops = client.get("/ops/summary", headers=H(OP_TOKEN))
    assert ops.status_code == 200
    assert OP_TOKEN not in ops.text and "cartremedy_dev_password" not in ops.text
    evidence["checks"]["ops_operator_auth"] = True

    if EVIDENCE_PATH:
        EVIDENCE_PATH.parent.mkdir(parents=True, exist_ok=True)
        EVIDENCE_PATH.write_text(json.dumps(evidence, ensure_ascii=False, indent=2))


def _count_events(storage):
    with storage.connection() as conn:
        return conn.execute("SELECT COUNT(*) AS n FROM business_events WHERE kind='inventory_shortage'").fetchone()["n"]
