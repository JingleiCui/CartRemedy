"""Host-only Retail actions. These routes are never presented as model tools."""

import asyncio
from contextlib import contextmanager
import hashlib
import json
from typing import Literal
from uuid import uuid4

from fastapi import Header, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from .context import Memory
from .events import RetailEvents
from .governance import Controller, Rejected
from .runtime.loop import ToolCall
from .runtime.state import Goal, Principal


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

    def approval_goal(self, goal_id: str) -> Goal:
        predicate = {"operation": self.tool}
        kind = {"checkout": "checkout_bundle", "aftercare": "aftercare_item"}.get(self.tool)
        if kind:
            predicate["kind"] = kind
        return Goal(id=goal_id, source_message_id=goal_id, text=self.tool, predicate=predicate)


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

    def require_sandbox_fixture(request: Request, principal: Principal) -> None:
        """Sandbox-only fixture writes: explicit env + loopback demo + independent operator token + merchant scope."""
        if getattr(storage, "dialect", "sqlite") != "postgresql":
            return
        import hmac
        import os

        if os.environ.get("CARTREMEDY_SANDBOX_FIXTURES") != "1" or os.environ.get("CARTREMEDY_DEMO_MODE") != "1":
            raise HTTPException(status_code=403, detail="sandbox_fixture_disabled")
        expected = os.environ.get("CARTREMEDY_OPERATOR_TOKEN", "")
        supplied = request.headers.get("x-operator-token", "")
        if not expected or not supplied or not hmac.compare_digest(expected, supplied):
            raise HTTPException(status_code=403, detail="operator_auth_required")
        host = request.client.host if request.client else ""
        if host not in {"127.0.0.1", "::1", "localhost", "testclient"}:
            raise HTTPException(status_code=403, detail="sandbox_fixture_loopback_required")
        try:
            retail._scope(principal, "merchant")
        except Rejected as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc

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
        if idempotency_key is not None and not (1 <= len(idempotency_key) <= 128):
            raise HTTPException(status_code=422, detail="Invalid Idempotency-Key length")
        with retail_errors(), storage.connection(write=True) as conn:
            if idempotency_key and getattr(storage, "dialect", "sqlite") == "postgresql":
                from .runtime_control import canonical_digest, check_turn_submission_idempotency
                from .storage import Conflict

                req_dig = canonical_digest({"endpoint": "put_cart", "sku": sku, "quantity": request.quantity,
                                            "expected_revision": request.expected_revision})
                conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(?, 0))",
                             (f"cart:{principal.tenant_id}:{principal.actor_id}:{idempotency_key}",))
                try:
                    existing = check_turn_submission_idempotency(
                        conn, tenant_id=principal.tenant_id, actor_id=principal.actor_id,
                        session_id=f"cart:{principal.actor_id}", idempotency_key=idempotency_key, request_digest=req_dig,
                    )
                except Conflict as exc:
                    raise HTTPException(status_code=409, detail=str(exc)) from exc
                if existing is not None:
                    applied_revision = int(existing.removeprefix("cart-rev-"))
                    current = retail.cart(conn, principal)
                    return current | {"applied_revision": applied_revision, "replayed": True}
                updated = retail.update_cart(conn, principal, sku, request.quantity, expected_revision=request.expected_revision)
                conn.execute(
                    "INSERT INTO turn_submissions(tenant_id, actor_id, session_id, idempotency_key, request_digest, task_id) VALUES(?, ?, ?, ?, ?, ?)",
                    (principal.tenant_id, principal.actor_id, f"cart:{principal.actor_id}", idempotency_key, req_dig, f"cart-rev-{updated['revision']}"),
                )
                return updated | {"applied_revision": updated["revision"], "replayed": False}
            updated = retail.update_cart(conn, principal, sku, request.quantity, expected_revision=request.expected_revision)
            return updated | {"applied_revision": updated.get("revision"), "replayed": False, "legacy_unkeyed": True}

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
    def subscribe(request: SubscriptionRequest, principal: Actor, idempotency_key: str | None = Header(default=None)):
        if idempotency_key is not None and not 1 <= len(idempotency_key) <= 128:
            raise HTTPException(status_code=422, detail="Invalid Idempotency-Key length")
        with retail_errors():
            return {"id": events.subscribe(
                principal, request.product_id, request.condition, request.max_cents, idempotency_key=idempotency_key,
            )}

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

    @app.get("/merchant/orders")
    def merchant_orders(principal: Actor, limit: int = 25,
                        status: Literal["processing", "shipped", "out_for_delivery", "delivered",
                                        "delayed", "cancelled", "return_initiated", "refunded"] | None = None):
        with retail_errors(), storage.connection() as conn:
            return ops.orders(conn, principal, {"limit": limit, "status": status})

    @app.get("/merchant/orders/{order_id}")
    def merchant_order(order_id: str, principal: Actor):
        with retail_errors(), storage.connection() as conn:
            return ops.order_detail(conn, principal, order_id)

    @app.get("/retail/orders/{order_id}/aftercare-options")
    def aftercare_options(order_id: str, product_id: str, principal: Actor):
        with retail_errors(), storage.connection() as conn:
            return retail.aftercare_options(conn, principal, order_id, product_id)

    @app.get("/merchant/campaign-drafts")
    def campaign_drafts(principal: Actor):
        with retail_errors(), storage.connection() as conn:
            retail._scope(principal, "merchant")
            rows = conn.execute("SELECT id,body FROM retail_state WHERE kind='campaign_draft' AND owner=? ORDER BY id",
                                (principal.actor_id,))
            return [{"id": row["id"], "draft": json.loads(row["body"]), "status": "draft"} for row in rows]

    @app.post("/merchant/fixtures/orders/{order_id}/delivery")
    def simulate_delivery(order_id: str, request: Request, principal: Actor):
        require_sandbox_fixture(request, principal)
        with retail_errors(), storage.connection(write=True) as conn:
            return retail.deliver_fixture(conn, principal, order_id)

    @app.get("/merchant/incidents")
    def incidents(principal: Actor):
        with retail_errors():
            return events.incidents(principal)

    @app.post("/merchant/incidents", status_code=201)
    def simulate_shortage(payload: Shortage, request: Request, principal: Actor):
        require_sandbox_fixture(request, principal)
        with retail_errors():
            event = events.simulate_shortage(principal, payload.product_id, payload.remaining)
            events.consume()
            return events.investigate(principal, event)

    @app.get("/merchant/incidents/{incident_id}")
    def investigate(incident_id: str, principal: Actor):
        with retail_errors():
            return events.investigate(principal, incident_id)

    @app.post("/sessions/{session_id}/proposals", status_code=201)
    async def propose(session_id: str, request: StructuredProposal, principal: Actor,
                      idempotency_key: str | None = Header(default=None)):
        if storage.get_session(session_id, principal) is None:
            raise HTTPException(status_code=404, detail="Session not found")
        if idempotency_key is not None and not (1 <= len(idempotency_key) <= 128):
            raise HTTPException(status_code=422, detail="Invalid Idempotency-Key length")
        if registry is None:
            raise HTTPException(status_code=404, detail="Tool not found")
        tool = registry.get(request.tool)
        with retail_errors():
            if tool is None or principal.role not in tool.roles:
                raise Rejected("denied")
            if tool.version is None or not registry.valid(request.tool, request.arguments):
                raise Rejected("invalid_schema")
            if request.tool == "update_listing":
                for item in request.arguments["items"]:
                    changes = item["changes"]
                    if set(changes) != {"short_description"} or not changes["short_description"].strip():
                        raise Rejected("invalid_change")
            if idempotency_key and getattr(storage, "dialect", "sqlite") == "postgresql":
                from .governance import canonical
                from .runtime_control import canonical_digest, check_turn_submission_idempotency
                from .runtime.state import TaskState
                from .storage import Conflict

                req_digest = canonical_digest({
                    "endpoint": "structured_proposal", "session_id": session_id,
                    "tool": request.tool, "arguments": request.arguments,
                })
                scope_key = f"proposal:{session_id}"

                def _atomic_stage():
                    with storage.connection(write=True) as conn:
                        conn.execute("SELECT pg_advisory_xact_lock(hashtextextended('cartremedy:admission', 0))")
                        existing_tid = check_turn_submission_idempotency(
                            conn, tenant_id=principal.tenant_id, actor_id=principal.actor_id,
                            session_id=scope_key, idempotency_key=idempotency_key, request_digest=req_digest,
                        )
                        if existing_tid is not None:
                            p = conn.execute(
                                "SELECT id, digest, body FROM proposals WHERE task_id=? ORDER BY id DESC LIMIT 1",
                                (existing_tid,),
                            ).fetchone()
                            if p is None:
                                raise HTTPException(status_code=409, detail="submission_record_missing")
                            return {"task_id": existing_tid, "status": "waiting_approval",
                                    "proposal_id": p["id"], "digest": p["digest"],
                                    "proposal": json.loads(p["body"])}
                        task = TaskState(id=uuid4().hex, session_id=session_id)
                        conn.execute(
                            "INSERT INTO tasks(id, session_id, revision, status, state) VALUES (?, ?, ?, ?, ?)",
                            (task.id, task.session_id, task.revision, task.status, task.model_dump_json()),
                        )
                        goal_id = uuid4().hex
                        activity = request.approval_goal(goal_id)
                        row = storage._task(conn, task.id, principal)
                        task = storage._checkpoint(conn, row, task.model_copy(update={"goals": [activity]}),
                                                   goal_id, "structured_goal")
                        call_id = "stage:" + hashlib.sha256(
                            f"{principal.tenant_id}:{principal.actor_id}:{session_id}:{idempotency_key}".encode()
                        ).hexdigest()[:40]
                        controller = Controller(storage, registry, principal, task.id)
                        result = controller._stage_conn(conn, tool, ToolCall(
                            call_id=call_id, name=request.tool, arguments=request.arguments,
                            task_id=task.id, revision=task.revision,
                        ), publish_for_host=True, reject_invalid_batch=True)
                        if result.get("status") == "invalid_batch":
                            raise HTTPException(status_code=409, detail={
                                "error": "invalid_batch", "preview": result["preview"],
                            })
                        if result.get("status") != "waiting_approval":
                            raise Rejected(result.get("status") or "invalid_schema")
                        conn.execute(
                            "INSERT INTO turn_submissions(tenant_id, actor_id, session_id, idempotency_key, request_digest, task_id) "
                            "VALUES(?, ?, ?, ?, ?, ?)",
                            (principal.tenant_id, principal.actor_id, scope_key, idempotency_key, req_digest, task.id),
                        )
                        return {"task_id": task.id, **result}

                try:
                    return await asyncio.to_thread(_atomic_stage)
                except Conflict as exc:
                    raise HTTPException(status_code=409, detail=str(exc)) from exc
        if getattr(storage, "dialect", "sqlite") == "postgresql":
            # PG without an Idempotency-Key keeps the legacy non-atomic path only for explicit legacy clients.
            pass
        task = storage.create_task(session_id, principal)
        goal_id = uuid4().hex
        activity = request.approval_goal(goal_id)
        task = storage.checkpoint(task.model_copy(update={"goals": [activity]}), principal,
                                  goal_id, "structured_goal")
        controller = Controller(storage, registry, principal, task.id)
        result = await controller.invoke(ToolCall(call_id=uuid4().hex, name=request.tool, arguments=request.arguments,
                                                  task_id=task.id, revision=task.revision), publish_for_host=True)
        if result["status"] != "waiting_approval":
            with retail_errors():
                raise Rejected(result["status"])
        return {"task_id": task.id, **result}
