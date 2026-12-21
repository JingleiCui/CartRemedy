"""Retail merchant tools using upstream staging and the shared business adapter."""

import asyncio
import json
import sqlite3
import time

from sqlglot import exp, parse
from sqlglot.errors import SqlglotError

from cartremedy.adapters.commerce import MERCHANT, TENANT, cents, digest, fields, integer_field, text_field
from cartremedy.events import persist_event
from cartremedy.governance import Rejected, ToolDef

TABLES = {"daily_metrics", "listings", "campaigns"}
FUNCTIONS = {"sum", "count", "avg", "min", "max", "round", "coalesce", "date", "strftime", "nullif",
             "lower", "upper", "abs", "cast", "case", "if", "time_to_str", "ts_or_ds_to_date"}


def safe_query(sql):
    try:
        statements = parse(sql, read="sqlite")
    except SqlglotError as exc:
        raise Rejected("sql_denied") from exc
    if len(statements) != 1 or not isinstance(statements[0], exp.Select):
        raise Rejected("sql_denied")
    query = statements[0]
    if query.find(exp.With, exp.Subquery, exp.Join, exp.Into) or not list(query.find_all(exp.Table)):
        raise Rejected("sql_denied")
    if any(table.name.lower() not in TABLES or table.db or table.catalog
           for table in query.find_all(exp.Table)):
        raise Rejected("sql_denied")
    if any((func.name if isinstance(func, exp.Anonymous) else func.sql_name()).lower() not in FUNCTIONS
           for func in query.find_all(exp.Func)):
        raise Rejected("sql_denied")
    limit = query.args.get("limit")
    if limit and (not limit.expression.is_int or not 0 < int(limit.expression.name) <= 100):
        raise Rejected("sql_denied")
    bounded = query if limit else query.limit(100)
    return bounded.sql(dialect="sqlite")


