"""Durable Retail events, shopping notifications, and merchant incident investigation."""

from datetime import UTC, datetime
import json
from uuid import uuid4

from cartremedy.governance import Rejected, canonical


def persist_event(conn, kind, product_id, body, event_id=None):
    key = event_id or uuid4().hex
    payload = canonical(body)
    prior = conn.execute("SELECT kind, product_id, payload FROM business_events WHERE id=?", (key,)).fetchone()
    if prior:
        if (prior["kind"], prior["product_id"], prior["payload"]) != (kind, product_id, payload):
            raise Rejected("event_id_conflict")
        return key
    conn.execute("INSERT INTO business_events(id,kind,product_id,payload,created_at) VALUES (?,?,?,?,?)",
                 (key, kind, product_id, payload, datetime.now(UTC).isoformat()))
    return key


class RetailEvents:
    def __init__(self, storage, retail):
        self.storage = storage
        self.retail = retail

    def publish(self, conn, kind, product_id, event_id=None):
        from cartremedy.adapters.commerce import cents

        product = self.retail.product(conn, product_id)
        if product is None:
            raise Rejected("not_found")
        return persist_event(conn, kind, product["product_id"],
                             {"price_cents": cents(product["price"]), "in_stock": product["in_stock"]}, event_id)

    def subscribe(self, principal, product_id, condition, max_cents):
        self.retail._scope(principal, "shopping")
        if condition not in {"stock", "price"} or condition == "price" and (max_cents is None or max_cents < 0):
            raise Rejected("invalid_condition")
        with self.storage.connection(write=True) as conn:
            product = self.retail.product(conn, product_id)
            if product is None:
                raise Rejected("not_found")
            last_seq = conn.execute("SELECT COALESCE(MAX(seq), 0) FROM business_events").fetchone()[0]
            subscription_id = uuid4().hex
            conn.execute("INSERT INTO subscriptions VALUES (?,?,?,?,?,?,1,0)",
                         (subscription_id, principal.actor_id, product["product_id"], condition, max_cents, last_seq))
        return subscription_id

    def _owned(self, table, principal):
        self.retail._scope(principal, "shopping")
        with self.storage.connection() as conn:
            return [dict(row) for row in conn.execute(f"SELECT * FROM {table} WHERE owner = ? ORDER BY id",
                                                       (principal.actor_id,))]

    def subscriptions(self, principal):
        return self._owned("subscriptions", principal)

    def notifications(self, principal):
        return self._owned("notifications", principal)

    def cancel(self, principal, subscription_id):
        self.retail._scope(principal, "shopping")
        with self.storage.connection(write=True) as conn:
            result = conn.execute("UPDATE subscriptions SET active=0 WHERE id=? AND owner=? AND active=1",
                                  (subscription_id, principal.actor_id))
            return result.rowcount == 1

    def consume(self):
        created = 0
        with self.storage.connection(write=True) as conn:
            active = conn.execute("SELECT * FROM subscriptions WHERE active = 1").fetchall()
            for subscription in active:
                events = conn.execute(
                    "SELECT * FROM business_events WHERE seq > ? AND product_id = ? ORDER BY seq",
                    (subscription["last_seq"], subscription["product_id"]),
                )
                last_match = bool(subscription["last_match"])
                for event in events:
                    payload = json.loads(event["payload"])
                    hit = (payload["in_stock"] if subscription["condition"] == "stock"
                           else payload["price_cents"] <= subscription["max_cents"])
                    if hit and not last_match:
                        cursor = conn.execute(
                            "INSERT INTO notifications VALUES (?,?,?,?,?,?) ON CONFLICT DO NOTHING",
                            (uuid4().hex, subscription["id"], event["id"], subscription["owner"],
                             event["product_id"], event["payload"]),
                        )
                        created += cursor.rowcount
                    last_match = hit
                    conn.execute("UPDATE subscriptions SET last_seq=?, last_match=? WHERE id=?",
                                 (event["seq"], int(hit), subscription["id"]))
        return created

    def simulate_shortage(self, principal, product_id, stock):
        self.retail._scope(principal, "merchant")
        if not 0 <= stock <= 1000:
            raise Rejected("invalid_stock")
        with self.storage.connection(write=True) as conn:
            store, merchant = self.retail.snapshot(conn)
            product = store.product(product_id)
            if product is None or product.has_options:
                raise Rejected("not_found")
            current = merchant._state_row(product.product_id)["stock"]
            if stock >= current:
                raise Rejected("shortage_must_reduce_stock")
            self.retail._stock_change(conn, store, merchant, product.product_id, stock - current)
            event_id = self.publish(conn, "inventory_shortage", product.product_id)
        return event_id

    def incidents(self, principal):
        self.retail._scope(principal, "merchant")
        with self.storage.connection() as conn:
            return [dict(row) for row in conn.execute(
                "SELECT id, product_id, created_at FROM business_events WHERE kind='inventory_shortage' ORDER BY seq DESC"
            )]

    def investigate(self, principal, incident_id):
        with self.storage.connection() as conn:
            return self.read_incident(conn, self.retail, principal, incident_id)

    @staticmethod
    def read_incident(conn, retail, principal, incident_id=None):
        retail._scope(principal, "merchant")
        if incident_id in (None, "latest"):
            event = conn.execute(
                "SELECT * FROM business_events WHERE kind='inventory_shortage' ORDER BY seq DESC LIMIT 1"
            ).fetchone()
        else:
            event = conn.execute(
                "SELECT * FROM business_events WHERE id=? AND kind='inventory_shortage'", (incident_id,)
            ).fetchone()
        if not event:
            raise Rejected("not_found")
        store, merchant = retail.snapshot(conn)
        sku = event["product_id"]
        stock = merchant._state_row(sku)["stock"]
        affected = []
        for _, order in store._orders:
            projected = retail._order_view(conn, order)
            quantity = sum(item["quantity"] for item in projected["items"]
                           if item["product_id"] == sku and not item["aftercare"])
            if quantity and order.status in {"processing", "delayed"}:
                affected.append({"order_id": order.order_id, "status": order.status.value, "demand": quantity})
        demand = sum(order["demand"] for order in affected)
        return {
            "id": event["id"], "severity": "inventory_shortage", "product_id": sku, "stock": stock,
            "affected_orders": affected if stock < demand else [],
            "object_version": retail._revision(conn, "inventory", sku),
            "recommended_restock": max(0, demand - stock),
            "resolution": "investigate" if stock < demand else "stock_available",
        }
