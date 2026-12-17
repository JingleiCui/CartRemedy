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

    def validate_goal(self, proposed, text: str, refs: set[str], source_refs: list[str], *, parent: TaskState | None = None) -> tuple[str | None, dict]:
        from ..task_contract import inventory_intent_limits, inventory_revision_scope

        resource = proposed.resource or (source_refs[0] if len(source_refs) == 1 else None)
        if resource and (resource not in refs or resource not in source_refs):
            raise ValueError("goal_resource")
        if not resource and not proposed.lookup_query:
            raise ValueError("inventory_resource_missing")
        change = inventory_revision_scope(parent, text)
        limits = change[1:] if change else inventory_intent_limits(text)
        predicate: dict = {"kind": self.kind, "source_span": proposed.source}
        if proposed.lookup_query:
            predicate["lookup_query"] = proposed.lookup_query
        if limits is not None:
            predicate.update(stock_below=limits[0], target_stock=limits[1])
        return resource, predicate

    def validate_step(self, step, goal, candidate_steps: list, allowed_reads: set[str], allowed_writes: set[str], text: str) -> tuple[str | None, dict]:
        resource = step.resource or goal.target_ref
        if resource != goal.target_ref:
            raise ValueError("step_resource")
        if step.action not in self.allowed_tools:
            raise ValueError("inventory_action")
        condition: dict = {"predicate": self.kind}
        if step.action in allowed_writes:
            limits = (
                (goal.predicate["stock_below"], goal.predicate["target_stock"])
                if "stock_below" in goal.predicate and "target_stock" in goal.predicate
                else None
            )
            if not resource:
                raise ValueError("unbound_write_resource")
            if not limits or step.action != "manage_inventory" or (step.stock_below, step.target_stock) != limits:
                raise ValueError("write_without_contract")
            if not any(
                read.id in step.depends_on
                and read.goal_id == step.goal_id
                and read.resource in (None, resource)
                and read.action == "get_listings"
                for read in candidate_steps
            ):
                raise ValueError("missing_inventory_read")
            condition.update(stock_below=step.stock_below, target_stock=step.target_stock)
        elif step.action != "get_listings":
            raise ValueError("inventory_action")
        return resource, condition

    def validate_plan_post(self, goals: list, plan: list[PlanStep], refs: set[str], text: str) -> None:
        guarded_resources = {step.target_ref for step in plan if step.action_type == "manage_inventory"}
        if guarded_resources and guarded_resources != refs:
            raise ValueError("missing_conditional_branch")

    def observe_read(self, step: PlanStep, arguments: dict | None, result: dict) -> dict | None:
        if result.get("status") != "ok":
            return None
        data = result.get("data") or {}
        listing = data.get("listing")
        if (
            not isinstance(listing, dict)
            or (step.target_ref and str(listing.get("listing_id", "")).upper() != step.target_ref.upper())
            or type(listing.get("stock")) is not int
            or listing["stock"] < 0
        ):
            return None
        facts: dict = {
            "verified_stock": listing["stock"],
            "verified_fact": {
                "kind": "inventory_stock",
                "resource": str(listing.get("listing_id", "")).upper(),
                "stock": listing["stock"],
            },
        }
        if type(data.get("inventory_revision")) is int:
            facts["inventory_revision"] = data["inventory_revision"]
            facts["verified_fact"]["revision"] = data["inventory_revision"]
        return facts

    def match_ready_effect(self, task: TaskState, tool_name: str, arguments: dict) -> PlanStep | None:
        if tool_name != "manage_inventory":
            return None
        return guarded_inventory_step(task.plan, arguments)
