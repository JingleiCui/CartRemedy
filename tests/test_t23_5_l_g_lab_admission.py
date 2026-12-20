"""Real PG Lab admission across independent API instances."""

from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

from fastapi.testclient import TestClient

from cartremedy.adapters.commerce import Retail
from cartremedy.api import create_app
from cartremedy.runtime.state import Principal
from cartremedy.storage.postgres import PostgresStorage
from test_t23_5_l_f_retail_write_lock import PG_TEST_URL, ROOT, pytestmark


def test_lab_capacity_replay_and_rollback(monkeypatch):
    from cartremedy.durable import PgJobQueue
    from cartremedy.lab_store import PgLabStore, digest

    storage = PostgresStorage(PG_TEST_URL)
    actors = {token: Principal(actor_id=uuid4().hex, role="merchant", tenant_id="acme-retail") for token in ("a", "b", "c")}
    ids = {token: [uuid4().hex, uuid4().hex] for token in actors}
    with storage.connection(write=True) as conn:
        for token, datasets in ids.items():
            for dataset in datasets:
                conn.execute(
                    "INSERT INTO lab_dataset_versions(tenant_id,owner_id,dataset_id,version,split,status,digest) "
                    "VALUES (?,?,?,1,'dev','draft',NULL)",
                    ("acme-retail", actors[token].actor_id, dataset),
                )
                conn.execute(
                    "INSERT INTO lab_cases(tenant_id,owner_id,dataset_id,version,case_id,source_task,source_revision,"
                    "input_json,fixture_json,fixture_digest,oracle_json,oracle_digest) VALUES (?,?,?,1,?,?,1,?,?,?,?,?)",
                    ("acme-retail", actors[token].actor_id, dataset, "case", uuid4().hex,
                     '{"text":"Read inventory"}', '{}', digest({}), '{}', digest({})),
                )
    for token, datasets in ids.items():
        for dataset in datasets:
            PgLabStore(storage).freeze_dataset(actors[token], dataset, 1)
    clients = [TestClient(create_app(storage, actors, provider=object(), retail=Retail(ROOT),
                                    embedded_worker=False), raise_server_exceptions=False) for _ in range(2)]

    def post(index, token, dataset, key):
        return clients[index].post("/lab/experiments", headers={"Authorization": f"Bearer {token}"},
                                   json={"dataset_id": dataset, "idempotency_key": key})

    with ThreadPoolExecutor(2) as pool:
        futures = [pool.submit(post, i, "a", dataset, f"test-key-{i}") for i, dataset in enumerate(ids["a"])]
        results = [future.result() for future in futures]
    assert sorted(result.status_code for result in results) == [202, 429]
    winner = next(i for i, result in enumerate(results) if result.status_code == 202)
    run = results[winner].json()["id"]
    second = post(0, "b", ids["b"][0], "test-key-b")
    assert second.status_code == 202
    second_run = second.json()["id"]
    assert post(1, "c", ids["c"][0], "test-key-c").status_code == 429
    assert post(1, "a", ids["a"][winner], f"test-key-{winner}").json()["id"] == run
    assert post(1, "a", ids["a"][1 - winner], f"test-key-{winner}").status_code == 409
    assert post(1, "c", ids["a"][winner], "foreign-key").status_code == 404
    with storage.connection(write=True) as conn:
        conn.execute("UPDATE lab_cases SET fixture_json='[]' WHERE dataset_id=?", (ids["c"][1],))
    invalid = post(0, "c", ids["c"][1], "tampered-key")
    assert invalid.status_code == 409 and invalid.json()["detail"] == "dataset_digest_mismatch"

    cancelled = clients[0].post(f"/lab/experiments/{run}/cancel", headers={"Authorization": "Bearer a"})
    assert cancelled.status_code == 200 and cancelled.json()["status"] == "cancelling"
    original = PgJobQueue._enqueue

    def fail_after_enqueue(*args, **kwargs):
        original(*args, **kwargs)
        raise RuntimeError("injected after enqueue")

    monkeypatch.setattr(PgJobQueue, "_enqueue", staticmethod(fail_after_enqueue))
    assert post(0, "c", ids["c"][0], "test-key-c").status_code == 500
    with storage.connection() as conn:
        assert conn.execute("SELECT count(*) AS n FROM sessions WHERE actor_id=?",
                            (actors["c"].actor_id,)).fetchone()["n"] == 0
        assert conn.execute("SELECT count(*) AS n FROM lab_runs WHERE owner_id=?",
                            (actors["c"].actor_id,)).fetchone()["n"] == 0
        row = conn.execute("SELECT t.status,j.status AS job_status FROM lab_runs r "
                           "JOIN tasks t ON t.id=r.control_task JOIN task_jobs j ON j.id=r.job_id WHERE r.id=?",
                           (run,)).fetchone()
        assert row["status"] == row["job_status"] == "cancelled"
    assert clients[0].post(f"/lab/experiments/{second_run}/cancel", headers={"Authorization": "Bearer b"}).status_code == 200
