"""T23.5/L-e real PG event, subscription and cancellation contracts."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
from uuid import uuid4

from fastapi.testclient import TestClient

from cartremedy.api import create_app
from cartremedy.adapters.commerce import Retail
from cartremedy.events import RetailEvents, persist_event
from cartremedy.runtime.state import Principal
from cartremedy.storage.postgres import PostgresStorage
from test_t23_5_l_f_retail_write_lock import PG_TEST_URL, ROOT, _stage, pytestmark


def test_subscription_identity_and_crossings():
    storage = PostgresStorage(PG_TEST_URL)
    retail = Retail(ROOT)
    events = RetailEvents(storage, retail)
    buyer = Principal(actor_id=uuid4().hex, tenant_id="acme-retail", role="shopping")
    other = buyer.model_copy(update={"actor_id": uuid4().hex})
    merchant = Principal(actor_id=uuid4().hex, tenant_id="acme-retail", role="merchant")
    tokens = {"buyer": buyer, "other": other}
    apps = [create_app(storage, tokens, retail=retail, embedded_worker=False) for _ in range(2)]
    sku = "AR-1301"
    path = "/retail/subscriptions"

    def change_price(cents):
        control, draft = _stage(storage, retail, merchant, "manage_pricing", {
            "items": [{"listing_id": sku, "new_price_cents": cents}],
        })
        assert control.decide(draft["proposal_id"], draft["digest"], True)["receipt_id"]
        with storage.connection() as conn:
            assert round(retail.product(conn, sku)["price"] * 100) == cents

    with closing(TestClient(apps[0])) as client, closing(TestClient(apps[1])) as second:
        stock = {"product_id": sku, "condition": "stock"}
        headers = {"Authorization": "Bearer buyer", "Idempotency-Key": "stock-alert"}
        with ThreadPoolExecutor(2) as pool:
            replies = list(pool.map(lambda api: api.post(path, headers=headers, json=stock), (client, second)))
        assert all(reply.status_code == 201 for reply in replies)
        sid = replies[0].json()["id"]
        assert replies[1].json()["id"] == sid
        assert client.post(path, headers=headers, json=stock).json()["id"] == sid
        assert client.post(path, headers=headers | {"Idempotency-Key": "second"}, json=stock).json()["id"] == sid
        assert client.post(path, headers=headers, json=stock | {"condition": "price", "max_cents": 4100}).status_code == 409
        assert client.delete(f"{path}/{sid}", headers={"Authorization": "Bearer other"}).status_code == 404

        change_price(4300)
        assert events.consume() == 0
        change_price(4200)
        with ThreadPoolExecutor(2) as pool:
            assert sum(pool.map(lambda _: events.consume(), range(2))) == 0
        assert events.notifications(buyer) == []

        price_headers = headers | {"Idempotency-Key": "price-alert"}
        price = client.post(path, headers=price_headers, json=stock | {"condition": "price", "max_cents": 4100})
        assert price.status_code == 201
        price_id = price.json()["id"]
        change_price(4100)
        with ThreadPoolExecutor(2) as pool:
            list(pool.map(lambda _: events.consume(), range(2)))
        assert len(events.notifications(buyer)) == 1
        with storage.connection(write=True) as conn:
            event = conn.execute(
                "SELECT id,kind,payload FROM business_events WHERE product_id=? ORDER BY seq DESC LIMIT 1", (sku,),
            ).fetchone()
            assert persist_event(conn, event["kind"], sku, json.loads(event["payload"]), event["id"]) == event["id"]
        assert events.consume() == 0
        change_price(4050)
        events.consume()
        assert len(events.notifications(buyer)) == 1
        change_price(4300)
        change_price(4100)
        events.consume()
        assert len(events.notifications(buyer)) == 2
        for _ in range(2):
            assert client.delete(f"{path}/{price_id}", headers=headers).status_code == 200
        change_price(4300)
        change_price(4100)
        events.consume()
        assert len(events.notifications(buyer)) == 2
        assert not events.notifications(other)
