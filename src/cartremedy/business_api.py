"""Host-only Retail actions. These routes are never presented as model tools."""

from contextlib import contextmanager
import json
from typing import Literal
from uuid import uuid4

from fastapi import Header, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from .context import Memory
from .events import RetailEvents
from .governance import Controller, Rejected
from .runtime.loop import ToolCall
from .runtime.state import Goal


class StrictRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CartUpdate(StrictRequest):
    quantity: int = Field(ge=0, le=100, strict=True)
    expected_revision: int | None = Field(default=None, ge=0, strict=True)


class SubscriptionRequest(StrictRequest):
    product_id: str = Field(min_length=1, max_length=80)
    condition: Literal["price", "stock"]
    max_cents: int | None = Field(default=None, ge=0, strict=True)


class Shortage(StrictRequest):
    product_id: str = Field(min_length=1, max_length=80)
    remaining: int = Field(ge=0, le=1000, strict=True)


class Preference(StrictRequest):
    value: str = Field(min_length=1, max_length=300)
    confirmed: Literal[True]


class StructuredProposal(StrictRequest):
    tool: Literal["checkout", "aftercare", "manage_inventory", "manage_pricing", "manage_promotion",
                  "update_listing", "draft_campaign"]
    arguments: dict


@contextmanager
def retail_errors():
    try:
        yield
    except Rejected as exc:
        statuses = {"denied": 403, "not_found": 404, "invalid_schema": 422}
        raise HTTPException(status_code=statuses.get(str(exc), 409), detail=str(exc)) from exc


