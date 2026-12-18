"""T23.5 / J-R1, J-R2, J-R3: Atomic PG admission, 32-way same-key concurrency, capacity cap, and cart revision CAS."""

import asyncio
import os
from pathlib import Path
from uuid import uuid4

import httpx
import pytest

from cartremedy.adapters.commerce import Retail
from cartremedy.api import create_app
from cartremedy.runtime.provider import ModelResponse
from cartremedy.runtime.state import Principal
from cartremedy.storage.postgres import PostgresStorage

PG_TEST_URL = os.environ.get("CARTREMEDY_R1_TEST_DATABASE_URL", "")
RETAIL_DIR = Path(".cache/upstream/commerce")


class _SlowStubProvider:
    async def complete(self, request):
        await asyncio.sleep(0.05)
        return ModelResponse(content="atomic ok", calls=[], input_tokens=10, output_tokens=4)


@pytest.mark.skipif(not PG_TEST_URL, reason="Set CARTREMEDY_R1_TEST_DATABASE_URL for real PG T23.5 tests")
def test_t23_5_atomic_admission_idempotency_capacity_and_cart_cas():
    """Verify 32-way concurrent same-key atomic admission, goal/inferred digest 409, capacity cap 0-orphan, and cart revision CAS."""
    storage = PostgresStorage(PG_TEST_URL)
    retail = Retail(RETAIL_DIR)
    p1 = Principal(actor_id=f"u-atom-1-{uuid4().hex[:6]}", role="shopping", tenant_id="acme-retail")
    p2 = Principal(actor_id=f"u-atom-2-{uuid4().hex[:6]}", role="shopping", tenant_id="acme-retail")
    # Two independent FastAPI app instances sharing the same PG database
    app1 = create_app(storage, {"tok-1": p1, "tok-2": p2}, provider=_SlowStubProvider(), retail=retail, embedded_worker=False)
    app2 = create_app(storage, {"tok-1": p1, "tok-2": p2}, provider=_SlowStubProvider(), retail=retail, embedded_worker=False)

    async def _run():
        t1 = httpx.ASGITransport(app=app1)
        t2 = httpx.ASGITransport(app=app2)
        async with httpx.AsyncClient(transport=t1, base_url="http://api1") as c1, httpx.AsyncClient(transport=t2, base_url="http://api2") as c2:
            sess = (await c1.post("/sessions", headers={"Authorization": "Bearer tok-1"}, json={"profile": "basic"})).json()
            sid = sess["id"]

            # J-R1: 32 concurrent same-key async submissions across TWO independent API instances
            shared_key = f"key-32-{uuid4().hex[:8]}"

            async def _submit(idx: int):
                cli = c1 if idx % 2 == 0 else c2
                return await cli.post(
                    f"/sessions/{sid}/turns",
                    headers={"Authorization": "Bearer tok-1", "Idempotency-Key": shared_key, "Prefer": "respond-async"},
                    json={"text": "find desk lamp", "inferred_constraints": {"color": "black"}},
                )

            resps = await asyncio.gather(*(_submit(i) for i in range(32)))
            assert all(r.status_code == 202 for r in resps), f"Unexpected codes: {[r.status_code for r in resps]}"
            task_ids = {r.json()["task"]["id"] for r in resps}
            assert len(task_ids) == 1, f"Expected exactly 1 task across 32 concurrent same-key calls, got {len(task_ids)}"
            tid = next(iter(task_ids))

            with storage.connection() as conn:
                t_cnt = conn.execute("SELECT COUNT(*) AS c FROM tasks WHERE session_id=?", (sid,)).fetchone()["c"]
                j_cnt = conn.execute("SELECT COUNT(*) AS c FROM task_jobs WHERE session_id=?", (sid,)).fetchone()["c"]
                s_cnt = conn.execute("SELECT COUNT(*) AS c FROM turn_submissions WHERE session_id=? AND idempotency_key=?", (sid, shared_key)).fetchone()["c"]
            assert (t_cnt, j_cnt, s_cnt) == (1, 1, 1), f"Orphan or duplicate created: {(t_cnt, j_cnt, s_cnt)}"

            # Same key with changed inferred_constraints -> 409 Conflict, 0 new tasks
            r_diff = await c2.post(
                f"/sessions/{sid}/turns",
                headers={"Authorization": "Bearer tok-1", "Idempotency-Key": shared_key, "Prefer": "respond-async"},
                json={"text": "find desk lamp", "inferred_constraints": {"color": "white"}},
            )
            assert r_diff.status_code == 409
            with storage.connection() as conn:
                assert conn.execute("SELECT COUNT(*) AS c FROM tasks WHERE session_id=?", (sid,)).fetchone()["c"] == 1

            # J-R2: Per-actor cap (4 active turns) -> 5th request gets 429 + Retry-After and 0 orphan tasks
            for i in range(3):
                r_ok = await c1.post(
                    f"/sessions/{sid}/turns",
                    headers={"Authorization": "Bearer tok-1", "Idempotency-Key": f"cap-{i}-{uuid4().hex[:6]}", "Prefer": "respond-async"},
                    json={"text": f"query {i}"},
                )
                assert r_ok.status_code == 202
            r_429 = await c2.post(
                f"/sessions/{sid}/turns",
                headers={"Authorization": "Bearer tok-1", "Idempotency-Key": f"cap-over-{uuid4().hex[:6]}", "Prefer": "respond-async"},
                json={"text": "query over cap"},
            )
            assert r_429.status_code == 429 and "retry-after" in {k.lower() for k in r_429.headers.keys()}
            with storage.connection() as conn:
                assert conn.execute("SELECT COUNT(*) AS c FROM tasks WHERE session_id=?", (sid,)).fetchone()["c"] == 4

            # J-R3: Cart expected_revision CAS + idempotent retry
            cart0 = (await c1.get("/retail/cart", headers={"Authorization": "Bearer tok-1"})).json()
            rev0 = cart0["revision"]
            ckey = f"cart-k-{uuid4().hex[:8]}"
            cart1 = (await c1.put(
                "/retail/cart/AR-1301",
                headers={"Authorization": "Bearer tok-1", "Idempotency-Key": ckey},
                json={"quantity": 2, "expected_revision": rev0},
            )).json()
            assert cart1["revision"] == rev0 + 1
            # Same Idempotency-Key retry returns current cart without bumping revision or 409
            cart1_retry = (await c2.put(
                "/retail/cart/AR-1301",
                headers={"Authorization": "Bearer tok-1", "Idempotency-Key": ckey},
                json={"quantity": 2, "expected_revision": rev0},
            )).json()
            assert cart1_retry["revision"] == cart1["revision"]
            # Stale tab sending old rev0 with a new key gets 409 cart_revision_conflict
            r_stale = await c2.put(
                "/retail/cart/AR-1301",
                headers={"Authorization": "Bearer tok-1"},
                json={"quantity": 5, "expected_revision": rev0},
            )
            assert r_stale.status_code == 409 and "cart_revision_conflict" in r_stale.text
            # Concurrent tabs submit different quantities against the same revision.
            shared_revision = cart1["revision"]
            updates = await asyncio.gather(*(
                client.put(
                    "/retail/cart/AR-1301",
                    headers={"Authorization": "Bearer tok-1", "Idempotency-Key": f"tab-{uuid4().hex}"},
                    json={"quantity": quantity, "expected_revision": shared_revision},
                )
                for client, quantity in ((c1, 3), (c2, 4))
            ))
            assert sorted(response.status_code for response in updates) == [200, 409]
            final_cart = (await c2.get("/retail/cart", headers={"Authorization": "Bearer tok-1"})).json()
            assert final_cart["revision"] == shared_revision + 1
            winning_index = next(index for index, response in enumerate(updates) if response.status_code == 200)
            assert final_cart["items"][0]["quantity"] == (3, 4)[winning_index]
            with storage.connection(write=True) as conn:
                conn.execute("UPDATE task_jobs SET status='cancelled' WHERE session_id=?", (sid,))

    asyncio.run(_run())
