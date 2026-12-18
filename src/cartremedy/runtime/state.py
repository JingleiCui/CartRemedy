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
    target_ref: str | None = None
    priority: int = 0


class Constraint(Goal):
    kind: Literal["hard", "preference"] = "hard"
    active: bool = True


class PlanStep(Record):
    id: str
    goal_ids: list[str] = Field(default_factory=list)
    dependency_ids: list[str] = Field(default_factory=list)
    action_type: str
    target_ref: str | None = None
    resource_refs: list[str] = Field(default_factory=list)
    condition: dict[str, JsonValue] = Field(default_factory=dict)
    status: Literal["pending", "running", "completed", "failed", "skipped"] = "pending"
    receipt_id: str | None = None
    evidence_id: str | None = None
    version: int = Field(default=0, ge=0)


class ClarificationQuestion(Record):
    id: str
    intent_revision: int = Field(default=0, ge=0)
    missing_field: str
    prompt: str
    options: list[str] = Field(default_factory=list)
    status: Literal["open", "answered", "dismissed"] = "open"
    answer: str | None = None
    source_message_id: str | None = None
    answer_source_message_id: str | None = None


class IntentDelta(Record):
    revision: int = Field(default=0, ge=0)
    added_goals: list[str] = Field(default_factory=list)
    removed_goals: list[str] = Field(default_factory=list)
    updated_constraints: list[str] = Field(default_factory=list)
    target_refs: list[str] = Field(default_factory=list)
    clarification_needed: str | None = None
    source: Literal["deterministic", "model_structured"] = "deterministic"


class ProgressLedger(Record):
    signature: str | None = None
    verified_facts: list[str] = Field(default_factory=list)
    open_questions: list[str] = Field(default_factory=list)
    stagnation_count: int = Field(default=0, ge=0)
    ready_step_ids: list[str] = Field(default_factory=list)
    blocked_step_ids: list[str] = Field(default_factory=list)
    completed_receipts: list[str] = Field(default_factory=list)
    last_reason: str | None = None


class ContextManifest(Record):
    request_id: str
    plan_revision: int = 0
    context_digest: str = ""
    archived_call_refs: list[str] = Field(default_factory=list)
    output_reserve: int = 0
    protocol_reserve: int = 0
    visual_reserve: int = 0
    protected_constraint_ids: list[str] = Field(default_factory=list)
    active_tools: list[str] = Field(default_factory=list)
    task_revision: int = Field(default=0, ge=0)
    intent_revision: int = Field(default=0, ge=0)
    strategy_version: str = "harness-v2"
    context_window: int = Field(default=16384, ge=1024)
    estimator: str = "conservative_utf8_char_v1"
    estimated_input_tokens: int = Field(default=0, ge=0)
    soft_limit_tokens: int = Field(default=0, ge=0)
    hard_limit_tokens: int = Field(default=0, ge=0)
    compaction_stage: str = "C0"
    schema_digest: str = ""
    preserved_constraints: int = Field(default=0, ge=0)
    archived_tool_messages: int = Field(default=0, ge=0)
    segments: dict[str, int] = Field(default_factory=dict)
    actual_input_tokens: int | None = None
    actual_output_tokens: int | None = None
    profile_digest: str | None = None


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
    intent_revision: int = Field(default=0, ge=0)
    status: Status = "created"
    goals: list[Goal] = Field(default_factory=list)
    constraints: list[Constraint] = Field(default_factory=list)
    plan: list[PlanStep] = Field(default_factory=list)
    completed_steps: list[str] = Field(default_factory=list)
    pending_approval: str | None = None
    plan_revision: int = Field(default=0, ge=0)
    continues_task: str | None = None
    pending_questions: list[ClarificationQuestion] = Field(default_factory=list)
    intent_deltas: list[IntentDelta] = Field(default_factory=list)
    progress: ProgressLedger = Field(default_factory=ProgressLedger)
    strategy_mode: Literal["legacy_full", "harness_v2"] = "harness_v2"
    contract_schema_version: str | None = None
    model_profile_snapshot: dict[str, JsonValue] | None = None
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
