"""Isolated Medusa v2 Store/Admin REST adapter (separate backend namespace, no Retail dual-write)."""

import hashlib
import json
from typing import Any

import httpx

from cartremedy.governance import Rejected, ToolDef, ToolRegistry, canonical

BACKEND_ID = "medusa"
SHOPPING = frozenset({"shopping"})
MERCHANT = frozenset({"merchant"})

# Official Medusa v2 capability matrix (https://docs.medusajs.com/api/store, /api/admin)
CAPABILITIES = {
    "catalog_search": True,
    "cart_read_write": True,
    "simulated_checkout": True,
    "merchant_inventory_update": True,
    "merchant_sql_analytics": False,
    "automated_aftercare_refund": False,
}


def _digest(data: Any) -> str:
    return hashlib.sha256(canonical(data).encode()).hexdigest()


class MedusaAdapter:
    """Thin, version-checked adapter over a local Medusa v2 instance (MIT license)."""

    def __init__(
        self,
        base_url: str,
        *,
        publishable_key: str,
        admin_token: str = "",
        location_id: str = "sloc_default",
        transport: httpx.BaseTransport | None = None,
    ):
        if not base_url.startswith(("http://127.0.0.1:", "http://localhost:")):
            raise ValueError("MedusaAdapter requires a local HTTP endpoint")
        self.base_url = base_url.rstrip("/")
        self.publishable_key = publishable_key
        self.admin_token = admin_token
        self.location_id = location_id
        self.transport = transport

    def _client(self, role: str) -> httpx.Client:
        headers = {"Content-Type": "application/json"}
        if role == "shopping":
            headers["x-publishable-api-key"] = self.publishable_key
        elif role == "merchant":
            if not self.admin_token:
                raise Rejected("merchant_token_missing")
            headers["Authorization"] = f"Bearer {self.admin_token}"
        else:
            raise Rejected("denied")
        return httpx.Client(
            base_url=self.base_url, headers=headers, transport=self.transport,
            trust_env=False, follow_redirects=False, timeout=20,
        )

    def search_products(self, query: str, limit: int = 8) -> dict:
        with self._client("shopping") as client:
            resp = client.get("/store/products", params={"q": query, "limit": limit})
        if resp.status_code != 200:
            raise Rejected(f"medusa_http_{resp.status_code}")
        products = resp.json().get("products", [])
        return {
            "backend": BACKEND_ID,
            "products": [
                {
                    "product_id": p["id"],
                    "title": p.get("title", ""),
                    "handle": p.get("handle", ""),
                    "variants": [
                        {"variant_id": v["id"], "sku": v.get("sku"), "title": v.get("title", "")}
                        for v in p.get("variants", [])
                    ],
                }
                for p in products
            ],
        }

    def create_cart_and_add(self, variant_id: str, quantity: int, cart_id: str | None = None) -> dict:
        if quantity < 1 or quantity > 100:
            raise Rejected("invalid_quantity")
        with self._client("shopping") as client:
            if not cart_id:
                region_id = None
                reg_resp = client.get("/store/regions")
                if reg_resp.status_code == 200 and reg_resp.json().get("regions"):
                    region_id = reg_resp.json()["regions"][0]["id"]
                body = {"region_id": region_id} if region_id else {}
                created = client.post("/store/carts", json=body)
                if created.status_code not in (200, 201):
                    raise Rejected(f"medusa_http_{created.status_code}")
                cart_id = created.json()["cart"]["id"]
            added = client.post(
                f"/store/carts/{cart_id}/line-items",
                json={"variant_id": variant_id, "quantity": quantity},
            )
            if added.status_code not in (200, 201):
                raise Rejected(f"medusa_http_{added.status_code}")
            cart = added.json()["cart"]
        return {"backend": BACKEND_ID, "cart_id": cart["id"], "items": cart.get("items", []),
                "total": cart.get("total"), "currency_code": cart.get("currency_code", "usd")}

    def complete_cart(self, cart_id: str, *, idempotency_key: str) -> dict:
        with self._client("shopping") as client:
            # Ensure address, shipping method, and default test payment session are initialized for real Medusa v2 carts
            addr = {
                "email": "shopper@cartremedy.local",
                "shipping_address": {
                    "first_name": "Cart", "last_name": "Shopper",
                    "address_1": "100 Test St", "city": "Copenhagen",
                    "country_code": "dk", "postal_code": "1000",
                },
            }
            upd = client.post(f"/store/carts/{cart_id}", json=addr)
            if upd.status_code == 200:
                opts = client.get("/store/shipping-options", params={"cart_id": cart_id})
                if opts.status_code == 200 and opts.json().get("shipping_options"):
                    opt_id = opts.json()["shipping_options"][0]["id"]
                    client.post(f"/store/carts/{cart_id}/shipping-methods", json={"option_id": opt_id})
                pc = client.post("/store/payment-collections", json={"cart_id": cart_id})
                if pc.status_code in (200, 201) and pc.json().get("payment_collection"):
                    pc_id = pc.json()["payment_collection"]["id"]
                    client.post(
                        f"/store/payment-collections/{pc_id}/payment-sessions",
                        json={"provider_id": "pp_system_default"},
                    )
            resp = client.post(
                f"/store/carts/{cart_id}/complete",
                headers={"Idempotency-Key": idempotency_key},
                json={},
            )
        if resp.status_code not in (200, 201):
            raise Rejected(f"medusa_http_{resp.status_code}")
        data = resp.json()
        if data.get("type") != "order" or "order" not in data:
            raise Rejected("medusa_checkout_incomplete")
        order = data["order"]
        return {"backend": BACKEND_ID, "order_id": order["id"], "status": order.get("status", "pending"),
                "total": order.get("total"), "currency_code": order.get("currency_code", "usd")}

    def get_inventory_level(self, inventory_item_id: str) -> dict:
        with self._client("merchant") as client:
            resp = client.get(f"/admin/inventory-items/{inventory_item_id}")
        if resp.status_code != 200:
            raise Rejected(f"medusa_http_{resp.status_code}")
        item = resp.json()["inventory_item"]
        levels = item.get("location_levels", [])
        level = next((l for l in levels if l.get("location_id") == self.location_id), levels[0] if levels else None)
        stocked = int(level.get("stocked_quantity", 0)) if level else 0
        return {
            "backend": BACKEND_ID,
            "inventory_item_id": item["id"],
            "location_id": level["location_id"] if level else self.location_id,
            "stocked_quantity": stocked,
            "version_digest": _digest({"id": item["id"], "stocked_quantity": stocked}),
        }

    def update_inventory_level(self, inventory_item_id: str, stocked_quantity: int) -> dict:
        if stocked_quantity < 0 or stocked_quantity > 10_000_000:
            raise Rejected("invalid_quantity")
        with self._client("merchant") as client:
            resp = client.post(
                f"/admin/inventory-items/{inventory_item_id}/location-levels/{self.location_id}",
                json={"stocked_quantity": stocked_quantity},
            )
        if resp.status_code not in (200, 201):
            raise Rejected(f"medusa_http_{resp.status_code}")
        return {"backend": BACKEND_ID, "inventory_item_id": inventory_item_id,
                "location_id": self.location_id, "stocked_quantity": stocked_quantity}

    def reconcile_inventory_update(self, inventory_item_id: str, target_quantity: int) -> dict:
        level = self.get_inventory_level(inventory_item_id)
        if level["stocked_quantity"] == target_quantity:
            return {"confirmed": True, "data": level}
        return {"confirmed": False, "observed": level}

    def reconcile_cart_complete(self, cart_id: str) -> dict:
        with self._client("shopping") as client:
            resp = client.get(f"/store/carts/{cart_id}")
        if resp.status_code != 200:
            return {"confirmed": False, "http_status": resp.status_code}
        cart = resp.json().get("cart", {})
        if cart.get("completed_at"):
            return {"confirmed": True, "data": {"backend": BACKEND_ID, "cart_id": cart_id, "status": "completed"}}
        return {"confirmed": False, "cart_id": cart_id}

    def unsupported_aftercare(self, *_args, **_kwargs):
        raise Rejected("unsupported_on_medusa")

    def registry(self) -> ToolRegistry:
        reg = ToolRegistry()
        reg.add(ToolDef(
            "medusa_search_products", "Search products in the isolated local Medusa v2 store.",
            {"type": "object", "additionalProperties": False, "required": ["query"],
             "properties": {"query": {"type": "string", "minLength": 1, "maxLength": 200},
                            "limit": {"type": "integer", "minimum": 1, "maximum": 20}}},
            SHOPPING, lambda _c, _p, a: self.search_products(a["query"], a.get("limit", 8)), parallel_read=True,
        ))
        reg.add(ToolDef(
            "medusa_stage_cart_item", "Stage adding a Medusa variant to a local Medusa cart (requires approval).",
            {"type": "object", "additionalProperties": False, "required": ["variant_id", "quantity"],
             "properties": {"variant_id": {"type": "string", "minLength": 1},
                            "quantity": {"type": "integer", "minimum": 1, "maximum": 100},
                            "cart_id": {"type": "string", "minLength": 1}}},
            SHOPPING,
            lambda _c, _p, a: self.create_cart_and_add(a["variant_id"], a["quantity"], a.get("cart_id")),
            lambda _c, _p, a: {"backend": BACKEND_ID, "variant_id": a["variant_id"], "quantity": a["quantity"]},
            lambda _c, _p, a: {"backend": BACKEND_ID, "action": "add_to_cart", **a},
            remote=True,
        ))
        reg.add(ToolDef(
            "medusa_complete_cart", "Stage completing a Medusa cart into a simulated order (requires approval).",
            {"type": "object", "additionalProperties": False, "required": ["cart_id"],
             "properties": {"cart_id": {"type": "string", "minLength": 1}}},
            SHOPPING,
            lambda _c, _p, a: self.complete_cart(a["cart_id"], idempotency_key=_digest(a)),
            lambda _c, _p, a: {"backend": BACKEND_ID, "cart_id": a["cart_id"]},
            lambda _c, _p, a: {"backend": BACKEND_ID, "action": "complete_cart", "cart_id": a["cart_id"]},
            remote=True,
            reconcile=lambda _c, _p, a, _b: self.reconcile_cart_complete(a["cart_id"]),
        ))
        reg.add(ToolDef(
            "medusa_update_inventory", "Stage updating stocked_quantity for a Medusa inventory item (requires approval).",
            {"type": "object", "additionalProperties": False, "required": ["inventory_item_id", "stocked_quantity"],
             "properties": {"inventory_item_id": {"type": "string", "minLength": 1},
                            "stocked_quantity": {"type": "integer", "minimum": 0, "maximum": 10000000}}},
            MERCHANT,
            lambda _c, _p, a: self.update_inventory_level(a["inventory_item_id"], a["stocked_quantity"]),
            lambda _c, _p, a: self.get_inventory_level(a["inventory_item_id"]),
            lambda _c, _p, a: {"backend": BACKEND_ID, "action": "update_inventory", **a},
            remote=True,
            reconcile=lambda _c, _p, a, _b: self.reconcile_inventory_update(a["inventory_item_id"], a["stocked_quantity"]),
        ))
        return reg
