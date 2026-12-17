"""Analytics read-only domain adapter: multi-metric scoped SQL reads with zero writes permitted."""

from ..runtime.state import PlanStep, TaskState


class AnalyticsDomainAdapter:
    kind = "analytics_stock"
    roles = frozenset({"merchant"})
    required_tools = frozenset({"analyze_sales"})
    allowed_tools = frozenset({"analyze_sales", "get_listings"})

    def validate_goal(self, proposed, text: str, refs: set[str], source_refs: list[str], *, parent: TaskState | None = None) -> tuple[str | None, dict]:
        metric = proposed.metric
        if metric not in ("total_stock", "category_stock"):
            raise ValueError("analytics_metric_invalid")
        predicate: dict = {"kind": self.kind, "source_span": proposed.source, "metric": metric}
        if proposed.sort_order:
            predicate["sort_order"] = proposed.sort_order
        elif metric == "category_stock":
            predicate["sort_order"] = "desc"
        return None, predicate

    def validate_step(self, step, goal, candidate_steps: list, allowed_reads: set[str], allowed_writes: set[str], text: str) -> tuple[str | None, dict]:
        if step.action in allowed_writes:
            raise ValueError("analytics_write_forbidden")
        if step.action not in self.allowed_tools:
            raise ValueError("analytics_action")
        return None, {"predicate": self.kind, "metric": goal.predicate.get("metric")}

    def validate_plan_post(self, goals: list, plan: list[PlanStep], refs: set[str], text: str) -> None:
        if any(s.action_type not in self.allowed_tools for s in plan):
            raise ValueError("analytics_write_forbidden")

    def observe_read(self, step: PlanStep, arguments: dict | None, result: dict) -> dict | None:
        if result.get("status") != "ok":
            return None
        data = result.get("data") or {}
        if step.action_type == "analyze_sales":
            rows = data.get("rows")
            cols = data.get("columns")
            if not isinstance(rows, list) or not rows or not isinstance(cols, list) or not cols:
                return None
            return {
                "verified_fact": {
                    "kind": "analytics_rows",
                    "columns": [str(c) for c in cols],
                    "row_count": len(rows),
                    "rows": rows[:50],
                }
            }
        if step.action_type == "get_listings":
            listings = data.get("listings")
            if isinstance(listings, list) and listings:
                return {"verified_fact": {"kind": "catalog_read", "count": len(listings)}}
            if isinstance(data.get("listing"), dict):
                return {"verified_fact": {"kind": "catalog_read", "count": 1}}
            return None
        return None

    def match_ready_effect(self, task: TaskState, tool_name: str, arguments: dict) -> PlanStep | None:
        # Read-only analytics domain NEVER permits any write effect
        return None
