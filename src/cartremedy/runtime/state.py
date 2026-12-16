"""Typed durable state for the CartRemedy host."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue

Role = Literal["shopping", "merchant"]
Status = Literal[
    "created", "running", "waiting_user", "waiting_approval", "verifying",
    "succeeded", "partial", "failed", "cancelled", "budget_exhausted",
]


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Principal(Record):
    actor_id: str
    role: Role
    tenant_id: str


class Session(Record):
    id: str
    principal: Principal
    profile: Literal["basic", "full"] = "basic"
    state_version: int = Field(default=0, ge=0)
    created_at: datetime


class Goal(Record):
    id: str
    source_message_id: str
    text: str
    predicate: dict[str, JsonValue] = Field(default_factory=dict)
    status: Literal["open", "satisfied", "rejected"] = "open"
    revision: int = Field(default=0, ge=0)
    explicit: bool = True


class Constraint(Goal):
    pass


class PlanStep(Record):
    id: str
    goal_ids: list[str] = Field(default_factory=list)
    dependency_ids: list[str] = Field(default_factory=list)
    action_type: str
    condition: dict[str, JsonValue] = Field(default_factory=dict)
    status: Literal["pending", "running", "completed", "failed", "skipped"] = "pending"
    receipt_id: str | None = None


class Budget(Record):
    max_rounds: int = Field(default=12, gt=0)
    max_tools: int = Field(default=20, ge=0)
    max_output_tokens: int = Field(default=12288, gt=0)
    max_seconds: float = Field(default=600, gt=0)
    rounds: int = Field(default=0, ge=0)
    tools: int = Field(default=0, ge=0)
    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)


class TaskState(Record):
    id: str
    session_id: str
    revision: int = Field(default=0, ge=0)
    status: Status = "created"
    goals: list[Goal] = Field(default_factory=list)
    constraints: list[Constraint] = Field(default_factory=list)
    plan: list[PlanStep] = Field(default_factory=list)
    completed_steps: list[str] = Field(default_factory=list)
    pending_approval: str | None = None
    continues_task: str | None = None
    budget: Budget = Field(default_factory=Budget)


class Event(Record):
    id: str
    session_id: str
    task_id: str
    seq: int
    type: str
    timestamp: datetime
    payload: dict[str, JsonValue]
    trace_id: str
