"""Unified trusted Domain Registry and capability contracts for Inventory, Checkout, Aftercare, and Analytics."""

from dataclasses import dataclass
from typing import Protocol

from .runtime.state import PlanStep, Principal, TaskState


class DomainAdapter(Protocol):
    kind: str
    roles: frozenset[str]
    required_tools: frozenset[str]
    allowed_tools: frozenset[str]

    def validate_goal(
        self,
        proposed,
        text: str,
        refs: set[str],
        source_refs: list[str],
        *,
        parent: TaskState | None = None,
    ) -> tuple[str | None, dict]:
        ...

    def validate_step(
        self,
        step,
        goal,
        candidate_steps: list,
        allowed_reads: set[str],
        allowed_writes: set[str],
        text: str,
    ) -> tuple[str | None, dict]:
        ...

    def validate_plan_post(self, goals: list, plan: list[PlanStep], refs: set[str], text: str) -> None:
        ...

    def match_ready_effect(self, task: TaskState, tool_name: str, arguments: dict) -> PlanStep | None:
        ...


@dataclass
class DomainRegistry:
    _adapters: dict[str, DomainAdapter]

    def __init__(self) -> None:
        self._adapters = {}

    def register(self, adapter: DomainAdapter) -> None:
        if adapter.kind in self._adapters:
            raise ValueError(f"Duplicate domain adapter: {adapter.kind}")
        self._adapters[adapter.kind] = adapter

    def has(self, kind: str) -> bool:
        return kind in self._adapters

    def get(self, kind: str) -> DomainAdapter | None:
        return self._adapters.get(kind)

    def resolve(self, kind: str, principal: Principal, available_tools: set[str]) -> DomainAdapter | None:
        adapter = self._adapters.get(kind)
        if adapter is None:
            return None
        if principal.role not in adapter.roles:
            return None
        if not adapter.required_tools.issubset(available_tools):
            return None
        return adapter

    def available_for(self, principal: Principal, available_tools: set[str]) -> list[DomainAdapter]:
        return [
            adapter for adapter in self._adapters.values()
            if principal.role in adapter.roles and adapter.required_tools.issubset(available_tools)
        ]

    def match_ready_effect(self, task: TaskState, principal: Principal, available_tools: set[str], tool_name: str, arguments: dict) -> PlanStep | None:
        """Dispatch write-effect matching across all active model-structured goal kinds in task."""
        kinds = list(dict.fromkeys(
            g.predicate.get("kind") for g in task.goals
            if g.status == "open" and isinstance(g.predicate, dict) and g.predicate.get("kind")
        ))
        for kind in kinds:
            adapter = self.resolve(str(kind), principal, available_tools)
            if adapter is None:
                continue
            matched = adapter.match_ready_effect(task, tool_name, arguments)
            if matched is not None:
                return matched
        return None


def _build_default_registry() -> DomainRegistry:
    from .domains.aftercare import AftercareDomainAdapter
    from .domains.analytics import AnalyticsDomainAdapter
    from .domains.checkout import CheckoutDomainAdapter
    from .domains.inventory import InventoryDomainAdapter

    reg = DomainRegistry()
    reg.register(InventoryDomainAdapter())
    reg.register(CheckoutDomainAdapter())
    reg.register(AftercareDomainAdapter())
    reg.register(AnalyticsDomainAdapter())
    return reg


DOMAIN_REGISTRY = _build_default_registry()
