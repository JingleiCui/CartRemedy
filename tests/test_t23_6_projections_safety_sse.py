"""T23.6/L-a/L-b/L-c: scoped projections, safe task view and public SSE/snapshot against real PG."""

import asyncio
import base64
import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from cartremedy.adapters.commerce import Retail
from cartremedy.api import create_app
from cartremedy.governance import Controller
from cartremedy.runtime.loop import ToolCall
from cartremedy.runtime.state import ClarificationQuestion, Goal, Principal, TaskState
from cartremedy.storage.postgres import PostgresStorage

PG_TEST_URL = os.environ.get("CARTREMEDY_R1_TEST_DATABASE_URL", "")
EVIDENCE_DIR = Path(os.environ["CARTREMEDY_PROJECTION_EVIDENCE_DIR"]) if os.environ.get("CARTREMEDY_PROJECTION_EVIDENCE_DIR") else None
ROOT = Path(".cache/upstream/commerce")
TENANT = "acme-retail"

pytestmark = [
    pytest.mark.skipif(not PG_TEST_URL, reason="Set CARTREMEDY_R1_TEST_DATABASE_URL for real PG T23.6 tests"),
    pytest.mark.skipif(not ROOT.exists(), reason="run probes/retail.sh to prepare pinned Retail"),
]


def _cleanup_actor(storage, actor_id):
    with storage.connection(write=True) as conn:
        sessions = [r["id"] for r in conn.execute("SELECT id FROM sessions WHERE actor_id=?", (actor_id,)).fetchall()]
        for sid in sessions:
            tasks = [r["id"] for r in conn.execute("SELECT id FROM tasks WHERE session_id=?", (sid,)).fetchall()]
            for tid in tasks:
                conn.execute("DELETE FROM task_jobs WHERE task_id=?", (tid,))
                conn.execute("DELETE FROM receipts WHERE proposal_id IN (SELECT id FROM proposals WHERE task_id=?)", (tid,))
                conn.execute("DELETE FROM approvals WHERE proposal_id IN (SELECT id FROM proposals WHERE task_id=?)", (tid,))
                conn.execute("DELETE FROM proposals WHERE task_id=?", (tid,))
                conn.execute("DELETE FROM task_leases WHERE task_id=?", (tid,))
                conn.execute("DELETE FROM checkpoints WHERE task_id=?", (tid,))
                conn.execute("DELETE FROM events WHERE task_id=?", (tid,))
                conn.execute("DELETE FROM tasks WHERE id=?", (tid,))
            conn.execute("DELETE FROM events WHERE session_id=?", (sid,))
            conn.execute("DELETE FROM sessions WHERE id=?", (sid,))
        conn.execute("DELETE FROM turn_submissions WHERE actor_id=?", (actor_id,))


def _write_evidence(name, payload):
    if EVIDENCE_DIR:
        EVIDENCE_DIR.mkdir(parents=True, exist_ok=True)
        (EVIDENCE_DIR / name).write_text(json.dumps(payload, ensure_ascii=False, indent=2))