class MerchantOperations:
    def __init__(self, retail, storage=None):
        self.retail = retail
        self.storage = storage

    def list_pending_approvals(self, conn, principal, args):
        from cartremedy.proposal_views import CursorError, list_filtered_proposals, pending_approval_tool_view

        if principal.role != "merchant":
            raise Rejected("denied")
        if self.storage is None or getattr(self.storage, "dialect", "sqlite") != "postgresql":
            raise Rejected("pending_approvals_require_postgresql")
        try:
            page = list_filtered_proposals(
                self.storage, principal, backend="retail", status="actionable",
                limit=int(args.get("limit") or 20), cursor=args.get("cursor"),
            )
        except CursorError as exc:
            raise Rejected("invalid_cursor" if exc.status_code == 422 else "cursor_not_found") from exc
        return pending_approval_tool_view(page)

    async def overview(self, conn, principal, args):
        operator = self.retail._operator(principal)
        _, merchant = self.retail.snapshot(conn)
        snapshot = await merchant.get_business_snapshot(operator)
        return {"snapshot": snapshot.model_dump(mode="json"),
                "trends": merchant.kpi_trends(), "insights": merchant.home_insights()}

    async def listings(self, conn, principal, args):
        operator = self.retail._operator(principal)
        store, merchant = self.retail.snapshot(conn)
        if "listing_id" in args:
            listing = await merchant.get_listing(operator, args["listing_id"])
            if not listing:
                raise Rejected("not_found")
            product = store.product(listing.listing_id)
            root_id = product.variant_of or product.product_id
            return {"listing": listing.model_dump(mode="json"),
                    "inventory_revision": self.retail._revision(conn, "product", root_id)}
        listings = []
        for listing in merchant.all_listings():
            view = listing.model_dump(mode="json")
            if listing.options:
                detail = await merchant.get_listing(operator, listing.listing_id)
                if detail:
                    view["variants"] = [variant.model_dump(mode="json") for variant in detail.variants]
            listings.append(view)
        return {"listings": listings}

    def analyze(self, conn, principal, args):
        self.retail._operator(principal)
        sql = safe_query(args["sql"])
        _, merchant = self.retail.snapshot(conn)
        view = merchant._analysis_connection()
        deadline = time.monotonic() + 2
        try:
            view.set_progress_handler(lambda: int(time.monotonic() >= deadline), 300)
            cursor = view.execute(sql)
            columns = [value[0] for value in cursor.description]
            rows = [list(row) for row in cursor.fetchall()]
        except sqlite3.Error as error:
            raise Rejected("query_failed") from error
        finally:
            view.close()
        version = conn.execute("SELECT COALESCE(SUM(revision),0) FROM retail_state").fetchone()[0]
        table = {"columns": columns, "rows": rows, "row_count": len(rows),
                 "snapshot_version": version, "scope": sorted(TABLES)}
        return {**table, "ui": {"component": "metrics", "payload": table}}

    def orders(self, conn, principal, args):
        self.retail._operator(principal)
        store, _ = self.retail.snapshot(conn)
        status_filter = args.get("status")
        rows = []
        for _owner, order in store._orders:
            if status_filter and str(order.status.value) != status_filter:
                continue
            rows.append(order)
        rows.sort(key=lambda order: (order.placed_at, order.order_id), reverse=True)
        limit = int(args.get("limit") or 25)
        out = []
        for order in rows[:max(1, min(limit, 25))]:
            out.append({
                "order_id": order.order_id, "status": order.status.value,
                "placed_at": order.placed_at.isoformat(), "currency": order.currency,
                "total": order.total,
                "items": [{"product_id": item.product_id, "title": item.title,
                           "quantity": item.quantity, "price": item.price} for item in order.items],
            })
        return {"orders": out, "limit": max(1, min(limit, 25)), "scope": "sandbox_store_orders"}

    def order_detail(self, conn, principal, order_id):
        self.retail._operator(principal)
        store, _ = self.retail.snapshot(conn)
        found = next((order for _owner, order in store._orders if order.order_id == order_id), None)
        if found is None:
            raise Rejected("not_found")
        fulfillment_row = conn.execute(
            "SELECT body FROM retail_state WHERE kind='fulfillment' AND id=?", (order_id,),
        ).fetchone()
        aftercare_rows = conn.execute(
            "SELECT id, body FROM retail_state WHERE kind='aftercare' AND id LIKE ? ORDER BY id",
            (f"{order_id}:%",),
        ).fetchall()
        aftercare = []
        for row in aftercare_rows:
            quote = json.loads(row["body"])
            aftercare.append({
                key: quote.get(key) for key in (
                    "order_id", "product_id", "quantity", "action", "amount_cents",
                    "replacement_id", "replacement_price_cents", "currency", "policy_version",
                )
            })
        return {
            "order_id": found.order_id, "status": found.status.value,
            "placed_at": found.placed_at.isoformat(), "currency": found.currency,
            "total": found.total,
            "items": [{"product_id": item.product_id, "title": item.title,
                       "quantity": item.quantity, "price": item.price} for item in found.items],
            "fulfillment": json.loads(fulfillment_row["body"]) if fulfillment_row else None,
            "aftercare": aftercare,
            "capabilities": {"real_external_fulfillment": False, "sandbox_read_only_view": True},
        }

    @staticmethod
    async def _stage(merchant, operator, action, item):
        from merchant_agent import InventoryActionItem, PriceUpdateItem, PromotionDraft

        if action == "inventory":
            return await merchant.stage_inventory_action(operator, [InventoryActionItem(**item)])
        if action == "pricing":
            return await merchant.stage_price_update(
                operator, [PriceUpdateItem(listing_id=item["listing_id"], new_price=item["new_price_cents"] / 100)],
            )
        if action == "listing":
            return await merchant.stage_listing_update(operator, item["listing_id"], item["changes"])
        return await merchant.stage_promotion(operator, PromotionDraft(**item))

    async def _changes(self, conn, principal, action, arguments, apply):
        from merchant_agent import GuardrailViolation
        from cartremedy.adapters.commerce import lock_retail_write

        operator = self.retail._operator(principal)
        if apply:
            lock_retail_write(conn)
        results = []
        claimed = set()
        for item in arguments["items"]:
            store, merchant = self.retail.snapshot(conn)
            ids = item.get("listing_ids", [item.get("listing_id")])
            footprint = {product.variant_of or product.product_id for sku in ids
                         if (product := store.product(sku)) is not None}
            if footprint & claimed:
                results.append({"status": "rejected", "reason": "overlapping listing in batch"})
                continue
            try:
                change = await self._stage(merchant, operator, action, item)
                if action == "promotion":
                    for entry in change.items:
                        if any(offer["ends"] >= item["starts"] and offer["starts"] <= item["ends"]
                               for offer in self.retail._promotions(conn, entry.target)):
                            raise ValueError("A promotion already covers that SKU and date range")
                view = change.model_dump(mode="json", include={"kind", "summary", "items", "guardrail_notes",
                                                               "margin_impact", "currency"})
                if apply:
                    await merchant.apply_change(operator, change.change_id)
                    affected = {entry.target for entry in change.items}
                    if action == "promotion":
                        for entry in change.items:
                            self.retail._write(conn, "promotion",
                                               f"{entry.target}:{item['starts']}:{item['ends']}", entry.target, {
                                "name": item["name"], "price_cents": cents(entry.after),
                                "starts": item["starts"], "ends": item["ends"],
                            })
                    for sku in affected:
                        record = store.product(sku)
                        if record is None:
                            raise RuntimeError("Upstream change references an unknown product")
                        persist_event(conn, "product_changed", sku, {
                            "price_cents": self.retail.price_cents(conn, record), "in_stock": record.in_stock,
                        })
                        root = store.product(record.variant_of) if record.variant_of else record
                        self.retail._write(conn, "product", root.product_id, TENANT, root.model_dump(mode="json"))
                        for variant in [root, *root.variants]:
                            if variant.product_id in affected:
                                self.retail._write(conn, "inventory", variant.product_id, TENANT,
                                                   merchant._state_row(variant.product_id))
                    stored, stored_merchant = self.retail.snapshot(conn)
                    for sku in affected:
                        if stored.product(sku).model_dump() != store.product(sku).model_dump() or (
                            stored_merchant._state_row(sku) != merchant._state_row(sku)
                        ):
                            raise RuntimeError("Applied inventory could not be verified")
                claimed.update(footprint)
                results.append({"status": "applied" if apply else "staged", "change": view})
            except (ValueError, GuardrailViolation) as error:
                results.append({"status": "rejected", "reason": str(error)})
        valid = sum(result["status"] != "rejected" for result in results)
        if not valid:
            raise Rejected("invalid_change")
        return {"status": "partial" if valid != len(results) else "ok", "items": results}

    def _preview(self, action, conn, principal, arguments):
        return asyncio.run(self._changes(conn, principal, action, arguments, False))

    def _apply(self, action, conn, principal, arguments):
        return asyncio.run(self._changes(conn, principal, action, arguments, True))

    def _read_inventory_effect(self, conn, principal, args):
        self.retail._operator(principal)
        _, merchant = self.retail.snapshot(conn)
        return {listing.listing_id: listing.stock for listing in merchant.all_listings()
                if listing.listing_id in args["skus"]}

    def _versions(self, conn, principal, arguments):
        self.retail._operator(principal)
        store, merchant = self.retail.snapshot(conn)
        requested = set()
        for item in arguments["items"]:
            requested.update(item.get("listing_ids", [item.get("listing_id")]))
        values = {}
        for sku in sorted(requested):
            product = store.product(sku)
            if not product:
                values[sku] = None
                continue
            root = store.product(product.variant_of) if product.variant_of else product
            if arguments.get("items") and all("action" in item for item in arguments["items"]):
                # Restock/pause/activate only mutate this variant's inventory row (plus a merged root
                # refresh under the shared retail write lock); sibling variants must not conflict.
                values[sku] = {
                    "revision": self.retail._revision(conn, "inventory", product.product_id),
                    "current": digest({"in_stock": product.in_stock,
                                       "inventory": merchant._state_row(product.product_id)}),
                }
                continue
            values[sku] = {
                "revision": self.retail._revision(conn, "product", root.product_id),
                "current": digest({"price": product.price, "in_stock": product.in_stock,
                                   "inventory": merchant._state_row(product.product_id),
                                   "offers": self.retail._promotions(conn, product.product_id)}),
            }
        return values

    def _campaign(self, conn, principal, args):
        from merchant_agent import CampaignDraft
        from cartremedy.adapters.commerce import lock_retail_write

        self.retail._operator(principal)
        lock_retail_write(conn)
        draft = CampaignDraft.model_validate({key: value for key, value in args.items() if key != "listing_ids"}).model_dump(mode="json")
        products = []
        for sku in args.get("listing_ids", []):
            product = self.retail.product(conn, sku)
            if product is None:
                raise Rejected("not_found")
            products.append({"sku": product["product_id"], "title": product["title"], "price": product["price"]})
        draft["products"] = products
        draft_id = f"draft-{digest(draft)[:12]}"
        self.retail._write(conn, "campaign_draft", draft_id, principal.actor_id, draft)
        return {"draft_id": draft_id, "status": "draft", "draft": draft}

    def _campaign_version(self, conn, principal, args):
        self.retail._operator(principal)
        products = {}
        for sku in args.get("listing_ids", []):
            product = self.retail.product(conn, sku)
            if product is None:
                raise Rejected("not_found")
            products[sku] = digest(product)
        return {"draft": digest(args), "products": products}

    def register(self, registry):
        from functools import partial

        registry.add(ToolDef("get_overview", "Read sales trends, KPIs and insights.", fields(), MERCHANT, self.overview))
        if self.storage is not None:
            registry.add(ToolDef(
                "list_pending_approvals",
                "List the merchant's current actionable pending approvals. Read-only; never approve or reject.",
                fields(limit=integer_field(1, 100), cursor=text_field(2048)),
                MERCHANT, self.list_pending_approvals, parallel_read=True,
            ))
        registry.add(ToolDef("get_listings", "Read an SKU or the catalog. For aggregated metrics use analyze_sales.",
                             fields(listing_id=text_field(80)), MERCHANT, self.listings))
        registry.add(ToolDef("analyze_sales", "Answer aggregated questions with one read-only SQL SELECT. Use listings(listing_id, title, category, stock) for catalog search and inventory totals. Other tables: daily_metrics, campaigns.",
                             fields(("sql",), sql=text_field(1500)), MERCHANT, self.analyze))
        registry.add(ToolDef("list_store_orders", "List sandbox store orders and current fulfillment status. External carrier fulfillment is unsupported.",
                             fields(status=text_field(40), limit=integer_field(1, 25)), MERCHANT, self.orders,
                             parallel_read=True))
        registry.add(ToolDef("get_store_order", "Read one sandbox store order, items, fulfillment facts and aftercare. Do not invent delivery events.",
                             fields(("order_id",), order_id=text_field(80)), MERCHANT,
                             lambda conn, principal, args: self.order_detail(conn, principal, args["order_id"]),
                             parallel_read=True))
        registry.add(ToolDef(
            "draft_campaign", "Stage a fictional marketing draft for review. Never publishes.",
            fields(("name",), name=text_field(80), objective=text_field(200), audience=text_field(300),
                   copy_text=text_field(600), listing_ids={"type": "array", "maxItems": 12,
                                                            "uniqueItems": True, "items": text_field(80)}),
            MERCHANT, self._campaign,
            version=self._campaign_version,
        ))
        item_types = {
            "inventory": ("manage_inventory", fields(("listing_id", "action"), listing_id=text_field(80),
                                                    action={"enum": ["restock", "pause", "activate"]},
                                                    quantity=integer_field(1, 1000))),
            "pricing": ("manage_pricing", fields(("listing_id", "new_price_cents"), listing_id=text_field(80),
                                                new_price_cents=integer_field(1))),
            "listing": ("update_listing", fields(("listing_id", "changes"), listing_id=text_field(80), changes={
                "type": "object", "minProperties": 1, "maxProperties": 4,
                "additionalProperties": text_field(300),
            })),
            "promotion": ("manage_promotion", fields(
                ("name", "listing_ids", "discount_pct", "starts", "ends"),
                name=text_field(80), listing_ids={"type": "array", "items": text_field(80), "minItems": 1,
                                                  "maxItems": 12, "uniqueItems": True},
                discount_pct={"type": "number", "minimum": 0.01, "maximum": 90, "description": "Percentage off (e.g. 10 for 10% off)."},
                starts=text_field(10) | {"description": "Start date in YYYY-MM-DD format."},
                ends=text_field(10) | {"description": "End date in YYYY-MM-DD format."},
            )),
        }
        for action, (tool_name, schema) in item_types.items():
            registry.add(ToolDef(
                tool_name, f"Preview {action} changes for explicit merchant approval.",
                fields(("items",), items={"type": "array", "items": schema, "minItems": 1, "maxItems": 12}),
                MERCHANT, partial(self._apply, action), self._versions, partial(self._preview, action),
                read_effect=self._read_inventory_effect if action == "inventory" else None,
            ))
