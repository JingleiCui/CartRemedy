"""T23.5/L-f: real PG counterexamples for the unified local retail write critical section.

Plan §16.8 A "本地业务互斥": every local write that mutates the shared Retail sandbox snapshot
(checkout, aftercare, merchant inventory/pricing/listing/promo, sandbox fixture delivery,
agent cart effect, ordinary cart update, shortage simulation) must hold the single
pg_advisory_xact_lock('cartremedy:retail:write') inside one short PG transaction, acquired
BEFORE the live version/quote/eligibility re-read, then effect -> receipt/outbox in the same
transaction. Remote (Medusa) paths never take this lock.

Deterministic interleaving (no timing luck): a control connection first row-locks the row
the winning writer will UPDATE, then queues the racing `Controller.decide` calls in a known
order. Pre-fix, the loser reads its expected-version snapshot BEFORE the winner commits
(lost update / oversell). Post-fix, the loser blocks on the advisory lock at transaction
start and re-reads AFTER the winner commits, so the old approval is rejected `stale_state`
with zero effect. Shared fixture stock is always restored in `finally`.
"""

import asyncio
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest

from cartremedy.adapters.commerce import Retail
from cartremedy.events import RetailEvents
from cartremedy.governance import Controller, Rejected
from cartremedy.runtime.loop import ToolCall
from cartremedy.runtime.state import Principal
from cartremedy.storage.postgres import PostgresStorage

PG_TEST_URL = os.environ.get("CARTREMEDY_R1_TEST_DATABASE_URL", "")
EVIDENCE_PATH = Path(os.environ["CARTREMEDY_L_F_EVIDENCE_PATH"]) if os.environ.get("CARTREMEDY_L_F_EVIDENCE_PATH") else None
ROOT = Path(".cache/upstream/commerce")

pytestmark = [
    pytest.mark.skipif(not PG_TEST_URL, reason="Set CARTREMEDY_R1_TEST_DATABASE_URL for real PG T23.5/L-f tests"),
    pytest.mark.skipif(not ROOT.exists(), reason="run probes/retail.sh to prepare pinned Retail"),
]

TENANT = "acme-retail"


def _stage(storage, retail, principal, name, arguments, *, cart=None):
    session = storage.create_session(principal, "basic")
    task = storage.create_task(session.id, principal)
    if cart is not None:
        with storage.connection(write=True) as conn:
            retail.update_cart(conn, principal, cart, 1)
    control = Controller(storage, retail.registry(), principal, task.id)
    # publish_for_host=True already checkpoints the task to waiting_approval/pending_approval.
    draft = asyncio.run(control.invoke(ToolCall(
        call_id=uuid4().hex, name=name, arguments=arguments,
        task_id=task.id, revision=task.revision,
    ), publish_for_host=True))
    assert draft["status"] == "waiting_approval", draft
    return control, draft


def _stock(storage, retail, sku):
    with storage.connection() as conn:
        _, merchant = retail.snapshot(conn)
        return merchant._state_row(sku)["stock"]


def _set_stock(storage, retail, sku, target):
    with storage.connection(write=True) as conn:
        store, merchant = retail.snapshot(conn)
        current = merchant._state_row(sku)["stock"]
        if current != target:
            retail._stock_change(conn, store, merchant, sku, target - current)


def _orders(storage, retail, principal):
    with storage.connection() as conn:
        store, _ = retail.snapshot(conn)
        return [order.order_id for owner, order in store._orders if owner == principal.actor_id]


def _receipt_count(storage, *proposal_ids):
    marks = ",".join("?" for _ in proposal_ids)
    with storage.connection() as conn:
        return conn.execute(f"SELECT COUNT(*) AS n FROM receipts WHERE proposal_id IN ({marks})",
                            proposal_ids).fetchone()["n"]


def _row_lock(storage, kind, object_id):
    """Control connection holding a row lock on the target retail_state row until committed."""
    ctx = storage.connection(write=True)
    conn = ctx.__enter__()
    row = conn.execute("SELECT 1 FROM retail_state WHERE kind=? AND id=? FOR UPDATE",
                       (kind, object_id)).fetchone()
    assert row is not None, f"fixture row missing: {kind}/{object_id}"
    return ctx, conn


def _commit(ctx):
    ctx.__exit__(None, None, None)


