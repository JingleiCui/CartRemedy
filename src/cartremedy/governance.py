"""Role-scoped tool registry and transactional approvals for local SQLite effects."""

import asyncio
import inspect
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
import hashlib
import json
from typing import Callable
from uuid import uuid4

from jsonschema import Draft202012Validator

from .runtime.loop import ToolCall
from .runtime.state import PlanStep, Principal, TaskState
from .storage import Storage


class Rejected(RuntimeError):
    pass


Handler = Callable[[object, Principal, dict], dict]


@dataclass(frozen=True)
class ToolDef:
    name: str
    description: str
    schema: dict
    roles: frozenset[str]
    handler: Handler
    version: Handler | None = None
    authorize: Handler | None = None
    parallel_read: bool = False

    def native_schema(self):
        return {"type": "function", "function": {
            "name": self.name, "description": self.description, "parameters": self.schema,
        }}


def contains_remote_schema(schema):
    if isinstance(schema, dict):
        return any(
            (key in {"$ref", "$dynamicRef", "$recursiveRef"} and
             isinstance(value, str) and not value.startswith("#"))
            or contains_remote_schema(value)
            for key, value in schema.items()
        )
    if isinstance(schema, list):
        return any(contains_remote_schema(item) for item in schema)
    return False


RESULT_PAGE = "read_tool_page"
RESULT_PAGE_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["ref", "offset"],
    "properties": {"ref": {"type": "string", "maxLength": 100}, "offset": {"type": "integer", "minimum": 0}},
}


class ToolRegistry:
    def __init__(self):
        self._tools = {}
        self._validators = {}

    def add(self, tool: ToolDef):
        if tool.name == RESULT_PAGE or tool.name in self._tools:
            raise ValueError(f"Duplicate tool {tool.name}")
        if contains_remote_schema(tool.schema):
            raise ValueError("Tool schema must use local references")
        if tool.version is not None and tool.parallel_read:
            raise ValueError("Writes cannot be declared parallel reads")
        if tool.version is not None and inspect.iscoroutinefunction(tool.handler):
            raise ValueError("Transactional tool handlers must be synchronous")
        Draft202012Validator.check_schema(tool.schema)
        self._tools[tool.name] = tool
        self._validators[tool.name] = Draft202012Validator(tool.schema)

    def get(self, name):
        return self._tools.get(name)

    def permitted(self, role):
        return [tool for tool in self._tools.values() if role in tool.roles]

    def valid(self, name, arguments):
        return self._validators[name].is_valid(arguments)

    def first_error(self, name, arguments) -> str | None:
        for err in self._validators[name].iter_errors(arguments):
            return err.message[:200]
        return None


