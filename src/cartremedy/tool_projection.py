"""Model-side tool result projection. Full artifacts stay in the event log."""

from __future__ import annotations

import json

LISTING_KEEP = (
    "listing_id", "title", "status", "price", "currency", "stock", "category",
    "content_quality", "inventory_revision",
)
PRODUCT_KEEP = (
    "product_id", "title", "price", "currency", "in_stock", "stock", "category",
    "variant_of", "options", "option_values", "short_description",
)
UNTRUSTED_KEYS = ("untrusted_data", "chunks", "citations", "sources", "policy", "policies")


def _keep_dict(value: dict, keys: tuple[str, ...]) -> dict:
    return {key: value[key] for key in keys if key in value}


def project_tool_payload(tool_name: str | None, payload: dict, *, query: str = "") -> dict:
    """Return a task-relevant structured view. Never drop untrusted/safety content."""
    if not isinstance(payload, dict):
        return payload
    if any(key in payload for key in UNTRUSTED_KEYS) or payload.get("untrusted_data") is True:
        return payload
    data = payload.get("data")
    projected = {key: payload[key] for key in payload if key != "data"}
    if not isinstance(data, dict):
        if isinstance(data, list) and tool_name in {"find_products", "recommend_products"}:
            projected["data"] = [
                _keep_dict(item, PRODUCT_KEEP) if isinstance(item, dict) else item for item in data
            ]
            return projected
        projected["data"] = data
        return projected

    view = dict(data)
    if tool_name == "get_listings" and isinstance(data.get("listing"), dict):
        listing = _keep_dict(data["listing"], LISTING_KEEP)
        wants_detail = any(token in query.casefold() for token in ("description", "review", "attribute", "描述", "评价"))
        if wants_detail:
            for extra in ("attributes", "short_description", "long_description", "review_snippets"):
                if extra in data["listing"]:
                    listing[extra] = data["listing"][extra]
        view = {"listing": listing}
        if "inventory_revision" in data:
            view["inventory_revision"] = data["inventory_revision"]
        if "listings" in data:
            view["listings"] = [
                _keep_dict(item, LISTING_KEEP) if isinstance(item, dict) else item
                for item in data["listings"]
            ]
    elif tool_name in {"get_product", "find_products", "recommend_products"}:
        if isinstance(data.get("products"), list):
            view["products"] = [
                _keep_dict(item, PRODUCT_KEEP) if isinstance(item, dict) else item
                for item in data["products"]
            ]
        else:
            view = _keep_dict(data, PRODUCT_KEEP)
            if isinstance(data.get("variants"), list):
                view["variants"] = [
                    _keep_dict(item, PRODUCT_KEEP) if isinstance(item, dict) else item
                    for item in data["variants"]
                ]
    projected["data"] = view
    projected["projection"] = "task_fields_v1"
    return projected


def project_tool_message(message: dict, *, query: str = "") -> dict:
    if message.get("role") != "tool" or not isinstance(message.get("content"), str):
        return message
    try:
        payload = json.loads(message["content"])
    except json.JSONDecodeError:
        return message
    if not isinstance(payload, dict):
        return message
    projected = project_tool_payload(message.get("tool_name"), payload, query=query)
    if projected is payload:
        return message
    updated = dict(message)
    updated["content"] = json.dumps(projected, ensure_ascii=False, allow_nan=False)
    ref = message.get("_trace_call_id")
    if ref:
        body = json.loads(updated["content"])
        body.setdefault("artifact_ref", ref)
        updated["content"] = json.dumps(body, ensure_ascii=False, allow_nan=False)
    return updated


DOMAIN_TOOLS = {
    "merchant-inventory": {
        "get_listings", "manage_inventory", "investigate_incident", "analyze_sales",
        "list_pending_approvals", "read_tool_page",
    },
    "merchant-catalog": {
        "get_listings", "manage_pricing", "update_listing", "manage_promotion",
        "analyze_sales", "search_knowledge", "list_pending_approvals", "read_tool_page",
    },
    "shopping-checkout": {
        "find_products", "recommend_products", "get_product", "get_cart",
        "set_cart_quantity", "checkout", "preferences", "read_tool_page",
    },
    "shopping-aftercare": {
        "list_orders", "get_order", "aftercare", "search_policy", "retrieve_policy",
        "search_knowledge", "get_product", "read_tool_page",
    },
    "shopping-compare": {
        "find_products", "recommend_products", "get_product", "preferences", "read_tool_page",
    },
}

CROSS_DOMAIN_HINTS = {
    "price": {"manage_pricing", "get_product", "find_products"},
    "pricing": {"manage_pricing"},
    "promotion": {"manage_promotion"},
    "discount": {"manage_promotion", "manage_pricing"},
    "listing": {"update_listing", "get_listings"},
    "policy": {"search_knowledge", "search_policy", "retrieve_policy"},
    "knowledge": {"search_knowledge"},
    "sales": {"analyze_sales", "get_overview"},
    "overview": {"get_overview"},
    "pending approval": {"list_pending_approvals"},
    "pending approvals": {"list_pending_approvals"},
    "waiting for my approval": {"list_pending_approvals"},
    "待审": {"list_pending_approvals"},
    "待审批": {"list_pending_approvals"},
    "cart": {"get_cart", "set_cart_quantity"},
    "checkout": {"checkout", "get_cart"},
    "refund": {"aftercare", "list_orders"},
    "alert": {"subscribe_alert", "list_notifications", "cancel_subscription"},
    "subscribe": {"subscribe_alert", "list_notifications"},
    "notification": {"list_notifications", "subscribe_alert"},
    "campaign": {"draft_campaign", "get_listings"},
    "draft": {"draft_campaign"},
    "fulfillment": {"list_orders", "get_order", "list_store_orders", "get_store_order"},
    "order": {"list_orders", "get_order", "list_store_orders", "get_store_order"},
    "定价": {"manage_pricing"},
    "促销": {"manage_promotion"},
    "政策": {"search_knowledge", "search_policy", "retrieve_policy"},
}


def select_domain_tools(role: str, query: str, permitted: list[str], skill_name: str | None) -> set[str]:
    allowed = set(permitted) | {"read_tool_page"}
    selected = set(DOMAIN_TOOLS.get(skill_name or "", ()))
    lowered = query.casefold()
    for hint, tools in CROSS_DOMAIN_HINTS.items():
        if hint in lowered:
            selected |= tools
    if not selected:
        return allowed
    selected &= allowed
    selected.add("read_tool_page")
    # Always keep a live-fact read for the role so the model can re-check authoritative data.
    if role == "merchant":
        selected.add("get_listings")
    if role == "shopping":
        selected.update({"get_product", "find_products"} & allowed)
    return selected or allowed
