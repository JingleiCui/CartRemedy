"""Durable local adapter over Anthropic's pinned Retail backend."""

from datetime import UTC, date, datetime
from decimal import Decimal, ROUND_HALF_UP
from functools import partial
import hashlib
import json
import re
from pathlib import Path
import subprocess
import sys
from uuid import uuid4

from cartremedy.context import Document, PolicyIndex, embed, load_policies
from cartremedy.events import RetailEvents, persist_event
from cartremedy.tools import read_store_hours
from cartremedy.governance import Rejected, ToolDef, ToolRegistry, canonical

REVISION = "fdb88e34c4e414671fc87a5df2018ebe3bf1e81d"
TENANT = "acme-retail"
SHOPPING = frozenset({"shopping"})
MERCHANT = frozenset({"merchant"})

# Plan §16.8 A "本地业务互斥": one transaction-scoped advisory lock serializes every local
# write that mutates the shared Retail sandbox snapshot. Acquired BEFORE the live
# version/quote/eligibility re-read; never held across model inference or remote HTTP.
RETAIL_WRITE_LOCK = "cartremedy:retail:write"


def lock_retail_write(conn):
    if getattr(conn, "dialect", None) == "postgresql":
        conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(?, 0))", (RETAIL_WRITE_LOCK,))


def cents(price):
    return int((Decimal(str(price)) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def digest(data):
    return hashlib.sha256(canonical(data).encode()).hexdigest()


def fields(required=(), **properties):
    return {"type": "object", "properties": properties, "required": list(required), "additionalProperties": False}


def text_field(max_length=256):
    return {"type": "string", "minLength": 1, "maxLength": max_length}


def integer_field(minimum=0, maximum=10000000):
    return {"type": "integer", "minimum": minimum, "maximum": maximum}


def load_checkout(root: Path):
    root = root.resolve()
    revision = subprocess.check_output(["git", "-C", str(root), "rev-parse", "HEAD"], text=True).strip()
    if revision != REVISION:
        raise RuntimeError("Incorrect upstream Retail revision")
    for path in (
        "examples", "commerce-common", "shopping-agent/core", "merchant-agent/core",
        "shopping-agent/runtime-messages-api", "merchant-agent/runtime-messages-api",
    ):
        source = str(root / path)
        if source not in sys.path:
            sys.path.append(source)


class Retail:
    def __init__(self, root: Path):
        load_checkout(root)
        from merchant_agent import MerchantSessionContext
        from retail.api.mock_merchant import MockRetailMerchant
        from retail.api.mock_retail import MockRetail
        from shopping_agent import Order, OrderStatus, ProductDetails, SearchFilters, ShoppingSessionContext

        self.make_store = MockRetail
        self.make_merchant = MockRetailMerchant
        self.shopper_context = ShoppingSessionContext
        self.merchant_context = MerchantSessionContext
        self.search_filters = SearchFilters
        self.product_type = ProductDetails
        self.order_type = Order
        self.order_status = OrderStatus
        self.root = Path(root).resolve()
        policies_path = self.root / "examples/retail/data/policies.json"
        self.policies = load_policies(policies_path)
        self.policy_digest = self.policies[0].version
        self.policy_index = None
        self.embedding_digest = None
        self.catalog_embeddings = None

    @staticmethod
    def _scope(principal, role):
        if principal.tenant_id != TENANT or principal.role != role:
            raise Rejected("denied")

    def snapshot(self, conn):
        store = self.make_store()
        merchant = self.make_merchant(store, merchant_id=TENANT)
        for row in conn.execute("SELECT kind, id, body FROM retail_state WHERE kind IN ('product', 'inventory')"):
            if row["kind"] == "inventory":
                merchant._inventory[row["id"]] = json.loads(row["body"])
                continue
            record = self.product_type.model_validate_json(row["body"])
            for variant in record.variants:
                variant = self.product_type.model_validate(variant.model_dump())
                store.variants[variant.product_id] = variant
            record.variants = [store.variants[variant.product_id] for variant in record.variants]
            store.products[record.product_id] = record
        changed = {row["id"]: row for row in conn.execute("SELECT id, owner, body FROM retail_state WHERE kind = 'order'")}
        store._orders = [(owner, order) for owner, order in store._orders if order.order_id not in changed]
        store._orders.extend((row["owner"], self.order_type.model_validate_json(row["body"])) for row in changed.values())
        return store, merchant

    @staticmethod
    def _write(conn, kind, object_id, owner, data):
        conn.execute(
            "INSERT INTO retail_state(kind,id,owner,revision,body) VALUES (?, ?, ?, 1, ?) "
            "ON CONFLICT(kind,id) DO UPDATE SET revision = retail_state.revision+1, body = excluded.body",
            (kind, object_id, owner, canonical(data)),
        )

    @staticmethod
    def _revision(conn, kind, object_id):
        row = conn.execute("SELECT revision FROM retail_state WHERE kind = ? AND id = ?",
                           (kind, object_id)).fetchone()
        return row[0] if row else 0

    def _customer(self, principal):
        self._scope(principal, "shopping")
        return self.shopper_context(session_id=principal.actor_id, user_id=principal.actor_id)

    def _operator(self, principal):
        self._scope(principal, "merchant")
        return self.merchant_context(session_id=principal.actor_id, merchant_id=TENANT, operator=principal.actor_id)

    @staticmethod
    def _promotions(conn, sku):
        return [json.loads(row["body"]) for row in conn.execute(
            "SELECT body FROM retail_state WHERE kind='promotion' AND owner=? ORDER BY id", (sku,),
        )]

    def price_cents(self, conn, product):
        base = cents(product.price)
        today = date.today().isoformat()
        offers = self._promotions(conn, product.product_id)
        return min([base, *[offer["price_cents"] for offer in offers if offer["starts"] <= today <= offer["ends"]]])

    def _product_view(self, conn, product):
        return product.model_dump(mode="json", exclude={"variants"}) | {
            "price": self.price_cents(conn, product) / 100,
            "base_price": product.price,
        }

    def catalog(self, conn):
        store, _ = self.snapshot(conn)
        return [self._product_view(conn, product) for product in store.products.values()]

    def product(self, conn, product_id):
        store, _ = self.snapshot(conn)
        item = store.product(product_id)
        if item is None:
            return None
        return self._product_view(conn, item) | {
            "variants": [self._product_view(conn, variant) for variant in item.variants],
            "price_intelligence": store.price_intelligence(item.product_id),
            "review_aspects": store.review_aspects(item.product_id),
        }

    def _cart(self, conn, principal, store):
        rows = conn.execute("SELECT product_id, quantity FROM cart_lines WHERE owner = ? ORDER BY product_id",
                            (principal.actor_id,))
        for row in rows:
            product = store.product(row["product_id"])
            if product is None:
                raise RuntimeError("Persisted cart references missing Retail product")
            store._carts.put(principal.actor_id, product, row["quantity"])
        cart = store._carts.cart(principal.actor_id)
        items = [line.model_dump(mode="json") | {"price": self.price_cents(conn, store.product(line.product_id)) / 100}
                 for line in cart.items]
        subtotal = sum(cents(line["price"]) * line["quantity"] for line in items)
        return {"items": items, "item_count": cart.item_count, "subtotal": subtotal / 100,
                "subtotal_cents": subtotal, "currency": cart.currency,
                "revision": self._cart_revision(conn, principal.actor_id)}

    def cart(self, conn, principal):
        self._scope(principal, "shopping")
        store, _ = self.snapshot(conn)
        return self._cart(conn, principal, store)

    def _cart_product(self, conn, principal, product_id, quantity):
        self._scope(principal, "shopping")
        if not isinstance(quantity, int) or not 0 <= quantity <= 100:
            raise Rejected("invalid_quantity")
        store, merchant = self.snapshot(conn)
        product = store.product(product_id)
        if not product or product.has_options:
            raise Rejected("not_found")
        if quantity and (not product.in_stock or merchant._state_row(product.product_id)["stock"] < quantity):
            raise Rejected("unavailable")
        return store, product

    def _cart_update_preview(self, conn, principal, args):
        _, product = self._cart_product(conn, principal, args["product_id"], args["quantity"])
        return {
            "product_id": product.product_id, "quantity": args["quantity"],
            "unit_cents": self.price_cents(conn, product),
            "cart_revision": self._cart_revision(conn, principal.actor_id),
            "product_revision": self._revision(conn, "inventory", product.product_id),
        }

    def _cart_update_version(self, conn, principal, args):
        try:
            return self._cart_update_preview(conn, principal, args)
        except Rejected as error:
            return {"cart_state": str(error), "cart_revision": self._cart_revision(conn, principal.actor_id)}

    def update_cart(self, conn, principal, product_id, quantity, *, expected_revision: int | None = None):
        self._scope(principal, "shopping")
        lock_retail_write(conn)
        self._lock_cart_write(conn, principal.actor_id)
        store, product = self._cart_product(conn, principal, product_id, quantity)
        if expected_revision is not None:
            cur_rev = self._cart_revision(conn, principal.actor_id)
            if cur_rev != expected_revision:
                raise Rejected("cart_revision_conflict")
        previous = conn.execute("SELECT quantity FROM cart_lines WHERE owner=? AND product_id=?",
                                (principal.actor_id, product.product_id)).fetchone()
        if quantity != (previous["quantity"] if previous else 0):
            self._bump_cart(conn, principal.actor_id)
        if quantity:
            conn.execute(
                "INSERT INTO cart_lines VALUES (?, ?, ?) ON CONFLICT(owner, product_id) "
                "DO UPDATE SET quantity = excluded.quantity",
                (principal.actor_id, product.product_id, quantity),
            )
        else:
            conn.execute("DELETE FROM cart_lines WHERE owner = ? AND product_id = ?", (principal.actor_id, product.product_id))
        return self._cart(conn, principal, store)

    @staticmethod
    def _lock_cart_write(conn, owner):
        if getattr(conn, "dialect", None) == "postgresql":
            conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(?, 0))", (f"cart-owner:{owner}",))

    @staticmethod
    def _bump_cart(conn, owner):
        conn.execute("INSERT INTO cart_versions VALUES (?,1) ON CONFLICT(owner) DO UPDATE SET revision=cart_versions.revision+1",
                     (owner,))

    @staticmethod
    def _cart_revision(conn, owner):
        row = conn.execute("SELECT revision FROM cart_versions WHERE owner=?", (owner,)).fetchone()
        return row[0] if row else 0

    def orders(self, conn, principal):
        context = self._customer(principal)
        store, _ = self.snapshot(conn)
        from demo_common.storefront_fixtures import orders_for

        return [self._order_view(conn, order) for order in orders_for(store._orders, context.user_id, 25)]

    def order(self, conn, principal, order_id):
        context = self._customer(principal)
        store, _ = self.snapshot(conn)
        from demo_common.storefront_fixtures import find_order

        order = find_order(store._orders, context.user_id, order_id)
        return self._order_view(conn, order) if order else None

    @staticmethod
    def _order_view(conn, order):
        view = order.model_dump(mode="json")
        items = []
        for item in view["items"]:
            key = f"{order.order_id}:{item['product_id']}"
            row = conn.execute("SELECT body FROM retail_state WHERE kind='aftercare' AND id=?", (key,)).fetchone()
            items.append(item | {"aftercare": json.loads(row[0]) if row else None})
        return view | {"items": items}

    def deliver_fixture(self, conn, principal, order_id):
        self._scope(principal, "merchant")
        lock_retail_write(conn)
        if not order_id.startswith("CR-"):
            raise Rejected("not_found")
        store, _ = self.snapshot(conn)
        found = next(((owner, order) for owner, order in store._orders if order.order_id == order_id), None)
        if found is None:
            raise Rejected("not_found")
        owner, order = found
        if order.status != "processing":
            raise Rejected("invalid_order_status")
        order = order.model_copy(update={"status": self.order_status.DELIVERED})
        self._write(conn, "order", order_id, owner, order.model_dump(mode="json"))
        self._write(conn, "fulfillment", order_id, owner, {"delivered_at": date.today().isoformat()})
        return {"order_id": order_id, "status": "delivered"}

    def _checkout_quote(self, conn, principal, max_total_cents):
        self._scope(principal, "shopping")
        store, merchant = self.snapshot(conn)
        cart = self._cart(conn, principal, store)
        if not cart["items"]:
            raise Rejected("empty_cart")
        lines = []
        total = 0
        for line in cart["items"]:
            product = store.product(line["product_id"])
            stock = merchant._state_row(product.product_id)["stock"]
            if not product.in_stock or stock < line["quantity"]:
                raise Rejected("unavailable")
            unit = self.price_cents(conn, product)
            line_total = unit * line["quantity"]
            lines.append({"product_id": product.product_id, "title": product.title, "unit_cents": unit, "quantity": line["quantity"],
                          "stock": stock, "revision": self._revision(conn, "inventory", product.product_id),
                          "offers": digest(self._promotions(conn, product.product_id)), "line_total_cents": line_total})
            total += line_total
        shipping = 0 if total > 4900 else 599
        total += shipping
        if total > max_total_cents:
            raise Rejected("over_budget")
        return {"lines": lines, "total_cents": total, "shipping_cents": shipping, "currency": cart["currency"],
                "cart_revision": self._cart_revision(conn, principal.actor_id)}

    def _checkout_versions(self, conn, principal, args):
        try:
            return {"quote": self._checkout_quote(conn, principal, args["max_total_cents"])}
        except Rejected as error:
            # The stock and cart change after application; a receipt still records the state read back.
            return {"checkout_state": str(error),
                    "cart": digest(self.cart(conn, principal))}

    def _checkout_authorize(self, conn, principal, args):
        if not self.cart(conn, principal)["items"]:
            raise Rejected("empty_cart")
        self._checkout_quote(conn, principal, args["max_total_cents"])

    def _stock_change(self, conn, store, merchant, product_id, delta):
        from demo_common.storefront_fixtures import refresh_family

        product = store.product(product_id)
        row = merchant._state_row(product_id)
        row["stock"] += delta
        if row["stock"] < 0:
            raise Rejected("unavailable")
        product.in_stock = row["stock"] > 0 and row.get("status") != "paused"
        root = store.product(product.variant_of) if product.variant_of else product
        refresh_family(root)
        self._write(conn, "inventory", product_id, TENANT, row)
        self._write(conn, "product", root.product_id, TENANT, root.model_dump(mode="json"))
        persist_event(conn, "product_changed", product_id, {
            "price_cents": self.price_cents(conn, product), "in_stock": product.in_stock,
        })

    def _checkout(self, conn, principal, args):
        self._scope(principal, "shopping")
        lock_retail_write(conn)
        self._lock_cart_write(conn, principal.actor_id)
        quote = self._checkout_quote(conn, principal, args["max_total_cents"])
        store, merchant = self.snapshot(conn)
        cart = self._cart(conn, principal, store)
        for line in quote["lines"]:
            self._stock_change(conn, store, merchant, line["product_id"], -line["quantity"])
        order_id = f"CR-{uuid4().hex[:12].upper()}"
        order = self.order_type(order_id=order_id, status="processing", placed_at=datetime.now(UTC),
                                items=cart["items"], total=quote["total_cents"] / 100, currency=quote["currency"])
        self._write(conn, "order", order_id, principal.actor_id, order.model_dump(mode="json"))
        conn.execute("DELETE FROM cart_lines WHERE owner = ?", (principal.actor_id,))
        self._bump_cart(conn, principal.actor_id)
        observed = self.order(conn, principal, order_id)
        if not observed or observed["status"] != "processing" or cents(observed["total"]) != quote["total_cents"]:
            raise Rejected("verification_failed")
        return observed

    def _aftercare_quote(self, conn, principal, args):
        order = self.order(conn, principal, args["order_id"])
        if not order:
            raise Rejected("not_found")
        key = f"{order['order_id']}:{args['product_id']}"
        if self._revision(conn, "aftercare", key):
            raise Rejected("already_processed")
        item = next((line for line in order["items"] if line["product_id"] == args["product_id"]), None)
        if item is None:
            raise Rejected("not_found")
        amount = cents(item["price"]) * item["quantity"]
        action = args["action"]
        replacement_id = None
        replacement_price_cents = None
        if action == "cancel":
            if order["status"] != "processing":
                raise Rejected("not_cancellable")
        else:
            if order["status"] != "delivered":
                raise Rejected("not_delivered")
            metadata = conn.execute("SELECT body FROM retail_state WHERE kind='fulfillment' AND id=?",
                                    (order["order_id"],)).fetchone()
            if not metadata:
                raise Rejected("delivery_date_unverified")
            delivery = date.fromisoformat(json.loads(metadata["body"])["delivered_at"])
            store, merchant = self.snapshot(conn)
            product = store.product(item["product_id"])
            if product is None:
                raise Rejected("not_found")
            days = (date.today() - delivery).days
            electronic = product.category in {"electronics", "tech"}
            window = 15 if electronic and not args.get("original_condition") else 30
            if days < 0 or days > window or (not args.get("original_condition") and not electronic):
                raise Rejected("outside_policy")
            if action == "exchange":
                replacement = store.product(args.get("replacement_id", ""))
                original_family = product.variant_of or product.product_id
                if replacement is None or (replacement.variant_of or replacement.product_id) != original_family:
                    raise Rejected("invalid_replacement")
                if replacement.has_options or replacement.product_id == product.product_id:
                    raise Rejected("invalid_replacement")
                available = replacement.in_stock and merchant._state_row(replacement.product_id)["stock"] >= item["quantity"]
                if available:
                    replacement_id = replacement.product_id
                    replacement_price_cents = self.price_cents(conn, replacement) * item["quantity"]
                elif args.get("refund_if_unavailable"):
                    action = "refund"
                else:
                    raise Rejected("replacement_unavailable")

        return {
            "order_id": order["order_id"], "object_revision": self._revision(conn, "order", order["order_id"]),
            "product_id": item["product_id"], "quantity": item["quantity"], "action": action,
            "amount_cents": amount, "replacement_id": replacement_id, "replacement_price_cents": replacement_price_cents,
            "replacement_revision": self._revision(conn, "inventory", replacement_id) if replacement_id else None,
            "currency": order["currency"], "policy_version": self.policy_digest,
        }

    def aftercare_options(self, conn, principal, order_id, product_id):
        """T12.2/L-d: shared eligibility facts for one owned order line (same rules as _aftercare_quote)."""
        self._scope(principal, "shopping")
        order = self.order(conn, principal, order_id)
        if not order:
            raise Rejected("not_found")
        item = next((line for line in order["items"] if line["product_id"] == product_id), None)
        if item is None:
            raise Rejected("not_found")
        key = f"{order['order_id']}:{product_id}"
        existing_row = conn.execute(
            "SELECT body FROM retail_state WHERE kind='aftercare' AND id=?", (key,),
        ).fetchone()
        existing = json.loads(existing_row["body"]) if existing_row else None
        order_revision = self._revision(conn, "order", order["order_id"])
        quantity = int(item["quantity"])
        line_amount = cents(item["price"]) * quantity
        policy_version = (existing or {}).get("policy_version") if existing else self.policy_digest
        source = next((policy for policy in self.policies
                       if policy.id == "returns" and policy.version == policy_version), None)
        base = {
            "order_id": order["order_id"], "product_id": product_id,
            "order_revision": order_revision, "quantity": quantity,
            "line_amount_cents": line_amount, "currency": order["currency"],
            "policy_version": policy_version,
            "policy_source": {"source": f"retail:policy:{source.id}", "version": source.version} if source else None,
            "existing_aftercare": existing,
        }
        if existing is not None:
            return base | {
                "actions": [{"action": action, "available": False, "reason": "already_processed",
                             "requires_condition_answer": False}
                            for action in ("cancel", "return", "refund", "exchange")],
                "replacement_options": [],
            }
        actions = [{"action": "cancel",
                    "available": order["status"] == "processing",
                    "reason": None if order["status"] == "processing" else "invalid_order_status",
                    "requires_condition_answer": False}]
        base_reason = None
        product = None
        delivered_days = None
        store, merchant = self.snapshot(conn)
        product = store.product(product_id)
        if order["status"] != "delivered":
            base_reason = "not_delivered"
        else:
            meta = conn.execute("SELECT body FROM retail_state WHERE kind='fulfillment' AND id=?",
                                (order["order_id"],)).fetchone()
            if meta is None:
                base_reason = "delivery_date_unverified"
            elif product is None:
                base_reason = "not_found"
            else:
                delivered = date.fromisoformat(json.loads(meta["body"])["delivered_at"])
                delivered_days = (date.today() - delivered).days
                if delivered_days < 0 or delivered_days > 30:
                    base_reason = "outside_policy"
        electronic = bool(product is not None and product.category in {"electronics", "tech"})
        requires_condition = (base_reason is None and
                              (not electronic or (electronic and 15 < int(delivered_days) <= 30)))
        replacements = []
        if product is not None:
            family_root = product.variant_of or product.product_id
            candidates = []
            seen_ids = set()
            for root in store.products.values():
                for candidate in [root, *getattr(root, "variants", [])]:
                    if candidate.product_id in seen_ids:
                        continue
                    seen_ids.add(candidate.product_id)
                    candidates.append(candidate)
            for candidate in candidates:
                if candidate.product_id == product.product_id or candidate.has_options:
                    continue
                if (candidate.variant_of or candidate.product_id) != family_root:
                    continue
                stock = merchant._state_row(candidate.product_id)["stock"]
                replacements.append({
                    "product_id": candidate.product_id, "title": candidate.title,
                    "price_cents": self.price_cents(conn, candidate),
                    "in_stock": bool(candidate.in_stock), "quantity_available": stock,
                })
            replacements.sort(key=lambda item_: item_["product_id"])
        for action in ("return", "refund", "exchange"):
            available = base_reason is None
            reason = base_reason
            action_requires = requires_condition
            if base_reason is None and action == "exchange":
                if not replacements:
                    available = False
                    reason = "replacement_unavailable"
                elif not any(opt["in_stock"] and opt["quantity_available"] >= quantity for opt in replacements):
                    available = False
                    reason = "replacement_unavailable"
                elif requires_condition:
                    reason = "condition_required"
            elif base_reason is None and requires_condition:
                reason = "condition_required"
            actions.append({"action": action, "available": available, "reason": reason,
                            "requires_condition_answer": action_requires})
        return base | {"actions": actions, "replacement_options": replacements}

    def _aftercare_version(self, conn, principal, args):
        try:
            return {"quote": self._aftercare_quote(conn, principal, args)}
        except Rejected as error:
            return {"aftercare_state": str(error), "order_revision": self._revision(conn, "order", args["order_id"])}

    def _aftercare(self, conn, principal, args):
        lock_retail_write(conn)
        quote = self._aftercare_quote(conn, principal, args)
        order = self.order(conn, principal, quote["order_id"])
        key = f"{order['order_id']}:{quote['product_id']}"
        action = quote["action"]
        store, merchant = self.snapshot(conn)
        if action == "cancel":
            self._stock_change(conn, store, merchant, quote["product_id"], quote["quantity"])
        if action == "exchange":
            self._stock_change(conn, store, merchant, quote["replacement_id"], -quote["quantity"])
        self._write(conn, "aftercare", key, principal.actor_id, quote)
        status = {"cancel": "cancelled", "refund": "refunded", "return": "return_initiated",
                  "exchange": "return_initiated"}[action]
        current = self.order(conn, principal, quote["order_id"])
        dispositions = [line["aftercare"] for line in current["items"]]
        if all(dispositions):
            actions = {disposition["action"] for disposition in dispositions}
            current["status"] = status if len(actions) == 1 else "return_initiated"
            normalized = self.order_type.model_validate(current)
            self._write(conn, "order", quote["order_id"], principal.actor_id, normalized.model_dump(mode="json"))
        read_back = conn.execute("SELECT body FROM retail_state WHERE kind = 'aftercare' AND id = ? AND owner = ?",
                                 (key, principal.actor_id)).fetchone()
        if not read_back or read_back["body"] != canonical(quote):
            raise Rejected("verification_failed")
        return {"order": self.order(conn, principal, quote["order_id"]), "aftercare": quote}

    async def _search(self, conn, principal, args):
        context = self._customer(principal)
        store, _ = self.snapshot(conn)
        query = args["query"]
        attributes = args.get("attributes", {})
        category = args.get("category")
        exact = store.product(query.strip().upper()) if not attributes and not category else None
        if exact is not None:
            products = [exact]
        else:
            products = await store.search_products(
                context, query, self.search_filters(attributes=attributes, category=category), limit=25,
            )
        budget = args.get("max_price_cents")
        items = [self._product_view(conn, store.product(item.product_id)) for item in products
                 if (item.in_stock or not args.get("in_stock_only", True)) and
                    (budget is None or self.price_cents(conn, item) <= budget)][:8]
        return {"products": items, "ui": {"component": "products", "payload": {"items": items}}}

    async def _recommend(self, conn, principal, args, *, storage=None):
        from cartremedy.ollama import ProviderError

        self._scope(principal, "shopping")
        store, _ = self.snapshot(conn)
        profiles = {
            product.product_id: " ".join(filter(None, [product.title, product.category, product.short_description]))
            for product in store.products.values()
        }
        version = digest(profiles)
        query = re.sub(r"\bweb[ -]+camera\b", "webcam", str(args.get("query") or "products"), flags=re.IGNORECASE)
        query_input = "Instruct: Retrieve retail products matching the shopper's need.\nQuery: " + query
        old = self.catalog_embeddings
        try:
            if old and old[0] == version:
                model, (vector,) = await embed([query_input], storage=storage)
                if model != old[1]:
                    old = None
            if not old or old[0] != version:
                model, vectors = await embed([*profiles.values(), query_input], storage=storage)
                old = (version, model, dict(zip(profiles, vectors[:-1])))
                self.catalog_embeddings = old
                vector = vectors[-1]
        except ProviderError:
            return await self._recommend_lexical(conn, principal, store, query, args.get("max_price_cents"))
        budget = args.get("max_price_cents")
        allowed = [product for product in store.products.values() if product.in_stock and
                   (budget is None or self.price_cents(conn, product) <= budget)]
        documents = [Document(id=product.product_id, version=version, roles={"shopping"},
                              body=profiles[product.product_id]) for product in allowed]
        index = PolicyIndex(documents, [old[2][doc.id] for doc in documents])
        ranked = index.rank(query, vector, principal.role)
        products = [self._product_view(conn, store.product(sku)) for sku in ranked["hybrid"]]
        return {"products": products, "source": "retail:catalog", "index_version": version,
                "ui": {"component": "products", "payload": {"items": products}}}

    async def _recommend_lexical(self, conn, principal, store, query, budget):
        context = self._customer(principal)
        ranked = await store.search_products(
            context, query, self.search_filters(), limit=25,
        )
        items = [self._product_view(conn, store.product(item.product_id)) for item in ranked
                 if item.in_stock and (budget is None or self.price_cents(conn, item) <= budget)][:8]
        fallback = "lexical"
        if not items and budget is not None:
            allowed = [product for product in store.products.values() if product.in_stock and
                       self.price_cents(conn, product) <= budget]
            allowed.sort(key=lambda product: (self.price_cents(conn, product), -(product.rating or 0), product.product_id))
            items = [self._product_view(conn, product) for product in allowed[:8]]
            fallback = "lexical_budget"
        return {"products": items, "source": "retail:catalog", "fallback": fallback,
                "ui": {"component": "products", "payload": {"items": items}}}

    async def _policies(self, conn, principal, args):
        context = self._customer(principal)
        store, _ = self.snapshot(conn)
        policies = await store.search_policies(context, args["query"])
        return {"policies": [p.model_dump(mode="json") | {"source": f"retail:policy:{p.policy_id}",
                                                         "version": self.policy_digest} for p in policies]}

    async def _hybrid_policy(self, conn, principal, args, *, storage=None):
        from cartremedy.ollama import ProviderError

        if principal.tenant_id != TENANT:
            raise Rejected("denied")
        query = args["query"]
        try:
            if self.policy_index is None:
                model, vectors = await embed([policy.body for policy in self.policies] + [query], storage=storage)
                self.policy_index = PolicyIndex(self.policies, vectors[:-1])
                self.embedding_digest = model
                vector = vectors[-1]
            else:
                model, (vector,) = await embed([query], storage=storage)
                if model != self.embedding_digest:
                    self.policy_index = None
                    return await self._hybrid_policy(conn, principal, args, storage=storage)
        except (ProviderError, TimeoutError):
            lexical = await self._policies(conn, principal, args)
            return {
                "policies": lexical["policies"],
                "fallback": "lexical",
            }
        ranked = self.policy_index.rank(query, vector, principal.role)
        ordered = {policy.id: policy for policy in self.policies}
        return {"policies": [{"id": key, "version": ordered[key].version, "source": f"retail:policy:{key}",
                              "text": ordered[key].body} for key in ranked["hybrid"]],
                "model_digest": self.embedding_digest}

    async def _hours(self, conn, principal, args):
        if principal.tenant_id != TENANT:
            raise Rejected("denied")
        try:
            return await read_store_hours()
        except (TimeoutError, RuntimeError) as error:
            raise Rejected("mcp_unavailable") from error

    def _product_tool(self, conn, principal, args):
        self._scope(principal, "shopping")
        product = self.product(conn, args["product_id"])
        if product is None:
            raise Rejected("not_found")
        if product.get("variant_of"):
            product = self.product(conn, product["variant_of"])
        return {
            "product_id": product["product_id"], "title": product["title"], "price": product["price"],
            "in_stock": product["in_stock"], "currency": product["currency"],
            "short_description": product.get("short_description"),
            "variants": [{key: variant[key] for key in ("product_id", "option_values", "price", "in_stock")}
                         for variant in product["variants"]],
        }

    def _order_tool(self, conn, principal, args):
        order = self.order(conn, principal, args["order_id"])
        if order is None:
            raise Rejected("not_found")
        return {"order": order, "ui": {"component": "order_status", "payload": {"order": order}}}

    async def _preferences(self, conn, principal, args):
        store, _ = self.snapshot(conn)
        context = self._customer(principal)
        return (await store.get_preferences(context)).model_dump(mode="json", include={"preferences", "loyalty_tier"})

    def registry(self, storage=None):
        registry = ToolRegistry()
        for tool in (
            ToolDef("find_products", "Search the English Retail catalog by English phrase and optional budget", fields(
                ("query",), query=text_field(), max_price_cents=integer_field(), category=text_field(80),
                in_stock_only={"type": "boolean"}, attributes={"type": "object", "additionalProperties": text_field(80), "maxProperties": 8},
            ), SHOPPING, self._search, parallel_read=True),
            ToolDef("recommend_products", "Find in-stock recommendations using semantic and keyword catalog search.",
                    fields(query={"type": "string", "maxLength": 256}, max_price_cents=integer_field()), SHOPPING, partial(self._recommend, storage=storage)),
            ToolDef("get_product", "Read a product by SKU, including variant SKUs, options, prices and stock.",
                    fields(("product_id",), product_id=text_field(80)), SHOPPING, self._product_tool,
                    parallel_read=True),
            ToolDef("get_cart", "Read the actor's cart before checkout. For placed orders use list_orders or get_order.", fields(), SHOPPING,
                    lambda conn, principal, args: self.cart(conn, principal), parallel_read=True),
            ToolDef("get_order", "Read one owned order", fields(("order_id",), order_id=text_field(80)),
                    SHOPPING, self._order_tool, parallel_read=True),
            ToolDef("list_orders", "List the actor's placed and delivered orders. Check this first for exchange, return, refund, or cancellation requests.", fields(), SHOPPING,
                    lambda conn, principal, args: {"orders": self.orders(conn, principal)}, parallel_read=True),
            ToolDef("search_policy", "Search versioned policy sources", fields(("query",), query=text_field()),
                    SHOPPING, self._policies, parallel_read=True),
            ToolDef("retrieve_policy", "Retrieve current versioned Retail policies by lexical and semantic search.",
                    fields(("query",), query=text_field()), SHOPPING | MERCHANT, partial(self._hybrid_policy, storage=storage)),
            ToolDef("store_hours", "Read store hours through the local read-only MCP service.",
                    fields(), SHOPPING, self._hours),
            ToolDef("preferences", "Read sandbox shopping preferences", fields(), SHOPPING, self._preferences),
            ToolDef("aftercare", "Stage an approval proposal for one owned item's cancellation, return, refund or same-family exchange (nothing is applied until user approval). "
                    "First check list_orders/get_order and get_product for variant stock/price; non-electronic returns/exchanges/refunds require user-confirmed original_condition=true — ask if not yet confirmed.",
                    fields(("order_id", "product_id", "action"),
                           order_id=text_field(80) | {"description": "Owned order ID."},
                           product_id=text_field(80) | {"description": "Original item SKU currently in the order (NOT the target replacement SKU)."},
                           action={"type": "string", "enum": ["cancel", "return", "refund", "exchange"]},
                           replacement_id=text_field(80) | {"description": "Target replacement variant SKU when action is 'exchange'."},
                           original_condition={"type": "boolean", "description": "Whether the delivered item is in original condition."},
                           refund_if_unavailable={"type": "boolean", "description": "When action is 'exchange' and replacement_id is out of stock, fall back to refunding original payment method."}),
                    SHOPPING, self._aftercare, self._aftercare_version, self._aftercare_quote),
            ToolDef("set_cart_quantity", "Stage an approval proposal to set an observed in-stock SKU and quantity in the user's cart (does not modify the cart or place an order until user approval). "
                    "After approval, read the cart before staging checkout.",
                    fields(("product_id", "quantity"), product_id=text_field(80), quantity=integer_field(0, 100)),
                    SHOPPING,
                    lambda conn, principal, args: self.update_cart(conn, principal, args["product_id"], args["quantity"]),
                    self._cart_update_version, self._cart_update_preview),
            ToolDef("checkout", "Propose a fictional checkout for the current cart. Explicit maximum cents required.",
                    fields(("max_total_cents",), max_total_cents=integer_field()), SHOPPING, self._checkout,
                    self._checkout_versions, self._checkout_authorize),
        ):
            registry.add(tool)
        from .merchant import MerchantOperations

        MerchantOperations(self, storage).register(registry)
        registry.add(ToolDef(
            "investigate_incident", "Read the latest stock shortage, affected orders and current restock need. "
            "Omit the ID or pass latest for the latest event. Use the event ID for a specific event.",
            fields(incident_id=text_field(80)), MERCHANT,
            lambda conn, principal, args: RetailEvents.read_incident(conn, self, principal, args.get("incident_id")),
        ))
        if storage is not None:
            from cartremedy.knowledge import KnowledgeBase

            kb = KnowledgeBase(storage)

            async def _search_kb(_conn, principal, args):
                return await kb.query(principal, args["query"], limit=args.get("limit", 5))

            registry.add(ToolDef(
                "search_knowledge",
                "Search the versioned domain knowledge base (policies, manuals, product guides) with citations. "
                "Never use for live stock or live prices (use product/SQL tools for live business data).",
                fields(("query",), query=text_field(300), limit=integer_field(1, 10)),
                SHOPPING | MERCHANT, _search_kb,
            ))
            events_svc = RetailEvents(storage, self)
            registry.add(ToolDef(
                "subscribe_alert",
                "Subscribe to an in-app restock ('stock') or price-drop ('price') notification for a product SKU.",
                fields(("product_id", "condition"),
                       product_id=text_field(80),
                       condition={"type": "string", "enum": ["stock", "price"]},
                       max_cents=integer_field(1, 10_000_000)),
                SHOPPING,
                lambda _c, p, a: {"subscription_id": events_svc.subscribe(p, a["product_id"], a["condition"], a.get("max_cents")), "status": "subscribed"},
            ))
            registry.add(ToolDef(
                "list_notifications",
                "List the shopper's active alert subscriptions and triggered in-app notifications.",
                fields(), SHOPPING,
                lambda _c, p, _a: {"subscriptions": events_svc.subscriptions(p), "notifications": events_svc.notifications(p)},
                parallel_read=True,
            ))
            registry.add(ToolDef(
                "cancel_subscription",
                "Cancel an active alert subscription owned by the shopper.",
                fields(("subscription_id",), subscription_id=text_field(80)),
                SHOPPING,
                lambda _c, p, a: {"cancelled": events_svc.cancel(p, a["subscription_id"])},
            ))
        return registry
