"""Examine a real Medusa write interrupted before the PostgreSQL receipt."""

import argparse
import asyncio
import json
import multiprocessing
import os
import signal
import time
from pathlib import Path
from uuid import uuid4

import httpx

from cartremedy.adapters.medusa import MedusaAdapter
from cartremedy.durable import PgJobQueue
from cartremedy.governance import Controller
from cartremedy.runtime.loop import ToolCall
from cartremedy.runtime.state import Principal
from cartremedy.storage.postgres import PostgresStorage

URL = "http://127.0.0.1:9000"
ACTOR = Principal(actor_id="r1-medusa", role="merchant", tenant_id="acme-retail")


def crash_after_write(dsn, token, location, proposal, digest, task_id, pipe):
    class InterruptedAdapter(MedusaAdapter):
        def update_inventory_level(self, inventory_item_id, stocked_quantity):
            result = super().update_inventory_level(inventory_item_id, stocked_quantity)
            pipe.send(result)
            os.kill(os.getpid(), signal.SIGKILL)

    storage = PostgresStorage(dsn)
    job = PgJobQueue(storage).claim_next("r1-crash", ttl_seconds=3)
    assert job.task_id == task_id
    adapter = InterruptedAdapter(URL, publishable_key="", admin_token=token, location_id=location)
    Controller(storage, adapter.registry(), ACTOR, task_id).decide(proposal, digest, True, job=job)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("evidence", type=Path)
    args = parser.parse_args()
    dsn = os.environ["CARTREMEDY_DATABASE_URL"]
    storage = PostgresStorage(dsn)
    queue = PgJobQueue(storage)
    with httpx.Client(base_url=URL, trust_env=False, timeout=15) as api:
        response = api.post("/auth/user/emailpass", json={
            "email": os.environ.get("CARTREMEDY_MEDUSA_TEST_EMAIL", "admin@cartremedy.local"),
            "password": os.environ["CARTREMEDY_MEDUSA_TEST_PASSWORD"],
        })
        response.raise_for_status()
        token = response.json()["token"]
        api.headers["Authorization"] = f"Bearer {token}"
        location = api.get("/admin/stock-locations").json()["stock_locations"][0]["id"]
        response = api.post("/admin/inventory-items", json={"sku": f"CART-REMEDY-R1-{uuid4().hex}"})
        response.raise_for_status()
        item = response.json()["inventory_item"]["id"]
        response = api.post(f"/admin/inventory-items/{item}/location-levels",
                            json={"location_id": location, "stocked_quantity": 11})
        response.raise_for_status()
        adapter = MedusaAdapter(URL, publishable_key="", admin_token=token, location_id=location)
        before = adapter.get_inventory_level(item)["stocked_quantity"]
        session = storage.create_session(ACTOR, "full")
        task = storage.create_task(session.id, ACTOR)
        task = storage.checkpoint(task.model_copy(update={"status": "running"}), ACTOR, uuid4().hex, "turn_started")
        control = Controller(storage, adapter.registry(), ACTOR, task.id)
        draft = asyncio.run(control.invoke(ToolCall(
            call_id="r1-medusa", name="medusa_update_inventory",
            arguments={"inventory_item_id": item, "stocked_quantity": 19},
            task_id=task.id, revision=task.revision,
        ), publish_for_host=True))
        proposal_id, digest = draft["proposal_id"], draft["digest"]
        queue.enqueue(task.id, session.id, dedup_key=proposal_id, task_revision=task.revision,
                      input_data={"kind": "apply_proposal"})
        ctx = multiprocessing.get_context("spawn")
        reader, writer = ctx.Pipe(duplex=False)
        child = ctx.Process(target=crash_after_write, args=(dsn, token, location, proposal_id, digest, task.id, writer))
        child.start()
        child.join(timeout=20)
        if child.is_alive():
            child.kill()
            child.join()
        assert child.exitcode == -signal.SIGKILL and reader.poll(1)
        assert reader.recv()["stocked_quantity"] == 19
        with storage.connection() as conn:
            assert conn.execute("SELECT id FROM receipts WHERE proposal_id = ?", (proposal_id,)).fetchone() is None
        after_interrupt = adapter.get_inventory_level(item)["stocked_quantity"]
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            if queue.requeue_expired_running():
                break
            time.sleep(0.1)
        job = queue.claim_next("r1-recovery")
        assert job is not None and job.fencing_epoch == 2

        writes_on_recovery = []

        def observe(request):
            if request.method != "GET":
                writes_on_recovery.append(request.method)

        class ObservedAdapter(MedusaAdapter):
            def _client(self, role):
                client = super()._client(role)
                client.event_hooks["request"].append(observe)
                return client

        recovery = ObservedAdapter(URL, publishable_key="", admin_token=token, location_id=location)
        result = Controller(storage, recovery.registry(), ACTOR, task.id).decide(proposal_id, digest, True, job=job)
        after_recovery = adapter.get_inventory_level(item)["stocked_quantity"]
        assert result["status"] == "effect_unknown" and result["manual_action_required"]
        assert (before, after_interrupt, after_recovery) == (11, 19, 19) and not writes_on_recovery
        with storage.connection() as conn:
            assert conn.execute("SELECT id FROM receipts WHERE proposal_id = ?", (proposal_id,)).fetchone() is None
        args.evidence.write_text(json.dumps({
            "inventory_item": item, "before": before, "after_interrupt": after_interrupt,
            "after_recovery": after_recovery, "remote_write_requests": 1, "writes_on_recovery": writes_on_recovery,
            "process_exit": child.exitcode, "takeover_epoch": job.fencing_epoch, "recovery": result["status"],
            "manual_action_required": result["manual_action_required"], "receipt_present": False,
        }, indent=2) + "\n")


if __name__ == "__main__":
    main()