def canonical(data):
    return json.dumps(data, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def now_utc():
    return datetime.now(UTC)


class Controller:
    def __init__(self, storage: Storage, registry: ToolRegistry, principal: Principal, task_id: str,
                 *, clock=now_utc, ttl_seconds=300, query=None):
        self.storage = storage
        self.registry = registry
        self.principal = principal
        self.task_id = task_id
        self.clock = clock
        self.ttl_seconds = ttl_seconds
        self.selected = None
        if query:
            from .runtime.candidates import candidates

            permitted = registry.permitted(principal.role)
            self.selected = candidates([(tool.name, tool.description) for tool in permitted], query)

    def expand(self):
        if self.selected is None:
            return False
        self.selected = None
        return True

    @property
    def schemas(self):
        return [tool.native_schema() for tool in self.registry.permitted(self.principal.role)
                if self.selected is None or tool.name in self.selected] + [{
                    "type": "function", "function": {"name": RESULT_PAGE,
                        "description": "Read the next page of a large tool result from this task's trace.",
                        "parameters": RESULT_PAGE_SCHEMA},
                }]

    async def invoke(self, call: ToolCall, *, publish_for_host=False):
        if call.name == RESULT_PAGE:
            return self._read_page(call)
        result = self._validate(call)
        if result is not None:
            return result
        tool = self.registry.get(call.name)
        task = self.storage.get_task(call.task_id, self.principal)
        call = self._apply_budget(call, task)
        try:
            if tool.version is not None:
                return await asyncio.to_thread(self._stage, tool, call, publish_for_host)
            with self.storage.connection() as conn:
                if getattr(conn, "dialect", "sqlite") == "sqlite":
                    conn.execute("PRAGMA query_only = ON")
                return await self._read(conn, tool, call)
        except Rejected as exc:
            return {"status": str(exc)}

    def _read_page(self, call):
        if call.task_id != self.task_id or not self.storage.get_task(call.task_id, self.principal):
            return {"status": "denied"}
        if not Draft202012Validator(RESULT_PAGE_SCHEMA).is_valid(call.arguments):
            return {"status": "invalid_schema"}
        reference = call.arguments["ref"]
        offset = call.arguments["offset"]
        with self.storage.connection() as conn:
            rows = conn.execute(
                "SELECT payload FROM events WHERE task_id=? AND type='tool_result'",
                (self.task_id,),
            ).fetchall()
        row = next((r for r in rows if json.loads(r["payload"]).get("call_id") == reference), None)
        if not row:
            return {"status": "not_found"}
        value = row["payload"]
        end = min(len(value), offset + 1000)
        return {"status": "ok", "data": {"ref": reference, "content": value[offset:end],
                                         "next_offset": end if end < len(value) else None}}

    async def _read(self, conn, tool, call):
        try:
            if tool.authorize:
                tool.authorize(conn, self.principal, call.arguments)
            data = tool.handler(conn, self.principal, call.arguments)
            if inspect.isawaitable(data):
                data = await data
            return {"status": "empty_ok" if not data else "ok", "data": data}
        except Rejected as exc:
            return {"status": str(exc)}

    @staticmethod
    def _apply_budget(call, task):
        field = {
            "find_products": "max_price_cents", "recommend_products": "max_price_cents",
            "checkout": "max_total_cents",
        }.get(call.name)
        if field is None or task is None:
            return call
        limits = [
            constraint.predicate["usd_budget_cents"] for constraint in task.constraints
            if constraint.explicit and "usd_budget_cents" in constraint.predicate
        ]
        if not limits:
            return call
        cap = min(limits)
        return call.model_copy(update={"arguments": call.arguments | {field: min(call.arguments.get(field, cap), cap)}})

    async def invoke_read_batch(self, calls):
        if len(calls) < 2:
            return None
        tools = [self.registry.get(call.name) for call in calls]
        if not all(tool and tool.parallel_read for tool in tools) or any(self._validate(call) for call in calls):
            return None
        with self.storage.connection() as conn:
            if getattr(conn, "dialect", "sqlite") == "sqlite":
                conn.execute("PRAGMA query_only = ON")
                conn.execute("BEGIN")
            task = self.storage._task(conn, self.task_id, self.principal)
            if task is None or any(task["revision"] != call.revision for call in calls):
                return [{"status": "stale_state"} for call in calls]
            state = TaskState.model_validate_json(task["state"])
            bounded = [self._apply_budget(call, state) for call in calls]
            return await asyncio.gather(*(self._read(conn, tool, call) for tool, call in zip(tools, bounded)))

    def _validate(self, call):
        tool = self.registry.get(call.name)
        if tool is None or (self.selected is not None and call.name not in self.selected):
            return {"status": "unknown_tool"}
        if call.task_id != self.task_id or self.principal.role not in tool.roles:
            return {"status": "denied"}
        task = self.storage.get_task(call.task_id, self.principal)
        if task is None:
            return {"status": "denied"}
        if task.revision != call.revision:
            return {"status": "stale_state"}
        if not self.registry.valid(call.name, call.arguments):
            return {"status": "invalid_schema", "detail": self.registry.first_error(call.name, call.arguments)}
        return None

    def _stage(self, tool, call, publish_for_host):
        with self.storage.connection(write=True) as conn:
            task = self.storage._task(conn, self.task_id, self.principal)
            if task is None or task["revision"] != call.revision:
                raise Rejected("stale_state")
            prior = conn.execute("SELECT * FROM proposals WHERE idempotency_key = ?", (call.call_id,)).fetchone()
            if prior:
                prior_body = json.loads(prior["body"])
                if (prior["task_id"] != self.task_id or prior_body["tool"] != tool.name
                        or canonical(prior_body["arguments"]) != canonical(call.arguments)):
                    return {"status": "idempotency_conflict"}
                return self._existing(conn, prior)
            preview = tool.authorize(conn, self.principal, call.arguments) if tool.authorize else None
            versions = tool.version(conn, self.principal, call.arguments)
            if not versions:
                raise Rejected("unverified")
            proposal_id = uuid4().hex
            expiration = self.clock() + timedelta(seconds=self.ttl_seconds)
            body = canonical({
                "proposal_id": proposal_id, "idempotency_key": call.call_id, "task_id": self.task_id,
                "session_id": task["session_id"], "principal": self.principal.model_dump(mode="json"),
                "task_revision": call.revision, "tool": tool.name, "arguments": call.arguments,
                "expected_versions": versions, "expires_at": expiration.isoformat(), "preview": preview,
            })
            digest = hashlib.sha256(body.encode()).hexdigest()
            conn.execute(
                "INSERT INTO proposals(id, task_id, idempotency_key, digest, body) VALUES (?, ?, ?, ?, ?)",
                (proposal_id, self.task_id, call.call_id, digest, body),
            )
            self.storage._append(conn, task, uuid4().hex, "proposal_staged",
                                 {"proposal_id": proposal_id}, allow_duplicate=False)
            result = {"status": "waiting_approval", "proposal_id": proposal_id, "digest": digest,
                      "proposal": json.loads(body)}
            if publish_for_host:
                state = TaskState.model_validate_json(task["state"])
                state = self.pending_state(state, result)
                self.storage._checkpoint(conn, task, state, uuid4().hex, "proposal_ready", result)
            return result

    @staticmethod
    def pending_state(state, staged):
        proposal_id = staged["proposal_id"]
        step = PlanStep(id=proposal_id, action_type=staged["proposal"]["tool"],
                        goal_ids=[goal.id for goal in state.goals], status="pending",
                        condition=staged["proposal"]["expected_versions"])
        return state.model_copy(update={
            "status": "waiting_approval", "pending_approval": proposal_id, "plan": [*state.plan, step],
        })

    @staticmethod
    def _existing(conn, proposal):
        receipt = conn.execute("SELECT result FROM receipts WHERE proposal_id = ?", (proposal["id"],)).fetchone()
        if receipt:
            return json.loads(receipt["result"])
        approval = conn.execute("SELECT decision FROM approvals WHERE proposal_id = ?", (proposal["id"],)).fetchone()
        if approval:
            return {"status": approval["decision"], "proposal_id": proposal["id"]}
        return {"status": "waiting_approval", "proposal_id": proposal["id"], "digest": proposal["digest"],
                "proposal": json.loads(proposal["body"])}

    def decide(self, proposal_id, digest, approved):
        with self.storage.connection(write=True) as conn:
            task = self.storage._task(conn, self.task_id, self.principal)
            proposal = conn.execute(
                "SELECT * FROM proposals WHERE id = ? AND task_id = ?", (proposal_id, self.task_id),
            ).fetchone()
            if task is None or proposal is None:
                raise Rejected("not_found")
            if digest != proposal["digest"]:
                raise Rejected("digest_mismatch")
            body = json.loads(proposal["body"])
            prior = self._existing(conn, proposal)
            if prior["status"] == "applied":
                if approved:
                    return prior
                raise Rejected("already_applied")
            if prior["status"] == "rejected":
                if not approved:
                    return prior
                raise Rejected("rejected")
            now = self.clock()
            if now >= datetime.fromisoformat(body["expires_at"]):
                raise Rejected("expired")
            state = TaskState.model_validate_json(task["state"])
            if state.status != "waiting_approval" or state.pending_approval != proposal_id:
                raise Rejected("proposal_not_ready")
            if state.revision != body["task_revision"] + 1:
                raise Rejected("stale_state")
            if not approved:
                conn.execute("INSERT INTO approvals VALUES (?, ?, ?)", (proposal_id, "rejected", now.isoformat()))
                self.storage._append(conn, task, uuid4().hex, "proposal_rejected",
                                     {"proposal_id": proposal_id}, allow_duplicate=False)
                self._finish_task(conn, task, proposal_id, "cancelled")
                return {"status": "rejected", "proposal_id": proposal_id}
            if now >= datetime.fromisoformat(body["expires_at"]):
                raise Rejected("expired")
            tool = self.registry.get(body["tool"])
            if tool is None or tool.version is None or self.principal.role not in tool.roles:
                raise Rejected("denied")
            arguments = body["arguments"]
            if not self.registry.valid(tool.name, arguments):
                raise Rejected("invalid_schema")
            if canonical(tool.version(conn, self.principal, arguments)) != canonical(body["expected_versions"]):
                raise Rejected("stale_state")
            if tool.authorize:
                tool.authorize(conn, self.principal, arguments)
            conn.execute("INSERT INTO approvals VALUES (?, ?, ?)", (proposal_id, "approved", now.isoformat()))
            data = tool.handler(conn, self.principal, arguments)
            receipt = {
                "status": "applied", "receipt_id": uuid4().hex, "proposal_id": proposal_id,
                "idempotency_key": proposal["idempotency_key"], "args_digest": digest,
                "data": data, "observed_version": tool.version(conn, self.principal, arguments),
            }
            conn.execute("INSERT INTO receipts VALUES (?, ?, ?, ?)",
                         (receipt["receipt_id"], proposal_id, proposal["idempotency_key"], canonical(receipt)))
            self.storage._append(conn, task, uuid4().hex, "proposal_applied",
                                 {"proposal_id": proposal_id, "receipt_id": receipt["receipt_id"]},
                                 allow_duplicate=False)
            pending_goals = any(goal.status == "open" and goal.predicate.get("operation") != body["tool"]
                                for goal in state.goals)
            status = "partial" if pending_goals or data.get("status") == "partial" else "succeeded"
            self._finish_task(conn, task, proposal_id, status, receipt["receipt_id"])
            return receipt

    def _finish_task(self, conn, row, proposal_id, status, receipt_id=None):
        state = TaskState.model_validate_json(row["state"])
        if state.pending_approval != proposal_id:
            return
        plan = [
            step.model_copy(update={"status": "completed" if receipt_id else "skipped", "receipt_id": receipt_id})
            if step.id == proposal_id else step for step in state.plan
        ]
        goals = [
            goal.model_copy(update={"status": "satisfied"}) if goal.predicate and status == "succeeded" else goal
            for goal in state.goals
        ]
        update = state.model_copy(update={
            "status": status, "pending_approval": None, "plan": plan, "goals": goals,
            "completed_steps": [*state.completed_steps, proposal_id] if receipt_id else state.completed_steps,
        })
        self.storage._checkpoint(conn, row, update, uuid4().hex, "proposal_resolved",
                                 {"status": status, "receipt_id": receipt_id})
