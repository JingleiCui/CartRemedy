"""Inventory domain adapter and NFKC-normalized structured catalog evidence lookup."""

import re
import unicodedata

from ..planner import guarded_inventory_step
from ..runtime.state import PlanStep, TaskState

_TOKEN_RE = re.compile(r"[a-z0-9]+")


def _norm(text: str) -> str:
    nfkc = unicodedata.normalize("NFKC", text or "").casefold()
    return " ".join(nfkc.split())


def _tokens(text: str) -> set[str]:
    return set(_TOKEN_RE.findall(_norm(text)))


def lookup_catalog_entries(listings: list[dict], query: str, *, max_candidates: int = 5) -> dict:
    """Deterministic NFKC/case-normalized catalog lookup: exact ID -> unique exact title -> unique token subset -> bounded ambiguity."""
    q_norm = _norm(query)
    if not q_norm or not listings:
        return {"status": "not_found", "query": query, "candidates": []}

    # 1. Exact listing_id / product_id match
    for item in listings:
        lid = str(item.get("listing_id") or item.get("product_id") or "")
        if lid and _norm(lid) == q_norm:
            return {
                "status": "matched",
                "match_type": "exact_id",
                "listing_id": lid,
                "title": item.get("title", ""),
                "stock": item.get("stock"),
                "entry": item,
            }

    # 2. Exact title match
    exact_titles = [item for item in listings if _norm(str(item.get("title", ""))) == q_norm]
    if len(exact_titles) == 1:
        item = exact_titles[0]
        return {
            "status": "matched",
            "match_type": "exact_title",
            "listing_id": str(item.get("listing_id") or item.get("product_id") or ""),
            "title": item.get("title", ""),
            "stock": item.get("stock"),
            "entry": item,
        }

    # 3. Token subset match (all query tokens present in title tokens)
    q_toks = _tokens(q_norm)
    if q_toks:
        subset_matches = [
            item for item in listings
            if q_toks.issubset(_tokens(str(item.get("title", ""))))
        ]
        if len(subset_matches) == 1:
            item = subset_matches[0]
            return {
                "status": "matched",
                "match_type": "unique_title_tokens",
                "listing_id": str(item.get("listing_id") or item.get("product_id") or ""),
                "title": item.get("title", ""),
                "stock": item.get("stock"),
                "entry": item,
            }
        if len(subset_matches) > 1:
            return {
                "status": "ambiguous",
                "query": query,
                "candidates": [
                    {
                        "listing_id": str(it.get("listing_id") or it.get("product_id") or ""),
                        "title": it.get("title", ""),
                        "stock": it.get("stock"),
                    }
                    for it in subset_matches[:max_candidates]
                ],
            }

    return {"status": "not_found", "query": query, "candidates": []}


class InventoryDomainAdapter:
    kind = "inventory_stock"
    roles = frozenset({"merchant"})
    required_tools = frozenset({"get_listings"})
    allowed_tools = frozenset({"get_listings", "manage_inventory", "analyze_sales"})

    def match_ready_effect(self, task: TaskState, tool_name: str, arguments: dict) -> PlanStep | None:
        if tool_name != "manage_inventory":
            return None
        return guarded_inventory_step(task.plan, arguments)