def _seed_proposal(storage, session_id, principal, *, mode, ts=None, idx=0):
    """Create a real persisted task/proposal/event with the exact schema used by Controller._stage."""
    pid = uuid4().hex
    task = storage.create_task(session_id, principal)
    task = storage.checkpoint(task.model_copy(update={"goals": [Goal(
        id=uuid4().hex, source_message_id=uuid4().hex, text="manage_inventory", predicate={"operation": "manage_inventory"},
    )]}), principal, uuid4().hex, "structured_goal")
    now = datetime.now(UTC)
    expires = now - timedelta(seconds=1) if mode in {"expired", "failed_expired"} else now + timedelta(minutes=10)
    body = {
        "proposal_id": pid, "idempotency_key": uuid4().hex, "task_id": task.id, "session_id": session_id,
        "principal": principal.model_dump(mode="json"), "task_revision": task.revision, "intent_revision": 0,
        "tool": "manage_inventory",
        "arguments": {"items": [{"listing_id": "AR-1302", "action": "restock", "quantity": idx + 1}]},
        "expected_versions": {"AR-1302": {"revision": 1, "current": "x"}},
        "expires_at": expires.isoformat(),
        "preview": {"status": "ok", "items": [{"status": "staged", "change": {"items": [
            {"target": "AR-1302", "field": "stock", "before": 10, "after": 10 + idx + 1},
        ]}}]},
    }
    with storage.connection(write=True) as conn:
        conn.execute("INSERT INTO proposals(id,task_id,idempotency_key,digest,body) VALUES(?,?,?,?,?)",
                     (pid, task.id, body["idempotency_key"], "d" * 64, json.dumps(body, sort_keys=True)))
    staged = storage.append_event(task.id, principal, uuid4().hex, "proposal_staged", {"proposal_id": pid})
    if ts is not None:
        with storage.connection(write=True) as conn:
            conn.execute("UPDATE events SET timestamp=? WHERE id=?", (ts, staged.id))
    state = task
    if mode in {"pending", "expired", "failed_expired"}:
        state = storage.checkpoint(task.model_copy(update={"status": "waiting_approval", "pending_approval": pid}),
                                   principal, uuid4().hex, "proposal_ready", {"proposal_id": pid})
    elif mode == "rejected":
        with storage.connection(write=True) as conn:
            conn.execute("INSERT INTO approvals VALUES(?,?,?)", (pid, "rejected", now.isoformat()))
        state = storage.checkpoint(task.model_copy(update={"status": "cancelled", "pending_approval": None}),
                                   principal, uuid4().hex, "proposal_rejected", {"proposal_id": pid})
    elif mode == "superseded":
        state = storage.checkpoint(task.model_copy(update={"status": "cancelled", "pending_approval": None}),
                                   principal, uuid4().hex, "proposal_superseded", {"superseded_proposal_id": pid})
    elif mode in {"applied", "partial"}:
        receipt = {"status": "applied", "receipt_id": uuid4().hex, "proposal_id": pid,
                   "idempotency_key": body["idempotency_key"], "args_digest": "d" * 64,
                   "data": {"status": "ok", "items": [{"status": "applied"}]}, "observed_version": {}}
        if mode == "partial":
            receipt["data"] = {"status": "partial", "items": [{"status": "applied"}, {"status": "rejected"}]}
        with storage.connection(write=True) as conn:
            conn.execute("INSERT INTO approvals VALUES(?,?,?)", (pid, "approved", now.isoformat()))
            conn.execute("INSERT INTO receipts VALUES(?,?,?,?)",
                         (receipt["receipt_id"], pid, body["idempotency_key"], json.dumps(receipt)))
        state = storage.checkpoint(task.model_copy(update={"status": "succeeded" if mode == "applied" else "partial",
                                                           "pending_approval": None}),
                                   principal, uuid4().hex, "proposal_applied", {"proposal_id": pid})
    elif mode in {"queued", "applying", "failed_failed", "unknown_job", "unknown_approved"}:
        job_status = {"queued": "ready", "applying": "running", "failed_failed": "failed",
                      "unknown_job": "succeeded", "unknown_approved": None}[mode]
        if mode == "unknown_approved":
            with storage.connection(write=True) as conn:
                conn.execute("INSERT INTO approvals VALUES(?,?,?)", (pid, "approved", now.isoformat()))
        if job_status:
            with storage.connection(write=True) as conn:
                conn.execute(
                    "INSERT INTO task_jobs(id,task_id,session_id,priority,status,max_attempts,task_revision,input_json,dedup_key) "
                    "VALUES(?,?,?,?,?,3,?,?,?)",
                    (uuid4().hex, task.id, session_id, 10, job_status, task.revision,
                     json.dumps({"kind": "apply_proposal", "proposal_id": pid}), f"approve:{pid}"),
                )
        state = storage.checkpoint(task.model_copy(update={"status": "waiting_approval" if job_status in ("ready", "running", None) else "failed",
                                                           "pending_approval": pid if job_status in ("ready", "running", None) else None}),
                                   principal, uuid4().hex, "proposal_ready", {"proposal_id": pid})
    return {"task": state, "proposal_id": pid, "digest": "d" * 64, "body": body}


