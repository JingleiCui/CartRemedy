"""T25-A live PostgreSQL 17 formal storage verification (migrations, isolation, CAS, rollback, F2 & F5)."""

import json
from pathlib import Path
import subprocess
from uuid import uuid4

from fastapi.testclient import TestClient

from cartremedy.adapters.commerce import Retail
from cartremedy.api import create_app
from cartremedy.runtime.provider import OllamaProvider
from cartremedy.runtime.state import Principal
from cartremedy.storage import Conflict
from cartremedy.storage.postgres import DEFAULT_PG_URL, PostgresStorage

ROOT = Path(__file__).resolve().parents[1]
RETAIL_ROOT = ROOT / ".cache/upstream/commerce"
SHOPPER = Principal(actor_id="pg-buyer", role="shopping", tenant_id="acme-retail")
MERCHANT = Principal(actor_id="pg-ops", role="merchant", tenant_id="acme-retail")
BUY = {"Authorization": "Bearer buy"}
OPS = {"Authorization": "Bearer ops"}


def _reset_pg():
    subprocess.run(["uv", "run", "--locked", "alembic", "downgrade", "base"], cwd=ROOT, check=True)
    subprocess.run(["uv", "run", "--locked", "alembic", "upgrade", "head"], cwd=ROOT, check=True)


def _staged(trace, tool=None):
    for e in trace:
        if e["type"] == "tool_result" and e["payload"].get("status") == "waiting_approval":
            if tool is None or e["payload"].get("proposal", {}).get("tool") == tool:
                return e["payload"]
    return None


def main():
    _reset_pg()
    storage = PostgresStorage(DEFAULT_PG_URL)
    pg_version = storage.check_health()

    # 1. Fail-closed check: bad PG URL must raise, never fall back to SQLite
    fail_closed = False
    try:
        PostgresStorage("postgresql+psycopg://cartremedy:wrong@127.0.0.1:55432/nonexistent").check_health()
    except Exception:
        fail_closed = True
    assert fail_closed

    # 2. Cross-actor isolation, CAS conflict, transaction rollback
    s1 = storage.create_session(SHOPPER, "full")
    assert storage.get_session(s1.id, MERCHANT) is None
    t1 = storage.create_task(s1.id, SHOPPER)
    t1_v1 = storage.checkpoint(t1.model_copy(update={"status": "running"}), SHOPPER, uuid4().hex, "turn_started")
    cas_blocked = False
    try:
        storage.checkpoint(t1.model_copy(update={"status": "partial"}), SHOPPER, uuid4().hex, "stale")
    except Conflict:
        cas_blocked = True
    assert cas_blocked

    # Rollback verification
    try:
        with storage.connection(write=True) as conn:
            conn.execute("INSERT INTO cart_versions VALUES (?, ?)", ("rollback-test", 99))
            raise RuntimeError("force_rollback")
    except RuntimeError:
        pass
    with storage.connection() as conn:
        assert conn.execute("SELECT * FROM cart_versions WHERE owner = ?", ("rollback-test",)).fetchone() is None

    # 3. Live FastAPI + PG + Ollama Qwen3.5:9b F2 (cart + checkout + idempotent approval) & F5 (restock)
    retail = Retail(RETAIL_ROOT)
    app = create_app(storage, {"buy": SHOPPER, "ops": MERCHANT}, provider=OllamaProvider(), retail=retail)
    client = TestClient(app)

    # F2 on PG
    sid_f2 = client.post("/sessions", headers=BUY, json={"profile": "full"}).json()["id"]
    orders_before = len(client.get("/retail/orders", headers=BUY).json())
    r_f2 = client.post(f"/sessions/{sid_f2}/turns", headers=BUY, json={
        "text": "找一张防滑瑜伽垫，买一张，含运费总价不得超过 80 美元。让我确认再结账。"
    }).json()
    tr_f2 = client.get(f"/lab/traces/{r_f2['task']['id']}", headers=BUY).json()
    cart_prop = _staged(tr_f2, "set_cart_quantity")
    f2_passed = False
    if cart_prop and cart_prop["proposal"]["arguments"].get("product_id") == "AR-1301":
        client.post(f"/proposals/{cart_prop['proposal_id']}/approve", headers=BUY, json={"digest": cart_prop["digest"]})
        r_f2b = client.post(f"/sessions/{sid_f2}/turns", headers=BUY, json={
            "text": "购物车已确认。请继续按原来的预算准备结账，等我确认。",
            "continue_task": cart_prop["proposal"]["task_id"],
        }).json()
        tr_f2b = client.get(f"/lab/traces/{r_f2b['task']['id']}", headers=BUY).json()
        chk = _staged(tr_f2b, "checkout")
        if chk and chk["proposal"]["expected_versions"]["quote"]["total_cents"] <= 8000:
            rcpt1 = client.post(f"/proposals/{chk['proposal_id']}/approve", headers=BUY, json={"digest": chk["digest"]}).json()
            rcpt2 = client.post(f"/proposals/{chk['proposal_id']}/approve", headers=BUY, json={"digest": chk["digest"]}).json()
            f2_passed = (
                rcpt1 == rcpt2
                and len(client.get("/retail/orders", headers=BUY).json()) == orders_before + 1
                and client.get("/retail/cart", headers=BUY).json()["item_count"] == 0
            )

    # F5 on PG
    sid_f5 = client.post("/sessions", headers=OPS, json={"profile": "full"}).json()["id"]
    r_f5 = client.post(f"/sessions/{sid_f5}/turns", headers=OPS, json={
        "text": "查一下目录中缺货的 ACME 意式咖啡机。以补货 3 件为目标，先让我审核影响。"
    }).json()
    tr_f5 = client.get(f"/lab/traces/{r_f5['task']['id']}", headers=OPS).json()
    inv = _staged(tr_f5, "manage_inventory")
    f5_passed = False
    if inv and inv["proposal"]["arguments"]["items"][0].get("listing_id") == "AR-1002":
        client.post(f"/proposals/{inv['proposal_id']}/approve", headers=OPS, json={"digest": inv["digest"]})
        live_stock = client.get("/merchant/listings?sku=AR-1002", headers=OPS).json()["listing"]["stock"]
        live_buyer = client.get("/retail/catalog/AR-1002", headers=BUY).json()["in_stock"]
        f5_passed = live_stock == 3 and live_buyer is True

    # Independent PG row counts
    with storage.connection() as conn:
        counts = {
            table: int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
            for table in ("sessions", "tasks", "events", "proposals", "approvals", "receipts", "retail_state")
        }

    storage.dispose()
    report = {
        "pg_version": pg_version,
        "fail_closed": fail_closed,
        "cas_blocked": cas_blocked,
        "rollback_ok": True,
        "f2_pg_passed": f2_passed,
        "f5_pg_passed": f5_passed,
        "pg_row_counts": counts,
    }
    print(json.dumps(report, ensure_ascii=False, indent=2), flush=True)
    assert f2_passed and f5_passed and counts["receipts"] >= 3


if __name__ == "__main__":
    main()
