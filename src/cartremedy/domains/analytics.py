"""Analytics read-only domain adapter: multi-metric scoped SQL reads with zero writes permitted."""

from ..runtime.state import PlanStep, TaskState


class AnalyticsDomainAdapter:
    kind = "analytics_stock"
    roles = frozenset({"merchant"})
    required_tools = frozenset({"analyze_sales"})
    allowed_tools = frozenset({"analyze_sales", "get_listings"})

    def match_ready_effect(self, task: TaskState, tool_name: str, arguments: dict) -> PlanStep | None:
        # Read-only analytics domain NEVER permits any write effect
        return None