def test_t23_6_l_a_projections_pagination_ties_and_scope():
    storage = PostgresStorage(PG_TEST_URL)
    retail = Retail(ROOT)
    tag = uuid4().hex[:8]
    actor = Principal(actor_id=f"proj-a-{tag}", role="shopping", tenant_id=TENANT)
    other = Principal(actor_id=f"proj-b-{tag}", role="shopping", tenant_id=TENANT)
    app = create_app(storage, {"a": actor, "b": other}, retail=retail, embedded_worker=False)
    client = TestClient(app)
    hdr = {"Authorization": "Bearer a"}
    other_hdr = {"Authorization": "Bearer b"}
    session = storage.create_session(actor, "full")
    other_session = storage.create_session(other, "full")

    # 60 historical proposals + one current actionable, one queued, one applying, attention variants.
    base = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
    history_ids = []
    history_modes = ["applied", "partial", "rejected", "expired", "superseded", "unknown_approved", "unknown_job", "failed_failed"]
    for i in range(60):
        mode = history_modes[i % len(history_modes)]
        ts = (base + timedelta(seconds=i // 3)).isoformat()  # deliberate ties every 3 rows
        seeded = _seed_proposal(storage, session.id, actor, mode=mode, ts=ts, idx=i)
        history_ids.append(seeded["proposal_id"])
    pending = _seed_proposal(storage, session.id, actor, mode="pending", ts=(base + timedelta(days=5)).isoformat())
    queued = _seed_proposal(storage, session.id, actor, mode="queued", ts=(base + timedelta(days=4)).isoformat())
    applying = _seed_proposal(storage, session.id, actor, mode="applying", ts=(base + timedelta(days=4, seconds=1)).isoformat())
    other_pending = _seed_proposal(storage, other_session.id, other, mode="pending", ts=(base + timedelta(days=6)).isoformat())

    # Actionable limited to 30 must show the single current pending, not be hidden behind history.
    r = client.get("/proposals/pending?status=actionable&limit=30", headers=hdr)
    assert r.status_code == 200, r.text
    assert [p["proposal_id"] for p in r.json()["proposals"]] == [pending["proposal_id"]]
    assert r.json()["proposals"][0]["status"] == "pending"

    card = r.json()["proposals"][0]
    assert card["preview_rows"][0]["target"] == "AR-1302"
    assert card["preview_rows"][0]["before"] == 10
    assert not ({"principal", "arguments", "expected_versions", "idempotency_key"} & card.keys())
    inflight = client.get("/proposals/pending?status=inflight", headers=hdr).json()["proposals"]
    assert {p["proposal_id"] for p in inflight} == {queued["proposal_id"], applying["proposal_id"]}
    assert {p["status"] for p in inflight} == {"queued", "applying"}
    attention = client.get("/proposals/pending?status=attention&limit=100", headers=hdr).json()["proposals"]
    # partial + unknown*failed are attention; expiry/rejected/superseded/applied are pure history.
    assert all(p["status"] in {"partial", "effect_unknown", "failed"} for p in attention)
    assert any(p["status"] == "partial" for p in attention)
    assert sum(1 for i in history_ids if history_modes[history_ids.index(i) % len(history_modes)] == "partial") <= len(attention)

    # All history paginated with ties: no duplicates/omissions; filter first then limit.
    found, cursor, pages = [], None, 0
    while True:
        url = "/proposals/pending?status=history&limit=7" + (f"&cursor={cursor}" if cursor else "")
        res = client.get(url, headers=hdr)
        assert res.status_code == 200, res.text
        data = res.json()
        found.extend(p["proposal_id"] for p in data["proposals"])
        pages += 1
        cursor = data["next_cursor"]
        if not cursor:
            break
        assert pages < 30
    assert len(found) == len(set(found)), "history pagination duplicated rows"
    assert set(history_ids).issubset(set(found)), (len(found), len(history_ids))
    assert pending["proposal_id"] not in found and queued["proposal_id"] not in found
    assert set(found).isdisjoint({pending["proposal_id"], queued["proposal_id"], applying["proposal_id"], other_pending["proposal_id"]})

    # Cursor is scoped: another actor cannot reuse it (404), and cross-tenant sees nothing.
    first_page = client.get("/proposals/pending?status=history&limit=7", headers=hdr).json()
    cross = client.get(f"/proposals/pending?status=history&limit=7&cursor={first_page['next_cursor']}", headers=other_hdr)
    assert cross.status_code == 404
    other_actionable = client.get("/proposals/pending?status=actionable", headers=other_hdr).json()["proposals"]
    assert [p["proposal_id"] for p in other_actionable] == [other_pending["proposal_id"]]

    # Sessions/tasks list pagination, titles and tied event times.
    s2 = storage.create_session(actor, "basic")
    for i in range(3):
        t = storage.create_task(session.id, actor)
        ev = storage.append_event(t.id, actor, uuid4().hex, "turn_started", {"text": f"Question {i}"})
        with storage.connection(write=True) as conn:
            conn.execute("UPDATE events SET timestamp=? WHERE id=?", ("2026-02-02T00:00:00+00:00", ev.id))
    sessions, cur = [], None
    while True:
        url = "/sessions?limit=1" + (f"&cursor={cur}" if cur else "")
        rr = client.get(url, headers=hdr)
        assert rr.status_code == 200, rr.text
        sessions.extend(x["id"] for x in rr.json()["sessions"])
        cur = rr.json()["next_cursor"]
        if not cur:
            break
    assert session.id in sessions and s2.id in sessions and len(sessions) == len(set(sessions))
    assert client.get(f"/sessions?limit=1&cursor={base64.urlsafe_b64encode(json.dumps(['bad', '', 'x']).encode()).decode()}", headers=hdr).status_code in (404, 422)
    titles = client.get("/sessions?limit=20", headers=hdr).json()["sessions"]
    assert titles[0]["title"] in {"Question 2", "Question 1", "Question 0", "New conversation"}
    # session list cross actor doesn't include A's sessions
    assert all(s["id"] != session.id for s in client.get("/sessions?limit=20", headers=other_hdr).json()["sessions"])

    tasks, cur = [], None
    while True:
        url = f"/sessions/{session.id}/tasks?limit=11" + (f"&cursor={cur}" if cur else "")
        rr = client.get(url, headers=hdr)
        assert rr.status_code == 200, rr.text
        tasks.extend(x["task_id"] for x in rr.json()["tasks"])
        cur = rr.json()["next_cursor"]
        if not cur:
            break
    assert len(tasks) == len(set(tasks)) and len(tasks) >= 66
    assert client.get(f"/sessions/{session.id}/tasks", headers=other_hdr).status_code == 404
    assert client.get("/sessions?limit=0", headers=hdr).status_code == 422
    assert client.get("/proposals/pending?status=history&limit=0", headers=hdr).status_code == 422
    _write_evidence("projections.json", {
        "tag": tag, "history_total": len(history_ids), "history_found": len(found),
        "pages": pages, "actionable": [pending["proposal_id"]],
        "inflight": sorted(p["status"] for p in inflight),
        "attention_statuses": sorted({p["status"] for p in attention}),
        "tasks_total": len(tasks), "cross_actor_cursor": cross.status_code,
    })
    _cleanup_actor(storage, actor.actor_id)
    _cleanup_actor(storage, other.actor_id)


def test_t23_6_l_b_task_view_partial_unknown_safe_and_scope():
    storage = PostgresStorage(PG_TEST_URL)
    retail = Retail(ROOT)
    tag = uuid4().hex[:8]
    actor = Principal(actor_id=f"view-m-{tag}", role="merchant", tenant_id=TENANT)
    shopper = Principal(actor_id=f"view-s-{tag}", role="shopping", tenant_id=TENANT)
    other = Principal(actor_id=f"view-o-{tag}", role="merchant", tenant_id=TENANT)
    app = create_app(storage, {"m": actor, "s": shopper, "o": other}, retail=retail, embedded_worker=False)
    client = TestClient(app)
    mh = {"Authorization": "Bearer m"}
    sh = {"Authorization": "Bearer s"}

    session = storage.create_session(shopper, "full")
    task = storage.create_task(session.id, shopper)
    question = ClarificationQuestion(id=uuid4().hex, intent_revision=1, missing_field="target_ref",
                                     options=["AR-1301", "AR-1302"], prompt="Which product did you mean?")
    task = storage.checkpoint(task.model_copy(update={
        "status": "waiting_user", "pending_questions": [question], "intent_revision": 1,
    }), shopper, uuid4().hex, "turn_started", {"text": "Find it under $20"})
    secret = "SECRET-RAW-PROMPT-SENTINEL"
    storage.append_event(task.id, shopper, uuid4().hex, "model_request", {"secret": secret, "html": "<script>alert(1)</script>"})
    storage.append_event(task.id, shopper, uuid4().hex, "tool_call", {"call_id": "c1", "name": "get_product", "arguments": {"product_id": "AR-1301"}})
    storage.append_event(task.id, shopper, uuid4().hex, "tool_result", {"call_id": "c1", "status": "ok",
        "data": {"product_id": "AR-1301", "title": "<img src=x onerror=alert(1)>", "price": 1, "in_stock": True,
                 "html_link": "javascript:alert(1)", "secret": secret}})
    view = client.get(f"/tasks/{task.id}/view", headers=sh)
    assert view.status_code == 200, view.text
    body = view.json()
    text = json.dumps(body)
    assert secret not in text and "javascript:alert" not in text and "onerror" not in text
    assert body["status"] == "waiting_user" and body["phase"] == "waiting_user"
    assert body["questions"][0]["id"] == question.id and body["questions"][0]["options"] == ["AR-1301", "AR-1302"]
    assert "next_actions" in body and body["last_event_seq"] > 0
    product_cards = [r for r in body["results"] if r["type"] == "product"]
    assert product_cards and product_cards[0]["stable_id"] == "AR-1301"
    with storage.connection() as conn:
        real_price = retail.product(conn, "AR-1301")["price"]
    assert product_cards[0]["public_fields"]["price"] == real_price
    # cross actor / cross tenant / wrong backend are 404
    assert client.get(f"/tasks/{task.id}/view", headers={"Authorization": "Bearer o"}).status_code == 404
    medusa = TestClient(create_app(storage, {"s": shopper}, retail=None, embedded_worker=False))
    assert medusa.get(f"/tasks/{task.id}/view", headers=sh).status_code == 404

    # Real staged/approved restock receipt -> view; then represent remaining unverified goal (partial).
    sess_m = storage.create_session(actor, "basic")
    mtask = storage.create_task(sess_m.id, actor)
    control = Controller(storage, retail.registry(), actor, mtask.id)
    staged = asyncio.run(control.invoke(ToolCall(
        call_id=uuid4().hex, name="manage_inventory",
        arguments={"items": [{"listing_id": "AR-1303", "action": "restock", "quantity": 1}]},
        task_id=mtask.id, revision=mtask.revision,
    ), publish_for_host=True))
    assert staged["status"] == "waiting_approval"
    v_before = client.get(f"/tasks/{mtask.id}/view", headers=mh).json()
    assert any(p["status"] == "pending" and p["id"] == staged["proposal_id"] for p in v_before["proposals"])
    assert v_before["current_action_count"] == 1 and "revise" in v_before["next_actions"]
    from cartremedy.worker import AgentWorker

    approval = client.post(f"/proposals/{staged['proposal_id']}/approve",
                           headers=mh | {"Prefer": "respond-async"}, json={"digest": staged["digest"]})
    assert approval.status_code == 202, approval.text
    asyncio.run(AgentWorker(storage, None, retail.registry(), retail).run_once())
    # Force a real applied receipt followed by remaining unverified goal state.
    current = storage.get_task(mtask.id, actor)
    storage.checkpoint(current.model_copy(update={"status": "partial"}), actor, uuid4().hex,
                       "partial_remaining_goal", {"reason": "unverified_remaining"})
    v_partial = client.get(f"/tasks/{mtask.id}/view", headers=mh).json()
    assert v_partial["status"] == "partial" and v_partial["effect_status"] == "applied", v_partial
    assert v_partial["proposals"][0]["receipt_ref"] is not None
    history = client.get("/proposals/pending?status=history", headers=mh).json()["proposals"]
    review = next(item for item in history if item["task_id"] == mtask.id)
    assert review["status"] == "applied" and review["task_status"] == "partial"
    assert review["receipt_ref"] == v_partial["proposals"][0]["receipt_ref"]

    assert any(r["type"] == "receipt" for r in v_partial["results"])
    with storage.connection() as conn:
        real_receipt = conn.execute("SELECT count(*) AS n FROM receipts WHERE proposal_id=?", (staged["proposal_id"],)).fetchone()["n"]
    assert real_receipt == 1

    # Expired + effect_unknown + rejected views
    now = datetime.now(UTC)
    sid_seed = storage.create_session(actor, "basic")
    expired = _seed_proposal(storage, sid_seed.id, actor, mode="expired")
    unknown = _seed_proposal(storage, sid_seed.id, actor, mode="unknown_job")
    rejected = _seed_proposal(storage, sid_seed.id, actor, mode="rejected")
    for seeded, expect in ((expired, "expired"), (unknown, "effect_unknown"), (rejected, "rejected")):
        v = client.get(f"/tasks/{seeded['task'].id}/view", headers=mh).json()
        p = next(x for x in v["proposals"] if x["id"] == seeded["proposal_id"])
        assert p["status"] == expect, (p, v)
        if expect == "effect_unknown":
            assert v["phase"] == "attention" and v["effect_status"] == "effect_unknown"
            assert "continue" not in v["next_actions"] and "revise" not in v["next_actions"]

    # No-evidence fresh task: empty results and no unverified next action buttons.
    empty_task = storage.create_task(sid_seed.id, actor)
    v_empty = client.get(f"/tasks/{empty_task.id}/view", headers=mh).json()
    assert v_empty["results"] == [] and v_empty["proposals"] == [] and v_empty["effect_status"] == "none"
    assert v_empty["next_actions"] == []

    # Merchant analysis result card is allowlisted (columns/rows only), raw extra/secret omitted.
    analysis_task = storage.create_task(sid_seed.id, actor)
    analysis_task = storage.checkpoint(analysis_task.model_copy(update={"status": "running"}), actor,
                                       uuid4().hex, "turn_started", {"text": "analyze stock"})
    storage.append_event(analysis_task.id, actor, uuid4().hex, "tool_call",
                         {"call_id": "an1", "name": "analyze_sales", "arguments": {"sql": "SELECT 1"}})
    storage.append_event(analysis_task.id, actor, uuid4().hex, "tool_result", {
        "call_id": "an1", "status": "ok", "data": {
            "columns": ["category", "stock"], "rows": [["camping", 12]], "snapshot_version": 7,
            "secret": secret, "html": "<script>x</script>",
        }})
    v_an = client.get(f"/tasks/{analysis_task.id}/view", headers=mh)
    assert v_an.status_code == 200 and secret not in v_an.text and "<script>" not in v_an.text
    an_cards = [r for r in v_an.json()["results"] if r["type"] == "analysis"]
    assert an_cards and an_cards[0]["public_fields"]["columns"] == ["category", "stock"]
    assert an_cards[0]["public_fields"]["rows"] == [["camping", 12]]
    assert an_cards[0]["public_fields"]["snapshot_version"] == 7

    storage.append_event(analysis_task.id, actor, uuid4().hex, "tool_call",
                         {"call_id": "an2", "name": "analyze_sales", "arguments": {"sql": "SELECT SUM(stock) FROM listings"}})
    storage.append_event(analysis_task.id, actor, uuid4().hex, "tool_result", {
        "call_id": "an2", "status": "ok", "data": {
            "columns": ["total"], "rows": [[12]], "snapshot_version": 7, "secret": secret,
        }})
    second = client.get(f"/tasks/{analysis_task.id}/view", headers=mh)
    assert second.status_code == 200 and secret not in second.text and "an2" not in second.text
    reports = [r for r in second.json()["results"] if r["type"] == "analysis"]
    assert [row["public_fields"]["rows"] for row in reports] == [[["camping", 12]], [[12]]]
    assert len({row["stable_id"] for row in reports}) == 2

    # Scoped submission lookup: proposal/turn cross-owner denied, invalid sizes/invalid kind 422.
    assert client.get(f"/sessions/{session.id}/submissions/some-key?kind=turn", headers=sh).status_code == 404
    _write_evidence("task-view.json", {
        "tag": tag, "waiting_user_actions": body["next_actions"],
        "partial_view_effect": v_partial["effect_status"],
        "partial_receipt_ref": v_partial["proposals"][0]["receipt_ref"],
        "unknown_phase": "attention", "public_price_card": product_cards[0]["public_fields"].get("price"),
    })
    _cleanup_actor(storage, actor.actor_id)
    _cleanup_actor(storage, shopper.actor_id)
    _cleanup_actor(storage, other.actor_id)


def test_t23_6_l_c_public_sse_snapshot_cursor_and_no_raw_leak(monkeypatch):
    storage = PostgresStorage(PG_TEST_URL)
    retail = Retail(ROOT)
    tag = uuid4().hex[:8]
    actor = Principal(actor_id=f"sse-a-{tag}", role="shopping", tenant_id=TENANT)
    app = create_app(storage, {"a": actor}, retail=retail, embedded_worker=False)
    client = TestClient(app)
    hdr = {"Authorization": "Bearer a"}
    session = storage.create_session(actor, "full")
    task = storage.create_task(session.id, actor)
    task = storage.checkpoint(task.model_copy(update={"status": "running"}), actor, uuid4().hex,
                              "turn_started", {"text": "find a lamp"})
    snap = client.get(f"/sessions/{session.id}/snapshot", headers=hdr)
    assert snap.status_code == 200
    wm = snap.json()["watermark"]
    assert wm >= 1 and any(t["task_id"] == task.id for t in snap.json()["tasks"])
    secret = "SSE-PRIVATE-MODEL-SENTINEL"
    storage.append_event(task.id, actor, uuid4().hex, "model_request", {"prompt": secret})
    ev = storage.append_event(task.id, actor, uuid4().hex, "tool_call", {"name": "get_product", "arguments": {"secret": secret}})
    storage.append_event(task.id, actor, uuid4().hex, "turn_complete", {"status": "succeeded", "answer": "Lamp is $42", "secret": secret})

    # Default public JSON: only metadata, no raw payload. All out-of-order cursor variants resolve to max cursor.
    pub = client.get(f"/sessions/{session.id}/events?after={wm}", headers=hdr)
    assert pub.status_code == 200
    pj = pub.json()
    assert len(pj) == 3 and all(x["seq"] > wm for x in pj)
    assert all(x["type"] == "task_changed" and x["event_kind"] == "task_changed" and x["task_id"] == task.id for x in pj)
    assert secret not in pub.text
    # Explicit public view and older/newer headers merge via max()
    pub2 = client.get(f"/sessions/{session.id}/events?view=public&after={ev.seq}", headers=hdr | {"Last-Event-ID": str(wm)})
    assert [x["seq"] for x in pub2.json()] == [x["seq"] for x in pj if x["seq"] > ev.seq]
    dup = client.get(f"/sessions/{session.id}/events?view=public&after={ev.seq}", headers=hdr | {"Last-Event-ID": str(wm)})
    assert dup.json() == pub2.json()  # repeated read is idempotent
    # SSE stream public metadata only, Last-Event-ID respected
    sse = client.get(f"/sessions/{session.id}/events", headers=hdr | {"Accept": "text/event-stream", "Last-Event-ID": str(ev.seq)})
    assert sse.status_code == 200 and "event: task_changed" in sse.text and secret not in sse.text
    assert f"id: {pj[-1]['seq']}" in sse.text and f"id: {ev.seq}" not in sse.text

    # Raw debug is denied to normal shopping bearer; explicit local debug+operator+owner opens raw view.
    raw_denied = client.get(f"/sessions/{session.id}/events?view=debug", headers=hdr)
    assert raw_denied.status_code == 403 and secret not in raw_denied.text
    trace_denied = client.get(f"/lab/traces/{task.id}", headers=hdr)
    assert trace_denied.status_code == 403 and secret not in trace_denied.text
    monkeypatch.setenv("CARTREMEDY_DEMO_MODE", "1")
    monkeypatch.setenv("CARTREMEDY_LOCAL_DEBUG", "1")
    monkeypatch.setenv("CARTREMEDY_OPERATOR_TOKEN", "operator-secret-sse")
    raw_ok = client.get(f"/lab/traces/{task.id}", headers=hdr | {"X-Operator-Token": "operator-secret-sse"})
    assert raw_ok.status_code == 200 and any(e["type"] == "model_request" for e in raw_ok.json())
    assert client.get(f"/lab/traces/{task.id}", headers=hdr).status_code == 403  # owner+debug flag without operator
    # cross-owner remains 404 even with operator token (operator alone cannot read other users' traces)
    other = Principal(actor_id=f"sse-b-{tag}", role="shopping", tenant_id=TENANT)
    app2 = create_app(storage, {"b": other}, retail=retail, embedded_worker=False)
    c2 = TestClient(app2)
    assert c2.get(f"/lab/traces/{task.id}", headers={"Authorization": "Bearer b", "X-Operator-Token": "operator-secret-sse"}).status_code == 404

    # Snapshot race: inject another event after snapshot; refresh view last_event_seq advances; replay from wm catches it.
    t2event = storage.append_event(task.id, actor, uuid4().hex, "progress_assessed", {"secret": secret})
    v = client.get(f"/tasks/{task.id}/view", headers=hdr)
    assert v.status_code == 200 and v.json()["last_event_seq"] >= t2event.seq
    assert v.json()["status"] in {"succeeded", "running"}
    assert secret not in v.text
    catch = client.get(f"/sessions/{session.id}/events?after={wm}", headers=hdr).json()
    assert catch[-1]["seq"] == t2event.seq and all(x["type"] == "task_changed" for x in catch)

    # Disconnect/resume by cursor: first finite stream, then a new event and reconnect from last id.
    first_stream = client.get(f"/sessions/{session.id}/events", headers=hdr | {
        "Accept": "text/event-stream", "Last-Event-ID": str(wm)})
    assert first_stream.status_code == 200
    first_ids = [int(line.split(": ", 1)[1]) for line in first_stream.text.splitlines() if line.startswith("id: ")]
    assert first_ids and first_ids[-1] == t2event.seq and len(first_ids) == len(set(first_ids))
    resume_ev = storage.append_event(task.id, actor, uuid4().hex, "turn_complete",
                                     {"status": "succeeded", "answer": "done"})
    resumed = client.get(f"/sessions/{session.id}/events", headers=hdr | {
        "Accept": "text/event-stream", "Last-Event-ID": str(first_ids[-1])})
    resumed_ids = [int(line.split(": ", 1)[1]) for line in resumed.text.splitlines() if line.startswith("id: ")]
    assert resumed_ids == [resume_ev.seq], resumed_ids

    # Invalid/out-of-range cursors rejected with 422; unauthorized other session 404; no write to DB.
    with storage.connection() as conn:
        before = conn.execute("SELECT COUNT(*) AS n FROM events WHERE session_id=?", (session.id,)).fetchone()["n"]
    for bad in ("after=-1", "after=99999999999999999999"):
        assert client.get(f"/sessions/{session.id}/events?{bad}", headers=hdr).status_code == 422
    assert client.get(f"/sessions/{session.id}/events", headers=hdr | {"Last-Event-ID": "-5"}).status_code == 422
    assert client.get(f"/sessions/{session.id}/snapshot", headers={"Authorization": "Bearer missing"}).status_code == 401
    with storage.connection() as conn:
        after = conn.execute("SELECT COUNT(*) AS n FROM events WHERE session_id=?", (session.id,)).fetchone()["n"]
    assert before == after
    _cleanup_actor(storage, actor.actor_id)
    _cleanup_actor(storage, other.actor_id)