def _wait_lock_waiters(storage, n=1, timeout=15.0):
    """Wait until n backends are blocked on a Lock wait event (the queued decide threads)."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with storage.connection() as conn:
            count = conn.execute(
                "SELECT COUNT(*) AS n FROM pg_stat_activity WHERE wait_event_type = 'Lock' "
                "AND pid <> pg_backend_pid() AND datname = current_database()"
            ).fetchone()["n"]
        if count >= n:
            return count
        time.sleep(0.05)
    raise AssertionError(f"timed out waiting for {n} lock waiter(s)")


def _run_decide(control, draft):
    try:
        result = control.decide(draft["proposal_id"], draft["digest"], True)
        return {"ok": True, "receipt_id": result["receipt_id"],
                "order_id": (result.get("data") or {}).get("order_id")}
    except Rejected as exc:
        return {"ok": False, "reason": str(exc)}


def _race_queued(storage, jobs, release):
    """Start decides in order, waiting for each to block on the control row lock; then release."""
    with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
        futures = []
        for index, (control, draft) in enumerate(jobs, start=1):
            futures.append(pool.submit(_run_decide, control, draft))
            _wait_lock_waiters(storage, n=index)
        release()
        return [future.result(timeout=60) for future in futures]


def _cleanup(storage, tag, skus_original):
    with storage.connection(write=True) as conn:
        conn.execute(
            "DELETE FROM receipts WHERE proposal_id IN (SELECT p.id FROM proposals p "
            "JOIN tasks t ON p.task_id = t.id JOIN sessions s ON t.session_id = s.id "
            "WHERE s.actor_id LIKE ?)", (f"lf-%-{tag}",))
        conn.execute("DELETE FROM retail_state WHERE kind='order' AND owner LIKE ?", (f"lf-%-{tag}",))
        conn.execute("DELETE FROM cart_lines WHERE owner LIKE ?", (f"lf-%-{tag}",))
        conn.execute("DELETE FROM cart_versions WHERE owner LIKE ?", (f"lf-%-{tag}",))
        conn.execute("DELETE FROM retail_state WHERE kind='promotion' AND owner=?", ("AR-1301",))


def _restore_stock(storage, retail, originals):
    for sku, original in originals.items():
        _set_stock(storage, retail, sku, original)


def _save_evidence(evidence):
    if EVIDENCE_PATH:
        EVIDENCE_PATH.parent.mkdir(parents=True, exist_ok=True)
        EVIDENCE_PATH.write_text(json.dumps(evidence, ensure_ascii=False, indent=2))


def test_t23_5_l_f_last_unit_queued_checkout():
    """Two consumers approve the last unit in a forced interleaving: success <= 1, stock never
    negative, the loser writes no order/receipt."""
    storage = PostgresStorage(PG_TEST_URL)
    retail = Retail(ROOT)
    tag = uuid4().hex[:8]
    sku = "AR-1301"
    a = Principal(actor_id=f"lf-a-{tag}", role="shopping", tenant_id=TENANT)
    b = Principal(actor_id=f"lf-b-{tag}", role="shopping", tenant_id=TENANT)
    evidence = {"case": "last_unit_queued_checkout", "tag": tag, "sku": sku, "steps": []}
    original = _stock(storage, retail, sku)

    def record(step, **data):
        evidence["steps"].append({"step": step, **data})

    try:
        _set_stock(storage, retail, sku, 1)
        record("seed_stock", stock=_stock(storage, retail, sku), original=original)
        ca, da = _stage(storage, retail, a, "checkout", {"max_total_cents": 100000}, cart=sku)
        cb, db = _stage(storage, retail, b, "checkout", {"max_total_cents": 100000}, cart=sku)
        record("staged", a_quote=da["proposal"]["expected_versions"],
               b_quote=db["proposal"]["expected_versions"])
        ctx, conn = _row_lock(storage, "inventory", sku)
        results = _race_queued(storage, [(ca, da), (cb, db)], lambda: _commit(ctx))
        ra, rb = results
        record("race_results", a=ra, b=rb)
        successes = [r for r in results if r["ok"]]
        assert len(successes) <= 1, f"both consumers bought the last unit: {ra} {rb}"
        final_stock = _stock(storage, retail, sku)
        assert final_stock >= 0, f"negative stock {final_stock}"
        assert final_stock == 1 - len(successes)
        receipts = _receipt_count(storage, da["proposal_id"], db["proposal_id"])
        orders = len(_orders(storage, retail, a)) + len(_orders(storage, retail, b))
        assert receipts == len(successes), f"receipt count {receipts} != successes {len(successes)}"
        assert orders == len(successes), (orders, successes)
        record("after", stock=final_stock, receipts=receipts, orders=orders)
        _save_evidence(evidence)
    finally:
        _cleanup(storage, tag, None)
        _restore_stock(storage, retail, {sku: original})


def test_t23_5_l_f_same_family_variant_writes_do_not_lose_updates():
    """Two concurrent merchant restocks on sibling variants share one product root: both stock
    deltas persist and the shared root body stays consistent with the inventory rows."""
    storage = PostgresStorage(PG_TEST_URL)
    retail = Retail(ROOT)
    tag = uuid4().hex[:8]
    v1, v2 = "AR-1008-12LB", "AR-1008-15LB"
    m1 = Principal(actor_id=f"lf-m1-{tag}", role="merchant", tenant_id=TENANT)
    m2 = Principal(actor_id=f"lf-m2-{tag}", role="merchant", tenant_id=TENANT)
    originals = {v1: _stock(storage, retail, v1), v2: _stock(storage, retail, v2)}
    try:
        # Materialize the shared root + variant inventory rows (zero-delta writes) so the
        # control connection can row-lock the root both writers will UPDATE.
        with storage.connection(write=True) as conn:
            store, merchant = retail.snapshot(conn)
            retail._stock_change(conn, store, merchant, v1, 0)
            retail._stock_change(conn, store, merchant, v2, 0)
        c1, d1 = _stage(storage, retail, m1, "manage_inventory",
                        {"items": [{"listing_id": v1, "action": "restock", "quantity": 5}]})
        c2, d2 = _stage(storage, retail, m2, "manage_inventory",
                        {"items": [{"listing_id": v2, "action": "restock", "quantity": 7}]})
        ctx, conn = _row_lock(storage, "product", "AR-1008")
        r1, r2 = _race_queued(storage, [(c1, d1), (c2, d2)], lambda: _commit(ctx))
        assert r1["ok"] and r2["ok"], (r1, r2)
        with storage.connection() as conn:
            store, merchant = retail.snapshot(conn)
            after1 = merchant._state_row(v1)["stock"]
            after2 = merchant._state_row(v2)["stock"]
            root = store.products["AR-1008"]
            root_flags = {variant.product_id: variant.in_stock for variant in root.variants}
        assert after1 == originals[v1] + 5, (originals[v1], after1, r1, r2)
        assert after2 == originals[v2] + 7, (originals[v2], after2, r1, r2)
        # Lost root update: a sibling's in_stock flag in the shared root body lags its inventory row.
        for variant_id, flag in root_flags.items():
            assert flag == (merchant_stock(storage, retail, variant_id) > 0), (variant_id, flag)
    finally:
        _cleanup(storage, tag, None)
        _restore_stock(storage, retail, originals)


def merchant_stock(storage, retail, sku):
    return _stock(storage, retail, sku)


def test_t23_5_l_f_price_change_between_validation_and_effect_is_zero_effect():
    """A merchant price change commits between the checkout's expected-version snapshot and its
    effect. With the unified lock acquired BEFORE the live re-read, the old approval must be
    rejected stale_state with zero orders/receipts (deterministic queued interleaving)."""
    storage = PostgresStorage(PG_TEST_URL)
    retail = Retail(ROOT)
    tag = uuid4().hex[:8]
    sku = "AR-1301"
    shopper = Principal(actor_id=f"lf-p-{tag}", role="shopping", tenant_id=TENANT)
    merchant_p = Principal(actor_id=f"lf-pm-{tag}", role="merchant", tenant_id=TENANT)
    try:
        control, draft = _stage(storage, retail, shopper, "checkout",
                                {"max_total_cents": 100000}, cart=sku)
        today = date.today()
        mcontrol, mdraft = _stage(storage, retail, merchant_p, "manage_promotion", {"items": [{
            "listing_ids": [sku], "name": f"lf-flash-{tag}", "discount_pct": 50,
            "starts": today.isoformat(), "ends": (today + timedelta(days=1)).isoformat(),
        }]})
        # Both writers UPDATE this inventory row (checkout decrements it; promotion apply
        # re-writes all variant inventory rows), so it forces the queued interleaving.
        # Merchant queues FIRST so its price change commits before the shopper re-reads.
        ctx, conn = _row_lock(storage, "inventory", sku)
        rmerch, rshop = _race_queued(storage, [(mcontrol, mdraft), (control, draft)], lambda: _commit(ctx))
        assert rmerch["ok"], rmerch
        assert not rshop["ok"] and rshop["reason"] == "stale_state", rshop
        assert _orders(storage, retail, shopper) == []
        assert _receipt_count(storage, draft["proposal_id"]) == 0
    finally:
        _cleanup(storage, tag, None)


def test_t23_5_l_f_shortage_and_checkout_serialize_on_same_lock():
    """simulate_shortage (direct inventory write) and checkout share the same critical section:
    a shortage committed between quote and effect invalidates the old approval (zero effect)."""
    storage = PostgresStorage(PG_TEST_URL)
    retail = Retail(ROOT)
    events = RetailEvents(storage, retail)
    tag = uuid4().hex[:8]
    sku = "AR-1301"
    shopper = Principal(actor_id=f"lf-s-{tag}", role="shopping", tenant_id=TENANT)
    merchant_p = Principal(actor_id=f"lf-sm-{tag}", role="merchant", tenant_id=TENANT)
    original = _stock(storage, retail, sku)
    try:
        _set_stock(storage, retail, sku, max(original, 2))
        control, draft = _stage(storage, retail, shopper, "checkout",
                                {"max_total_cents": 100000}, cart=sku)
        events.simulate_shortage(merchant_p, sku, 0)
        with pytest.raises(Rejected, match="stale_state"):
            control.decide(draft["proposal_id"], draft["digest"], True)
        assert _orders(storage, retail, shopper) == []
        assert _receipt_count(storage, draft["proposal_id"]) == 0
    finally:
        _cleanup(storage, tag, None)
        _restore_stock(storage, retail, {sku: original})