def routes(app, Actor, storage, retail, registry):
    from .adapters.merchant import MerchantOperations

    ops = MerchantOperations(retail)
    events = RetailEvents(storage, retail)
    memory = Memory(storage)

    @app.get("/retail/catalog")
    def catalog(principal: Actor):
        with retail_errors(), storage.connection() as conn:
            retail._scope(principal, "shopping")
            return retail.catalog(conn)

    @app.get("/retail/catalog/{sku}")
    def product(sku: str, principal: Actor):
        with retail_errors(), storage.connection() as conn:
            retail._scope(principal, "shopping")
            item = retail.product(conn, sku)
            if item is None:
                raise HTTPException(status_code=404, detail="Product not found")
            return item

    @app.get("/retail/cart")
    def cart(principal: Actor):
        with retail_errors(), storage.connection() as conn:
            return retail.cart(conn, principal)

    @app.put("/retail/cart/{sku}")
    def change_cart(sku: str, request: CartUpdate, principal: Actor, idempotency_key: str | None = Header(default=None)):
        with retail_errors(), storage.connection(write=True) as conn:
            if idempotency_key and getattr(storage, "dialect", "sqlite") == "postgresql":
                from .runtime_control import canonical_digest, check_turn_submission_idempotency
                from .storage import Conflict

                req_dig = canonical_digest({"endpoint": "put_cart", "sku": sku, "quantity": request.quantity, "expected_revision": request.expected_revision})
                conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(?, 0))", (f"cart:{principal.tenant_id}:{principal.actor_id}:{idempotency_key}",))
                try:
                    existing = check_turn_submission_idempotency(
                        conn, tenant_id=principal.tenant_id, actor_id=principal.actor_id,
                        session_id=f"cart:{principal.actor_id}", idempotency_key=idempotency_key, request_digest=req_dig,
                    )
                except Conflict as exc:
                    raise HTTPException(status_code=409, detail=str(exc)) from exc
                if existing is not None:
                    return retail.cart(conn, principal)
                updated = retail.update_cart(conn, principal, sku, request.quantity, expected_revision=request.expected_revision)
                conn.execute(
                    "INSERT INTO turn_submissions(tenant_id, actor_id, session_id, idempotency_key, request_digest, task_id) VALUES(?, ?, ?, ?, ?, ?)",
                    (principal.tenant_id, principal.actor_id, f"cart:{principal.actor_id}", idempotency_key, req_dig, f"cart-rev-{updated['revision']}"),
                )
                return updated
            return retail.update_cart(conn, principal, sku, request.quantity, expected_revision=request.expected_revision)

    @app.get("/retail/orders")
    def orders(principal: Actor):
        with retail_errors(), storage.connection() as conn:
            return retail.orders(conn, principal)

    @app.get("/retail/orders/{order_id}")
    def order(order_id: str, principal: Actor):
        with retail_errors(), storage.connection() as conn:
            found = retail.order(conn, principal, order_id)
            if not found:
                raise HTTPException(status_code=404, detail="Order not found")
            return found

    @app.get("/retail/subscriptions")
    def subscriptions(principal: Actor):
        with retail_errors():
            return events.subscriptions(principal)

    @app.post("/retail/subscriptions", status_code=201)
    def subscribe(request: SubscriptionRequest, principal: Actor):
        with retail_errors():
            return {"id": events.subscribe(principal, request.product_id, request.condition, request.max_cents)}

    @app.delete("/retail/subscriptions/{subscription_id}")
    def cancel_subscription(subscription_id: str, principal: Actor):
        with retail_errors():
            if not events.cancel(principal, subscription_id):
                raise HTTPException(status_code=404, detail="Active subscription not found")
            return {"status": "cancelled"}

    @app.get("/retail/notifications")
    def notifications(principal: Actor):
        with retail_errors():
            retail._scope(principal, "shopping")
            events.consume()
            return events.notifications(principal)

    @app.get("/retail/memory")
    def preferences(principal: Actor):
        return memory.list(principal)

    @app.put("/retail/memory/{key}")
    def save_preference(key: str, request: Preference, principal: Actor):
        if not 1 <= len(key) <= 80:
            raise HTTPException(status_code=422, detail="Invalid preference key")
        memory.save(principal, key, request.value, source="user", confirmed=request.confirmed)
        return memory.list(principal)

    @app.delete("/retail/memory/{key}")
    def delete_preference(key: str, principal: Actor):
        memory.delete(principal, key)
        return memory.list(principal)

    @app.get("/merchant/overview")
    async def overview(principal: Actor):
        with retail_errors(), storage.connection() as conn:
            return await ops.overview(conn, principal, {})

    @app.get("/merchant/listings")
    async def listings(principal: Actor, sku: str | None = None):
        with retail_errors(), storage.connection() as conn:
            return await ops.listings(conn, principal, {"listing_id": sku} if sku else {})

    @app.get("/merchant/campaign-drafts")
    def campaign_drafts(principal: Actor):
        with retail_errors(), storage.connection() as conn:
            retail._scope(principal, "merchant")
            rows = conn.execute("SELECT id,body FROM retail_state WHERE kind='campaign_draft' AND owner=? ORDER BY id",
                                (principal.actor_id,))
            return [{"id": row["id"], "draft": json.loads(row["body"]), "status": "draft"} for row in rows]

    @app.post("/merchant/fixtures/orders/{order_id}/delivery")
    def simulate_delivery(order_id: str, principal: Actor):
        with retail_errors(), storage.connection(write=True) as conn:
            return retail.deliver_fixture(conn, principal, order_id)

    @app.get("/merchant/incidents")
    def incidents(principal: Actor):
        with retail_errors():
            return events.incidents(principal)

    @app.post("/merchant/incidents", status_code=201)
    def simulate_shortage(request: Shortage, principal: Actor):
        with retail_errors():
            event = events.simulate_shortage(principal, request.product_id, request.remaining)
            events.consume()
            return events.investigate(principal, event)

    @app.get("/merchant/incidents/{incident_id}")
    def investigate(incident_id: str, principal: Actor):
        with retail_errors():
            return events.investigate(principal, incident_id)

    @app.post("/sessions/{session_id}/proposals", status_code=201)
    async def propose(session_id: str, request: StructuredProposal, principal: Actor):
        if storage.get_session(session_id, principal) is None:
            raise HTTPException(status_code=404, detail="Session not found")
        task = storage.create_task(session_id, principal)
        goal_id = uuid4().hex
        activity = Goal(id=goal_id, source_message_id=goal_id, text=request.tool,
                        predicate={"operation": request.tool})
        task = storage.checkpoint(task.model_copy(update={"goals": [activity]}), principal,
                                  goal_id, "structured_goal")
        controller = Controller(storage, registry, principal, task.id)
        result = await controller.invoke(ToolCall(call_id=uuid4().hex, name=request.tool, arguments=request.arguments,
                                                  task_id=task.id, revision=task.revision), publish_for_host=True)
        if result["status"] != "waiting_approval":
            storage.checkpoint(task.model_copy(update={"status": "failed"}), principal, uuid4().hex,
                               "proposal_failed", result)
            with retail_errors():
                raise Rejected(result["status"])
        return {"task_id": task.id, **result}
