"""Real PG admission of explicit continuations without consuming sibling tasks."""

import asyncio
from uuid import uuid4

import httpx

from cartremedy.adapters.commerce import Retail
from cartremedy.api import create_app
from cartremedy.runtime.state import ClarificationQuestion, Principal
from cartremedy.storage.postgres import PostgresStorage
from test_t23_5_l_f_retail_write_lock import PG_TEST_URL, ROOT, pytestmark


def _clear_jobs_for_actor(storage, principal):
    with storage.connection(write=True) as conn:
        conn.execute(
            "DELETE FROM task_jobs WHERE task_id IN (SELECT t.id FROM tasks t JOIN sessions s ON s.id=t.session_id WHERE s.actor_id=? AND s.tenant_id=?)",
            (principal.actor_id, principal.tenant_id),
        )


def test_async_new_turn_and_two_tabs_answer_one_parent():
    storage = PostgresStorage(PG_TEST_URL)
    actor = Principal(actor_id=uuid4().hex, role="shopping", tenant_id="acme-retail")
    retail = Retail(ROOT)
    session = storage.create_session(actor, "full")
    other_session = storage.create_session(actor, "full")
    parents = []
    for price in ("$20", "$40"):
        question = ClarificationQuestion(id=uuid4().hex, intent_revision=1, missing_field="target_ref",
                                         options=["AR-1301", "AR-1302"], prompt="Which product?")
        task = storage.create_task(session.id, actor)
        parents.append(storage.checkpoint(task.model_copy(update={
            "status": "waiting_user", "pending_questions": [question], "intent_revision": 1,
        }), actor, uuid4().hex, "turn_started", {"text": f"Find something under {price}"}))
    first, second = parents
    question = second.pending_questions[0]
    apps = [create_app(storage, {"buyer": actor}, provider=object(), retail=retail, embedded_worker=False)
            for _ in range(2)]

    async def verify():
        clients = [httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") for app in apps]
        try:
            async def send(index, sid, key, **fields):
                return await clients[index].post(f"/sessions/{sid}/turns", json=fields, headers={
                    "Authorization": "Bearer buyer", "Prefer": "respond-async", "Idempotency-Key": key,
                })
            created = await send(0, session.id, "unrelated", text="What are store hours?")
            assert created.status_code == 202 and created.json()["task"]["pending_questions"] == []
            payload = {"text": "AR-1301", "continue_task": second.id, "expected_parent_revision": second.revision,
                       "question_id": question.id, "question_revision": question.intent_revision}
            assert (await send(0, other_session.id, "foreign", **payload)).status_code == 404
            results = await asyncio.gather(*(send(index, session.id, f"answer-{index}", **payload) for index in range(2)))
            assert sorted(res.status_code for res in results) == [202, 409]
            winning_index = next(index for index, res in enumerate(results) if res.status_code == 202)
            child = results[winning_index].json()["task"]
            assert child["continues_task"] == second.id
            assert (await send(winning_index, session.id, f"answer-{winning_index}", **payload)).json()["task"]["id"] == child["id"]
            assert storage.get_task(first.id, actor).pending_questions[0].status == "open"
            assert storage.get_task(second.id, actor).pending_questions[0].status == "answered"
            headers = {"Authorization": "Bearer buyer"}
            snapshot = await clients[0].get(f"/sessions/{session.id}/snapshot", headers=headers)
            assert snapshot.status_code == 200, snapshot.text
            watermark = snapshot.json()["watermark"]
            storage.append_event(child["id"], actor, uuid4().hex, "model_request", {"secret": "private-model-sentinel"})
            streamed = await clients[1].get(f"/sessions/{session.id}/events", headers=headers | {
                "Accept": "text/event-stream", "Last-Event-ID": str(watermark),
            })
            assert "private-model-sentinel" not in streamed.text
            assert "event: task_changed" in streamed.text and child["id"] in streamed.text
            invalid = await clients[0].get(f"/sessions/{session.id}/events?after=-1", headers=headers)
            assert invalid.status_code == 422
        finally:
            await asyncio.gather(*(client.aclose() for client in clients))
    asyncio.run(verify())
    _clear_jobs_for_actor(storage, actor)


def test_strict_continuation_question_revision_and_accepted_apply():
    storage = PostgresStorage(PG_TEST_URL)
    actor = Principal(actor_id=uuid4().hex, role="shopping", tenant_id="acme-retail")
    merchant = Principal(actor_id=uuid4().hex, role="merchant", tenant_id="acme-retail")
    retail = Retail(ROOT)
    session = storage.create_session(actor, "full")
    msession = storage.create_session(merchant, "basic")
    app = create_app(storage, {"buyer": actor, "merch": merchant}, provider=object(), retail=retail, embedded_worker=False)
    # two open question tasks A and B, plus unrelated C
    tasks = []
    qs = []
    for price in (20, 40):
        q = ClarificationQuestion(id=uuid4().hex, intent_revision=1, missing_field="target_ref",
                                  options=["AR-1301", "AR-1302"], prompt=f"Under ${price}? Which product?")
        qs.append(q)
        t = storage.create_task(session.id, actor)
        t = storage.checkpoint(t.model_copy(update={"status": "waiting_user", "pending_questions": [q],
                                                    "intent_revision": 1}), actor, uuid4().hex,
                               "turn_started", {"text": f"Find under ${price}"})
        tasks.append(t)
    a, b = tasks
    qa, qb = qs

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
            h = {"Authorization": "Bearer buyer", "Prefer": "respond-async"}

            async def send(**fields):
                return await c.post(f"/sessions/{session.id}/turns", headers=h | {"Idempotency-Key": uuid4().hex}, json=fields)

            # stray continuation fields without parent rejected
            stray = await send(text="hi", question_id=qb.id, question_revision=1)
            assert stray.status_code == 409 and stray.json()["detail"] == "stale_parent"
            # stale revision and wrong question/revision
            assert (await send(text="AR-1301", continue_task=b.id, expected_parent_revision=b.revision - 1,
                               question_id=qb.id, question_revision=1)).status_code == 409
            rev = b.revision
            wrong_q = await send(text="AR-1301", continue_task=b.id, expected_parent_revision=rev,
                                 question_id=uuid4().hex, question_revision=1)
            assert wrong_q.status_code == 409 and wrong_q.json()["detail"] == "stale_question"
            wrong_rev = await send(text="AR-1301", continue_task=b.id, expected_parent_revision=rev,
                                   question_id=qb.id, question_revision=2)
            assert wrong_rev.status_code == 409 and wrong_rev.json()["detail"] == "stale_question"

            # Unrelated C (new async turn) inherits neither open questions nor hard constraints from A/B.
            created = await send(text="What are your store hours?", constraints={"usd_budget_cents": "1"})
            assert created.status_code == 202, created.text
            ctask = storage.get_task(created.json()["task"]["id"], actor)
            assert ctask.pending_questions == [] and ctask.continues_task is None
            assert all(x.predicate != {"operation": "manage_inventory"} for x in ctask.goals)

            # Answer B legally once; replay/old revision cannot double-consume; A stays open.
            payload = {"text": "AR-1301", "continue_task": b.id, "expected_parent_revision": rev,
                       "question_id": qb.id, "question_revision": 1}
            key = f"answer-b-{uuid4().hex}"
            first = await c.post(f"/sessions/{session.id}/turns", headers=h | {"Idempotency-Key": key}, json=payload)
            assert first.status_code == 202, first.text
            child = first.json()["task"]["id"]
            replay = await c.post(f"/sessions/{session.id}/turns", headers=h | {"Idempotency-Key": key}, json=payload)
            assert replay.status_code == 202 and replay.json()["task"]["id"] == child
            stale = await send(**payload)
            assert stale.status_code == 409 and stale.json()["detail"] in {"stale_parent", "stale_question"}
            assert storage.get_task(a.id, actor).pending_questions[0].status == "open"
            assert storage.get_task(b.id, actor).pending_questions[0].status == "answered"

            # Terminal/succeeded-like parent cannot be continued: approved apply accepted blocks supersede.
            mtask = storage.create_task(msession.id, merchant)
            staged = (await c.post(f"/sessions/{msession.id}/proposals",
                                   headers={"Authorization": "Bearer merch", "Idempotency-Key": uuid4().hex},
                                   json={"tool": "manage_inventory", "arguments": {
                                       "items": [{"listing_id": "AR-1302", "action": "restock", "quantity": 1}]}})).json()
            assert staged["status"] == "waiting_approval"
            appr = await c.post(f"/proposals/{staged['proposal_id']}/approve",
                                headers={"Authorization": "Bearer merch", "Prefer": "respond-async"},
                                json={"digest": staged["digest"]})
            assert appr.status_code == 202, appr.text
            mstate = storage.get_task(staged["task_id"], merchant)
            superseded = await c.post(f"/sessions/{msession.id}/turns",
                                      headers={"Authorization": "Bearer merch", "Prefer": "respond-async",
                                               "Idempotency-Key": uuid4().hex},
                                      json={"text": "Change my inventory restock amount", "continue_task": mstate.id,
                                            "expected_parent_revision": mstate.revision})
            assert superseded.status_code == 409 and superseded.json()["detail"] == "approval_accepted", superseded.text
            with storage.connection() as conn:
                job = conn.execute("SELECT status FROM task_jobs WHERE dedup_key=?", (f"approve:{staged['proposal_id']}",)).fetchone()
                pstate = conn.execute("SELECT state FROM tasks WHERE id=?", (mstate.id,)).fetchone()
            assert job["status"] == "ready"
            from cartremedy.runtime.state import TaskState
            still = TaskState.model_validate_json(pstate["state"])
            assert still.status == "waiting_approval" and still.pending_approval == staged["proposal_id"]

    asyncio.run(run())
    with storage.connection() as conn:
        jobs = conn.execute(
            "SELECT COUNT(*) AS n FROM task_jobs j JOIN tasks t ON t.id=j.task_id JOIN sessions s ON s.id=t.session_id "
            "WHERE s.actor_id=? AND j.status='ready' AND j.input_json::jsonb->>'kind'='turn'", (actor.actor_id,),
        ).fetchone()["n"]
        task_count = conn.execute(
            "SELECT COUNT(*) AS n FROM tasks t JOIN sessions s ON s.id=t.session_id WHERE s.actor_id=?",
            (actor.actor_id,),
        ).fetchone()["n"]
    assert jobs == 2  # only C and the legal B child queued; rejected/stale conflict attempts left no extra task
    assert task_count == 4  # A, B, unrelated C, one legal B child
    assert storage.get_task(a.id, actor).revision == a.revision
    _clear_jobs_for_actor(storage, actor)
    _clear_jobs_for_actor(storage, merchant)
