from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from cartremedy.api import create_app
from cartremedy.runtime.state import Principal, TaskState
from cartremedy.storage import Conflict, Storage


SHOPPER = Principal(actor_id="consumer-alex", role="shopping", tenant_id="acme")
OTHER = Principal(actor_id="consumer-lee", role="shopping", tenant_id="acme")
MERCHANT = Principal(actor_id="operator", role="merchant", tenant_id="acme")


def test_http_sessions_bind_role_and_owner_server_side(tmp_path):
    storage = Storage(tmp_path / "state.db")
    client = TestClient(create_app(storage, {"alex": SHOPPER, "merchant": MERCHANT, "lee": OTHER}))
    assert client.post("/sessions", json={"profile": "basic"}).status_code == 401
    headers = {"Authorization": "Bearer alex"}
    assert client.post("/sessions", json={"role": "merchant"}, headers=headers).status_code == 422
    response = client.post("/sessions", json={"profile": "basic"}, headers=headers)
    assert response.status_code == 201
    session = response.json()
    assert session["principal"]["role"] == "shopping"
    for token in ("merchant", "lee"):
        assert client.get(f"/sessions/{session['id']}",
                          headers={"Authorization": f"Bearer {token}"}).status_code == 404
    assert client.get(f"/sessions/{session['id']}", headers=headers).json() == session


def test_reopens_checkpoint_and_filters_event_sequence(tmp_path):
    path = tmp_path / "state.db"
    storage = Storage(path)
    session = storage.create_session(SHOPPER)
    task = storage.create_task(session.id, SHOPPER)
    first_event = storage.append_event(task.id, SHOPPER, "evt-1", "start", {"text": "hello"})
    assert storage.append_event(task.id, SHOPPER, "evt-1", "start", {"text": "hello"}) == first_event
    with pytest.raises(Conflict):
        storage.append_event(task.id, SHOPPER, "evt-1", "start", {"text": "different"})
    updated = task.model_copy(update={"status": "running"})
    task = storage.checkpoint(updated, SHOPPER, "evt-2", "state_changed")
    assert task.revision == 1

    restarted = Storage(path)
    assert restarted.get_task(task.id, SHOPPER) == task
    assert restarted.get_checkpoint(task.id, SHOPPER) == task
    assert restarted.get_task(task.id, OTHER) is None
    assert [(e.seq, e.id) for e in restarted.events(session.id, SHOPPER, after=1)] == [(2, "evt-2")]


def test_duplicate_event_conflict_rolls_back_checkpoint(tmp_path):
    storage = Storage(tmp_path / "state.db")
    session = storage.create_session(SHOPPER)
    task = storage.create_task(session.id, SHOPPER)
    storage.append_event(task.id, SHOPPER, "duplicate", "start", {})
    updated = TaskState.model_validate(task.model_dump() | {"status": "running"})

    with pytest.raises(Conflict):
        storage.checkpoint(updated, SHOPPER, "duplicate", "checkpoint")
    assert storage.get_task(task.id, SHOPPER) == task
    assert storage.get_checkpoint(task.id, SHOPPER) is None


def test_concurrent_stale_writers_cannot_both_checkpoint(tmp_path):
    storage = Storage(tmp_path / "state.db")
    session = storage.create_session(MERCHANT)
    task = storage.create_task(session.id, MERCHANT)
    updated = task.model_copy(update={"status": "running"})

    def attempt(event_id):
        try:
            storage.checkpoint(updated, MERCHANT, event_id, "started")
        except Conflict:
            return False
        return True

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(attempt, ["one", "two"])) == [False, True]
    assert [event.seq for event in storage.events(session.id, MERCHANT)] == [1]


def test_turn_uses_server_runtime_and_persists_results(tmp_path):
    from cartremedy.runtime.provider import ModelResponse

    class FixedProvider:
        async def complete(self, request):
            return ModelResponse(content="I can help with your request.", input_tokens=10, output_tokens=8)

    storage = Storage(tmp_path / "state.db")
    client = TestClient(create_app(storage, {"alex": SHOPPER, "lee": OTHER}, provider=FixedProvider()))
    headers = {"Authorization": "Bearer alex"}
    session = client.post("/sessions", json={}, headers=headers).json()
    path = f"/sessions/{session['id']}/turns"
    assert client.post(path, json={"text": "hello"}, headers={"Authorization": "Bearer lee"}).status_code == 404
    response = client.post(path, json={"text": "hello"}, headers=headers)
    assert response.status_code == 201
    result = response.json()
    assert result["result"]["status"] == "partial"
    assert "I can help" in result["result"]["answer"]
    task_id = result["task"]["id"]
    assert Storage(storage.path).get_task(task_id, SHOPPER).status == "partial"
    events = storage.events(session["id"], SHOPPER)
    assert [event.type for event in events] == ["turn_started", "turn_context", "model_request", "model_response", "turn_complete"]


def test_confirmed_memory_is_available_in_later_full_session_and_deletion_takes_effect(tmp_path):
    from cartremedy.context import Memory
    from cartremedy.runtime.provider import ModelResponse

    class CapturingProvider:
        def __init__(self):
            self.prompts = []

        async def complete(self, request):
            self.prompts.append(request.messages[0]["content"])
            return ModelResponse(content="Hello")

    storage = Storage(tmp_path / "state.db")
    provider = CapturingProvider()
    memory = Memory(storage)
    client = TestClient(create_app(storage, {"alex": SHOPPER, "lee": OTHER}, provider=provider))
    memory.save(SHOPPER, "color", "navy", source="user", confirmed=True)

    def turn(token):
        auth = {"Authorization": f"Bearer {token}"}
        session = client.post("/sessions", json={"profile": "full"}, headers=auth).json()
        assert client.post(f"/sessions/{session['id']}/turns", json={"text": "Hello"}, headers=auth).status_code == 201

    turn("alex")
    turn("lee")
    memory.delete(SHOPPER, "color")
    turn("alex")
    assert "navy" in provider.prompts[0]
    assert "navy" not in provider.prompts[1]
    assert "navy" not in provider.prompts[2]


def test_inferred_conflict_requests_clarification_without_an_extra_model_call(tmp_path):
    from cartremedy.runtime.provider import ModelResponse

    class CountingProvider:
        calls = 0

        async def complete(self, request):
            self.calls += 1
            return ModelResponse(content="What would you like to find?")

    storage = Storage(tmp_path / "state.db")
    provider = CountingProvider()
    client = TestClient(create_app(storage, {"alex": SHOPPER}, provider=provider))
    headers = {"Authorization": "Bearer alex"}
    session = client.post("/sessions", json={}, headers=headers).json()
    endpoint = f"/sessions/{session['id']}/turns"
    assert client.post(endpoint, headers=headers, json={"text": "Keep it under $50.",
                                                       "constraints": {"budget": "USD 50 max"}}).status_code == 201
    result = client.post(endpoint, headers=headers, json={"text": "Show alternatives.",
                                                          "inferred_constraints": {"budget": "USD 100 max"}}).json()
    assert result["result"]["status"] == "waiting_user"
    assert result["task"]["constraints"][0]["text"] == "USD 50 max"
    assert provider.calls == 1
