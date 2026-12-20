"""T23.5/L-d: cart Idempotency-Key + expected_revision CAS replay against real PG."""

import asyncio
import json
import os
from pathlib import Path
from uuid import uuid4

import httpx
import pytest

from cartremedy.adapters.commerce import Retail
from cartremedy.api import create_app
from cartremedy.runtime.state import Principal
from cartremedy.storage.postgres import PostgresStorage

PG_TEST_URL = os.environ.get("CARTREMEDY_R1_TEST_DATABASE_URL", "")
EVIDENCE_PATH = Path(os.environ["CARTREMEDY_L_D_EVIDENCE_PATH"]) if os.environ.get("CARTREMEDY_L_D_EVIDENCE_PATH") else None
ROOT = Path(".cache/upstream/commerce")

pytestmark = [
    pytest.mark.skipif(not PG_TEST_URL, reason="Set CARTREMEDY_R1_TEST_DATABASE_URL for real PG T23.5/L-d tests"),
    pytest.mark.skipif(not ROOT.exists(), reason="run probes/retail.sh to prepare pinned Retail"),
]
TENANT = "acme-retail"


def test_t23_5_l_d_cart_cas_idempotency_and_replay():
    storage = PostgresStorage(PG_TEST_URL)
    retail = Retail(ROOT)
    tag = uuid4().hex[:8]
    a = Principal(actor_id=f"ld-a-{tag}", role="shopping", tenant_id=TENANT)
    b = Principal(actor_id=f"ld-b-{tag}", role="shopping", tenant_id=TENANT)
    app1 = create_app(storage, {"a": a, "b": b}, retail=retail, embedded_worker=False)
    app2 = create_app(storage, {"a": a, "b": b}, retail=retail, embedded_worker=False)
    ev = {"tag": tag, "steps": []}

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app1), base_url="http://a1") as c1, \
                   httpx.AsyncClient(transport=httpx.ASGITransport(app=app2), base_url="http://a2") as c2:
            # concurrent different keys at same expected_revision -> exactly one wins
            async def put(cli, tok, sku, body, key):
                return await cli.put(f"/retail/cart/{sku}", headers={"Authorization": f"Bearer {tok}", "Idempotency-Key": key}, json=body)

            r1, r2 = await asyncio.gather(
                put(c1, "a", "AR-1301", {"quantity": 1, "expected_revision": 0}, f"k-a-{tag}"),
                put(c2, "a", "AR-1301", {"quantity": 2, "expected_revision": 0}, f"k-b-{tag}"),
            )
            codes = sorted([r1.status_code, r2.status_code])
            assert codes == [200, 409], (codes, r1.text, r2.text)
            winner = r1 if r1.status_code == 200 else r2
            loser = r2 if r1.status_code == 200 else r1
            assert loser.json()["detail"] == "cart_revision_conflict"
            cart = winner.json()
            assert cart["replayed"] is False and cart["applied_revision"] == cart["revision"] == 1
            assert cart["items"][0]["quantity"] == (1 if r1.status_code == 200 else 2)
            ev["steps"].append({"cas_race": [r1.status_code, r2.status_code], "cart": cart})

            # same key concurrent same payload -> same applied revision, only one mutation
            async def same(cli):
                return await put(cli, "a", "AR-1302", {"quantity": 3, "expected_revision": 1}, f"same-{tag}")
            rs = await asyncio.gather(*[same(c1 if i % 2 == 0 else c2) for i in range(6)])
            assert all(r.status_code == 200 for r in rs), [r.text for r in rs]
            revs = {r.json()["applied_revision"] for r in rs}
            assert revs == {2}, revs
            assert [r.json()["replayed"] for r in rs].count(False) == 1
            latest = rs[0].json()
            assert latest["revision"] == 2

            # same key changed quantity -> 409 idempotency_conflict, zero effect
            bad = await put(c1, "a", "AR-1302", {"quantity": 4, "expected_revision": 1}, f"same-{tag}")
            assert bad.status_code == 409 and bad.json()["detail"] == "idempotency_conflict", bad.text
            with storage.connection() as conn:
                qty = conn.execute("SELECT quantity FROM cart_lines WHERE owner=? AND product_id=?", (a.actor_id, "AR-1302")).fetchone()["quantity"]
            assert qty == 3

            # another tab mutates; replay old key returns CURRENT cart with original applied_revision and replayed=true
            other = await put(c2, "a", "AR-1302", {"quantity": 5, "expected_revision": 2}, f"other-{tag}")
            assert other.status_code == 200 and other.json()["revision"] == 3
            replay = await put(c1, "a", "AR-1302", {"quantity": 3, "expected_revision": 1}, f"same-{tag}")
            assert replay.status_code == 200
            rj = replay.json()
            assert rj["replayed"] is True and rj["applied_revision"] == 2 and rj["revision"] == 3
            assert next(item["quantity"] for item in rj["items"] if item["product_id"] == "AR-1302") == 5
            ev["steps"].append({"replay_after_tab_change": {"applied_revision": rj["applied_revision"], "revision": rj["revision"], "quantity": 5}})

            # quantity=0 removes; negative/over-limit 422; mother SKU rejected; other actor isolated same key text
            rem = await put(c1, "a", "AR-1302", {"quantity": 0, "expected_revision": 3}, f"remove-{tag}")
            assert rem.status_code == 200 and rem.json()["revision"] == 4
            assert {item["product_id"] for item in rem.json()["items"]} == {"AR-1301"}
            for body, code in [({"quantity": -1, "expected_revision": 4}, 422),
                               ({"quantity": 101, "expected_revision": 4}, 422),
                               ({"quantity": 1, "expected_revision": 4}, 404)]:
                rr = await put(c1, "a", "AR-1008", body, f"bad-{tag}-{body['quantity']}")
                assert rr.status_code == code, (body, rr.status_code, rr.text)
            # actor B can reuse same literal key without touching A's records
            rb = await put(c1, "b", "AR-1301", {"quantity": 1, "expected_revision": 0}, f"same-{tag}")
            assert rb.status_code == 200 and rb.json()["replayed"] is False
            with storage.connection() as conn:
                ac = conn.execute("SELECT quantity FROM cart_lines WHERE owner=? AND product_id=?", (a.actor_id, "AR-1301")).fetchone()
                bc = conn.execute("SELECT quantity FROM cart_lines WHERE owner=? AND product_id=?", (b.actor_id, "AR-1301")).fetchone()
            assert ac is None or ac["quantity"] == (1 if r1.status_code == 200 else 2)
            assert bc["quantity"] == 1
            ev["steps"].append({"remove": rem.json()["items"], "isolation": {"a_has_AR1301": ac["quantity"] if ac else None, "b_qty": bc["quantity"]}})

    asyncio.run(run())
    if EVIDENCE_PATH:
        EVIDENCE_PATH.parent.mkdir(parents=True, exist_ok=True)
        EVIDENCE_PATH.write_text(json.dumps(ev, ensure_ascii=False, indent=2))
