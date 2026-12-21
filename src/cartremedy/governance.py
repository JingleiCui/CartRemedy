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

from .storage import Conflict
from .runtime.loop import ToolCall
from .runtime.state import PlanStep, Principal, TaskState
from .storage import Storage


class Rejected(RuntimeError):
    pass


def _open_goal_blocks_apply(goal, tool_name, verified_goals):
    if goal.status != "open":
        return False
    if verified_goals is not None:
        return goal.id not in verified_goals
    operation = goal.predicate.get("operation")
    if operation:
        return operation != tool_name
    return bool(goal.predicate.get("kind"))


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
    remote: bool = False
    reconcile: Callable | None = None
    read_effect: Handler | None = None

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
    "type": "object", "additionalProperties": False, "required": ["ref"],
    "properties": {
        "ref": {"type": "string", "maxLength": 100},
        "offset": {"type": "integer", "minimum": 0},
        "query": {"type": "string", "minLength": 1, "maxLength": 200},
    },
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
                 *, clock=now_utc, ttl_seconds=300, query=None, job=None):
        self.storage = storage
        self.registry = registry
        self.principal = principal
        self.task_id = task_id
        self.clock = clock
        self.ttl_seconds = ttl_seconds
        self.job = job
        self.selected = None
        self._aftercare_terminals: dict[tuple[str, str, str], str | None] = {}
        if query:
            from .runtime.candidates import candidates

            permitted = registry.permitted(principal.role)
            from .skills import SkillRegistry
            from .tool_projection import select_domain_tools

            skill = SkillRegistry().select(principal.role, query)
            permitted_names = [tool.name for tool in permitted]
            if skill:
                self.selected = select_domain_tools(principal.role, query, permitted_names, skill["name"])
            else:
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
                        "description": "Read an archived tool result. Pass ref + query (product name or SKU) to look up matching entries across the entire archived catalog in ONE call, or pass ref + offset for raw character paging. Copy the complete ref including all colons.",
                        "parameters": RESULT_PAGE_SCHEMA},
                }]

    _AFTERCARE_TERMINAL = frozenset({
        "delivery_date_unverified", "outside_policy", "not_delivered",
        "already_processed", "not_cancellable", "invalid_replacement",
        "replacement_unavailable", "not_found",
    })

    def _order_revision(self, order_id: str):
        with self.storage.connection() as conn:
            row = conn.execute(
                "SELECT revision FROM retail_state WHERE kind='order' AND id=?", (order_id,),
            ).fetchone()
        return None if row is None else row["revision"]

    def _aftercare_binding(self, arguments: dict) -> tuple[str, str, str] | None:
        order_id = str(arguments.get("order_id") or "")
        product_id = str(arguments.get("product_id") or "")
        action = str(arguments.get("action") or "")
        if not order_id or not product_id or not action:
            return None
        return (order_id, product_id, action)

    def _remember_aftercare_terminal(self, call: ToolCall, status: str) -> None:
        if call.name != "aftercare" or status not in self._AFTERCARE_TERMINAL:
            return
        binding = self._aftercare_binding(call.arguments)
        if binding is None:
            return
        self._aftercare_terminals[binding] = self._order_revision(binding[0])

    def _blocked_aftercare_retry(self, call: ToolCall):
        if call.name != "aftercare":
            return None
        binding = self._aftercare_binding(call.arguments)
        if binding is None:
            return None
        if binding not in self._aftercare_terminals:
            return None
        previous_revision = self._aftercare_terminals[binding]
        live_revision = self._order_revision(binding[0])
        if previous_revision is not None and live_revision is not None and previous_revision != live_revision:
            self._aftercare_terminals.pop(binding, None)
            return None
        return {"status": "aftercare_ineligible", "reason": "terminal_aftercare_rejected"}

    async def invoke(self, call: ToolCall, *, publish_for_host=False):
        if call.name == RESULT_PAGE:
            return self._read_page(call)
        result = self._validate(call)
        if result is not None:
            return result
        blocked = self._blocked_aftercare_retry(call)
        if blocked is not None:
            return blocked
        tool = self.registry.get(call.name)
        task = self.storage.get_task(call.task_id, self.principal)
        call = self._apply_budget(call, task)
        try:
            if tool.version is not None:
                staged = await asyncio.to_thread(self._stage, tool, call, publish_for_host)
                if isinstance(staged, dict):
                    self._remember_aftercare_terminal(call, str(staged.get("status") or ""))
                return staged
            with self.storage.connection() as conn:
                if getattr(conn, "dialect", "sqlite") == "sqlite":
                    conn.execute("PRAGMA query_only = ON")
                read_result = await self._read(conn, tool, call)
            if read_result.get("status") == "ok" and task and task.plan:
                self._advance_plan_on_read(call.name, call.arguments, read_result, call.call_id)
            return read_result
        except Rejected as exc:
            result = {"status": str(exc)}
            self._remember_aftercare_terminal(call, result["status"])
            return result
        except Exception as exc:
            from .storage import Conflict
            if isinstance(exc, Conflict) and str(exc) == "fenced_worker":
                return {"status": "fenced_worker"}
            raise

    def _advance_plan_on_read(self, tool_name: str, arguments: dict, result: dict, call_id: str) -> None:
        from .durable import PgJobQueue
        from .planner import advance_step_on_read, derive_progress

        is_pg = getattr(self.storage, "dialect", "sqlite") == "postgresql"
        with self.storage.connection(write=True) as conn:
            if self.job is not None and is_pg:
                PgJobQueue.verify_fence(conn, self.job)
            row = self.storage._task(conn, self.task_id, self.principal)
            if row is None:
                return
            state = TaskState.model_validate_json(row["state"])
            new_plan, completed_step_id = advance_step_on_read(state.plan, tool_name, arguments, result)
            if completed_step_id is None:
                return
            new_plan = [step.model_copy(update={"evidence_id": call_id}) if step.id == completed_step_id else step
                        for step in new_plan]
            new_progress = derive_progress(
                new_plan, state.goals, state.pending_questions,
                verified_facts=[*state.progress.verified_facts, f"{tool_name}:{completed_step_id}"],
                stagnation_count=0, last_reason=f"step_completed:{completed_step_id}",
                intent_revision=state.intent_revision, plan_revision=state.plan_revision,
            )
            updated = state.model_copy(update={"plan": new_plan, "progress": new_progress})
            changed = conn.execute(
                "UPDATE tasks SET state = ? WHERE id = ? AND revision = ? AND state = ?",
                (updated.model_dump_json(), self.task_id, state.revision, row["state"]),
            )
            if changed.rowcount != 1:
                raise Conflict("stale task revision")
            self.storage._append(
                conn, row, uuid4().hex, "plan_step_completed",
                {"step_id": completed_step_id, "tool": tool_name, "evidence_ref": call_id,
                 "plan_revision": state.plan_revision}, allow_duplicate=False,
            )
            self.storage._append(
                conn, row, uuid4().hex, "progress_assessed",
                new_progress.model_dump(mode="json"), allow_duplicate=False,
            )

    def _read_page(self, call):
        if call.task_id != self.task_id or not self.storage.get_task(call.task_id, self.principal):
            return {"status": "denied"}
        if not Draft202012Validator(RESULT_PAGE_SCHEMA).is_valid(call.arguments):
            return {"status": "invalid_schema"}
        reference = call.arguments["ref"]
        offset = int(call.arguments.get("offset", 0))
        query = call.arguments.get("query")
        with self.storage.connection() as conn:
            rows = conn.execute(
                "SELECT payload FROM events WHERE task_id=? AND type='tool_result'",
                (self.task_id,),
            ).fetchall()
        row = next((r for r in rows if json.loads(r["payload"]).get("call_id") == reference), None)
        if not row:
            return {"status": "not_found"}
        value = row["payload"]
        if query:
            from .domains.inventory import lookup_catalog_entries

            parsed = json.loads(value)
            data = parsed.get("data", {}) if isinstance(parsed, dict) else {}
            entries = data.get("listings") or data.get("products") or (data if isinstance(data, list) else None)
            if not isinstance(entries, list):
                return {"status": "not_a_catalog_archive", "ref": reference}
            result = lookup_catalog_entries(entries, query)
            return {
                "status": "ok",
                "data": {
                    "ref": reference,
                    "full_scan_count": len(entries),
                    "lookup": result,
                },
            }
        end = min(len(value), offset + 1000)
        page_data = {"ref": reference, "content": value[offset:end], "next_offset": end if end < len(value) else None}
        if end < len(value):
            page_data["note"] = "Tip: pass query='<product name or SKU>' with this ref to search the full archived catalog in one call instead of paging."
        return {"status": "ok", "data": page_data}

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
            results = await asyncio.gather(*(self._read(conn, tool, call) for tool, call in zip(tools, bounded)))
        if state.plan:
            for call, res in zip(bounded, results):
                if res.get("status") == "ok":
                    self._advance_plan_on_read(call.name, call.arguments, res, call.call_id)
        return results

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
        if tool.version is not None and task.intent_deltas and task.intent_deltas[-1].source == "model_structured":
            from .domain_contracts import DOMAIN_REGISTRY

            avail = {t.name for t in self.registry.permitted(self.principal.role)}
            if DOMAIN_REGISTRY.match_ready_effect(task, self.principal, avail, call.name, call.arguments) is None:
                completed = {s.id for s in task.plan if s.status == "completed"}
                by_id = {s.id: s for s in task.plan}
                pending_reqs = sorted({
                    by_id[d].action_type
                    for s in task.plan
                    if s.status == "pending" and s.action_type == call.name
                    for d in s.dependency_ids
                    if d not in completed and d in by_id
                })
                return {
                    "status": "prerequisite_unmet",
                    "reason": "write_without_ready_guard",
                    "pending_prerequisites": pending_reqs,
                }
            return None
        if tool.version is not None and task.plan:
            from .planner import check_dependencies

            unmet = check_dependencies(task.plan, call.name, call.arguments)
            if unmet is not None:
                return unmet
        return None

    def _stage(self, tool, call, publish_for_host):
        if getattr(self.storage, "dialect", "sqlite") == "postgresql":
            pass
        with self.storage.connection(write=True) as conn:
            return self._stage_conn(conn, tool, call, publish_for_host)

    def _stage_conn(self, conn, tool, call, publish_for_host, *, reject_invalid_batch=False):
        """Connection-bound structured stage used by both worker path and atomic PG API transaction."""
        from .durable import PgJobQueue

        is_pg = getattr(self.storage, "dialect", "sqlite") == "postgresql"
        if True:
            if self.job is not None and is_pg:
                PgJobQueue.verify_fence(conn, self.job)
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
            if reject_invalid_batch and isinstance(preview, dict) and preview.get("status") == "partial":
                return {"status": "invalid_batch", "preview": preview}
            versions = tool.version(conn, self.principal, call.arguments)
            if not versions:
                raise Rejected("unverified")
            proposal_id = uuid4().hex
            expiration = self.clock() + timedelta(seconds=self.ttl_seconds)
            state_obj = TaskState.model_validate_json(task["state"])
            planned = None
            if state_obj.intent_deltas and state_obj.intent_deltas[-1].source == "model_structured":
                from .domain_contracts import DOMAIN_REGISTRY

                avail = {t.name for t in self.registry.permitted(self.principal.role)}
                planned = DOMAIN_REGISTRY.match_ready_effect(state_obj, self.principal, avail, tool.name, call.arguments)
                if planned is None or tool.name != planned.action_type:
                    raise Rejected("write_without_ready_guard")
                if tool.name == "manage_inventory":
                    entries = [entry for item in preview.get("items", []) for entry in item.get("change", {}).get("items", [])]
                    read_steps = [step for step in state_obj.plan if step.id in planned.dependency_ids
                                  and step.target_ref == planned.target_ref]
                    latest_version = (versions.get(planned.target_ref) or {}).get("revision")
                    if (not any(step.condition.get("inventory_revision") == latest_version for step in read_steps)
                            or len(entries) != 1 or entries[0].get("target") != planned.target_ref
                            or entries[0].get("after") != planned.condition["target_stock"]
                            or not isinstance(entries[0].get("before"), (int, float))
                            or entries[0]["before"] >= planned.condition["stock_below"]):
                        raise Rejected("guard_version_changed")
            body = canonical({
                **({"plan_step_id": planned.id, "goal_ids": planned.goal_ids, "plan_revision": state_obj.plan_revision} if planned else {}),
                "proposal_id": proposal_id, "idempotency_key": call.call_id, "task_id": self.task_id,
                "session_id": task["session_id"], "principal": self.principal.model_dump(mode="json"),
                "task_revision": call.revision, "intent_revision": state_obj.intent_revision,
                "tool": tool.name, "arguments": call.arguments,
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
        tool_name = staged["proposal"]["tool"]
        bound_step = staged["proposal"].get("plan_step_id")
        matched_idx = next(
            (idx for idx, s in enumerate(state.plan) if s.status == "pending"
             and (s.id == bound_step if bound_step else s.action_type == tool_name)),
            None,
        )
        if matched_idx is not None:
            new_plan = list(state.plan)
            existing = new_plan[matched_idx]
            new_plan[matched_idx] = existing.model_copy(update={
                "condition": {**existing.condition, "proposal_id": proposal_id, "expected_versions": staged["proposal"]["expected_versions"]},
            })
        else:
            step = PlanStep(id=proposal_id, action_type=tool_name,
                            goal_ids=[goal.id for goal in state.goals], status="pending",
                            condition={"proposal_id": proposal_id, **staged["proposal"]["expected_versions"]})
            new_plan = [*state.plan, step]
        return state.model_copy(update={
            "status": "waiting_approval", "pending_approval": proposal_id, "plan": new_plan,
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

    def decide(self, proposal_id, digest, approved, *, job=None, stopped=None):
        from .durable import PgJobQueue

        is_pg = getattr(self.storage, "dialect", "sqlite") == "postgresql"
        remote_ctx = None

        with self.storage.connection(write=True) as conn:
            if stopped is not None and stopped.is_set():
                raise Conflict("fenced_worker")
            if job is not None and is_pg:
                PgJobQueue.verify_fence(conn, job)
            if is_pg:
                conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(?, 0))", (f"proposal:{proposal_id}",))
            task = self.storage._task(conn, self.task_id, self.principal)
            proposal = conn.execute(
                "SELECT * FROM proposals WHERE id = ? AND task_id = ?", (proposal_id, self.task_id),
            ).fetchone()
            if task is None or proposal is None:
                raise Rejected("not_found")
            if digest != proposal["digest"]:
                raise Rejected("digest_mismatch")
            body = json.loads(proposal["body"])
            # Check idempotency_key BEFORE executing any effect
            key_receipt = conn.execute(
                "SELECT id, proposal_id, result FROM receipts WHERE idempotency_key = ?",
                (proposal["idempotency_key"],),
            ).fetchone()
            if key_receipt is not None:
                prior_data = json.loads(key_receipt["result"])
                if key_receipt["proposal_id"] != proposal_id or prior_data.get("args_digest") not in (None, digest):
                    raise Rejected("idempotency_conflict")
                if approved:
                    if job is not None and is_pg:
                        conn.execute(
                            "UPDATE task_jobs SET status = 'succeeded', lease_owner = NULL, lease_until = NULL, updated_at = NOW() WHERE id = ?",
                            (job.job_id,),
                        )
                    return prior_data
                raise Rejected("already_applied")
            prior = self._existing(conn, proposal)
            if prior["status"] == "applied":
                if approved:
                    if job is not None and is_pg:
                        conn.execute(
                            "UPDATE task_jobs SET status = 'succeeded', lease_owner = NULL, lease_until = NULL, updated_at = NOW() WHERE id = ?",
                            (job.job_id,),
                        )
                    return prior
                raise Rejected("already_applied")
            if prior["status"] == "rejected":
                if not approved:
                    return prior
                raise Rejected("rejected")
            tool = self.registry.get(body["tool"])
            if tool is None or tool.version is None or self.principal.role not in tool.roles:
                raise Rejected("denied")
            arguments = body["arguments"]
            if not self.registry.valid(tool.name, arguments):
                raise Rejected("invalid_schema")
            if prior["status"] == "approved" and not tool.remote:
                raise Rejected("effect_unknown")
            prior_intent = None
            if tool.remote:
                for row in conn.execute(
                    "SELECT payload FROM events WHERE task_id = ? AND type = 'operation_intent'",
                    (self.task_id,),
                ).fetchall():
                    payload = json.loads(row["payload"])
                    if payload.get("proposal_id") == proposal_id:
                        prior_intent = payload
                        break
            if prior_intent is not None:
                if (not approved or prior["status"] != "approved"
                        or prior_intent.get("digest") != digest or prior_intent.get("tool") != tool.name
                        or prior_intent.get("idempotency_key", proposal["idempotency_key"]) != proposal["idempotency_key"]):
                    raise Rejected("invalid_operation_intent")
                remote_ctx = (tool, arguments, body, proposal["idempotency_key"], True)
            else:
                now = self.clock()
                if now >= datetime.fromisoformat(body["expires_at"]):
                    raise Rejected("expired")
                state = TaskState.model_validate_json(task["state"])
                if state.status != "waiting_approval" or state.pending_approval != proposal_id:
                    raise Rejected("proposal_not_ready")
                if state.revision != body["task_revision"] + 1:
                    raise Rejected("stale_state")
                if body.get("intent_revision") is not None and state.intent_revision != body["intent_revision"]:
                    raise Rejected("stale_intent")
                if body.get("plan_revision") is not None and state.plan_revision != body["plan_revision"]:
                    raise Rejected("stale_plan")
                if not approved:
                    if is_pg:
                        accepted = conn.execute(
                            "SELECT id FROM task_jobs WHERE dedup_key = ? AND status IN "
                            "('ready','running','succeeded','effect_unknown','failed') LIMIT 1",
                            (f"approve:{proposal_id}",),
                        ).fetchone()
                        if accepted is not None:
                            raise Rejected("approval_accepted")
                    conn.execute("INSERT INTO approvals VALUES (?, ?, ?)", (proposal_id, "rejected", now.isoformat()))
                    self.storage._append(conn, task, uuid4().hex, "proposal_rejected",
                                         {"proposal_id": proposal_id}, allow_duplicate=False)
                    self._finish_task(conn, task, proposal_id, "cancelled")
                    if job is not None and is_pg:
                        conn.execute(
                            "UPDATE task_jobs SET status = 'cancelled', lease_owner = NULL, lease_until = NULL, updated_at = NOW() WHERE id = ?",
                            (job.job_id,),
                        )
                    return {"status": "rejected", "proposal_id": proposal_id}
                if not tool.remote:
                    from .adapters.commerce import lock_retail_write
                    lock_retail_write(conn)
                if canonical(tool.version(conn, self.principal, arguments)) != canonical(body["expected_versions"]):
                    raise Rejected("stale_state")
                if tool.authorize:
                    tool.authorize(conn, self.principal, arguments)
                if tool.remote:
                    if prior["status"] == "approved":
                        raise Rejected("missing_operation_intent")
                    conn.execute("INSERT INTO approvals VALUES (?, ?, ?)", (proposal_id, "approved", now.isoformat()))
                    intent_payload = {
                        "proposal_id": proposal_id,
                        "tool": tool.name,
                        "digest": digest,
                        "idempotency_key": proposal["idempotency_key"],
                        "expected_versions": body["expected_versions"],
                    }
                    self.storage._append(conn, task, uuid4().hex, "operation_intent", intent_payload, allow_duplicate=False)
                    remote_ctx = (tool, arguments, body, proposal["idempotency_key"], False)
                else:
                    conn.execute("INSERT INTO approvals VALUES (?, ?, ?)", (proposal_id, "approved", now.isoformat()))
                    from .adapters.commerce import lock_retail_write
                    lock_retail_write(conn)
                    data = tool.handler(conn, self.principal, arguments)
                    receipt = {
                        "status": "applied", "receipt_id": uuid4().hex, "proposal_id": proposal_id,
                        "idempotency_key": proposal["idempotency_key"], "args_digest": digest,
                        "data": data, "observed_version": tool.version(conn, self.principal, arguments),
                    }
                    conn.execute("INSERT INTO receipts VALUES (?, ?, ?, ?)",
                                 (receipt["receipt_id"], proposal_id, proposal["idempotency_key"], canonical(receipt)))
                    if is_pg:
                        conn.execute(
                            "INSERT INTO outbox_events(id, topic, dedup_key, payload) VALUES (?, ?, ?, ?) "
                            "ON CONFLICT (dedup_key) DO NOTHING",
                            (uuid4().hex, "proposal_applied", f"proposal_applied:{proposal_id}", canonical(receipt)),
                        )
                    self.storage._append(conn, task, uuid4().hex, "proposal_applied",
                                         {"proposal_id": proposal_id, "receipt_id": receipt["receipt_id"]},
                                         allow_duplicate=False)
                    verified_goals = None
                    # Host checkout/aftercare steps are created at proposal publication.
                    # Their id is the proposal id, absent from the pre-publication body.
                    current_step = body.get("plan_step_id")
                    host_goal = any(goal.predicate.get("operation") == tool.name for goal in state.goals)
                    if not current_step and host_goal and tool.name in {"checkout", "aftercare"} and any(
                        step.id == proposal_id and step.action_type == tool.name
                        and step.condition.get("proposal_id") == proposal_id for step in state.plan
                    ):
                        current_step = proposal_id
                    if current_step:
                        from .verification import verify_domain_approval

                        verified_goals = verify_domain_approval(conn, self.principal, tool, state, body, data)
                        self.storage._append(conn, task, uuid4().hex, "verification",
                                             {"kind": f"{tool.name}_effect", "goal_ids": sorted(verified_goals),
                                              "receipt_id": receipt["receipt_id"]}, allow_duplicate=False)
                    pending_goals = any(
                        _open_goal_blocks_apply(goal, body["tool"], verified_goals)
                        for goal in state.goals
                    )
                    pending_write_steps = any(
                        step.status == "pending"
                        and step.id != current_step
                        and step.action_type in ("set_cart_quantity", "checkout", "aftercare")
                        for step in state.plan
                    )
                    status = "partial" if pending_goals or pending_write_steps or data.get("status") == "partial" else "succeeded"
                    self._finish_task(conn, task, proposal_id, status, receipt["receipt_id"], verified_goals)
                    if job is not None and is_pg:
                        conn.execute(
                            "UPDATE task_jobs SET status = 'succeeded', lease_owner = NULL, lease_until = NULL, updated_at = NOW() WHERE id = ?",
                            (job.job_id,),
                        )
                    return receipt

        # Remote external tool execution OUTSIDE local DB transaction
        tool, arguments, body, idempotency_key, had_prior_intent = remote_ctx
        if stopped is not None and stopped.is_set():
            raise Conflict("fenced_worker")
        reconciled = False
        if had_prior_intent:
            # A2 recovery: prior intent exists without receipt -> NEVER blind-retry remote HTTP; reconcile via readback only!
            if tool.reconcile is not None:
                try:
                    rec = tool.reconcile(None, self.principal, arguments, body)
                except Exception as exc:
                    return self._mark_effect_unknown(proposal_id, idempotency_key, f"reconcile_failed:{exc}", job=job, is_pg=is_pg, stopped=stopped)
                if rec and rec.get("confirmed"):
                    data = rec.get("data", rec)
                    reconciled = True
                else:
                    return self._mark_effect_unknown(proposal_id, idempotency_key, "prior_intent_unconfirmed", job=job, is_pg=is_pg, stopped=stopped, observation=rec)
            else:
                return self._mark_effect_unknown(proposal_id, idempotency_key, "prior_intent_no_reconciler", job=job, is_pg=is_pg, stopped=stopped)
        else:
            try:
                data = tool.handler(None, self.principal, arguments)
            except Exception as exc:
                # Outcome unknown: attempt readback reconciliation via real remote API if supported
                if tool.reconcile is not None:
                    try:
                        rec = tool.reconcile(None, self.principal, arguments, body)
                    except Exception:
                        rec = None
                    if rec and rec.get("confirmed"):
                        data = rec.get("data", rec)
                        reconciled = True
                    else:
                        return self._mark_effect_unknown(proposal_id, idempotency_key, str(exc), job=job,
                                                         is_pg=is_pg, stopped=stopped, observation=rec)
                else:
                    return self._mark_effect_unknown(proposal_id, idempotency_key, str(exc), job=job, is_pg=is_pg, stopped=stopped)

        observed = None
        try:
            observed = tool.version(None, self.principal, arguments)
        except Exception:
            observed = body["expected_versions"]
        receipt = {
            "status": "applied", "receipt_id": uuid4().hex, "proposal_id": proposal_id,
            "idempotency_key": idempotency_key, "args_digest": digest,
            "data": data, "observed_version": observed, "reconciled": reconciled,
        }
        with self.storage.connection(write=True) as conn:
            if stopped is not None and stopped.is_set():
                raise Conflict("fenced_worker")
            if job is not None and is_pg:
                PgJobQueue.verify_fence(conn, job)
            task = self.storage._task(conn, self.task_id, self.principal)
            state = TaskState.model_validate_json(task["state"])
            conn.execute("INSERT INTO receipts VALUES (?, ?, ?, ?)",
                         (receipt["receipt_id"], proposal_id, idempotency_key, canonical(receipt)))
            if is_pg:
                conn.execute(
                    "INSERT INTO outbox_events(id, topic, dedup_key, payload) VALUES (?, ?, ?, ?) "
                    "ON CONFLICT (dedup_key) DO NOTHING",
                    (uuid4().hex, "proposal_applied", f"proposal_applied:{proposal_id}", canonical(receipt)),
                )
            self.storage._append(conn, task, uuid4().hex, "proposal_applied",
                                 {"proposal_id": proposal_id, "receipt_id": receipt["receipt_id"], "reconciled": reconciled},
                                 allow_duplicate=False)
            pending_goals = any(_open_goal_blocks_apply(goal, body["tool"], None) for goal in state.goals)
            status = "partial" if pending_goals or (isinstance(data, dict) and data.get("status") == "partial") else "succeeded"
            self._finish_task(conn, task, proposal_id, status, receipt["receipt_id"])
            if job is not None and is_pg:
                conn.execute(
                    "UPDATE task_jobs SET status = 'succeeded', lease_owner = NULL, lease_until = NULL, updated_at = NOW() WHERE id = ?",
                    (job.job_id,),
                )
        return receipt

    def _mark_effect_unknown(self, proposal_id: str, idempotency_key: str, error_detail: str, *, job=None, is_pg: bool = False, stopped=None, observation=None) -> dict:
        from .durable import PgJobQueue

        payload = {
            "status": "effect_unknown",
            "reconciliation_required": True,
            "proposal_id": proposal_id,
            "idempotency_key": idempotency_key,
            "detail": error_detail[:300],
            "manual_action_required": True,
        }
        if observation is not None:
            from .privacy import redact

            payload["observation"] = redact(observation)
        with self.storage.connection(write=True) as conn:
            if stopped is not None and stopped.is_set():
                raise Conflict("fenced_worker")
            if job is not None and is_pg:
                PgJobQueue.verify_fence(conn, job)
            task = self.storage._task(conn, self.task_id, self.principal)
            if task is not None:
                state = TaskState.model_validate_json(task["state"])
                updated = state.model_copy(update={"status": "partial", "pending_approval": None})
                self.storage._checkpoint(conn, task, updated, uuid4().hex, "effect_unknown", payload)
            if job is not None and is_pg:
                conn.execute(
                    "UPDATE task_jobs SET status = 'effect_unknown', lease_owner = NULL, lease_until = NULL, updated_at = NOW() WHERE id = ?",
                    (job.job_id,),
                )
        return payload

    def _finish_task(self, conn, row, proposal_id, status, receipt_id=None, verified_goals=None):
        state = TaskState.model_validate_json(row["state"])
        if state.pending_approval != proposal_id:
            return
        plan = [
            step.model_copy(update={"status": "completed" if receipt_id else "skipped", "receipt_id": receipt_id})
            if (step.id == proposal_id or step.condition.get("proposal_id") == proposal_id) else step
            for step in state.plan
        ]
        goals = [
            goal.model_copy(update={"status": "satisfied"})
            if (
                goal.id in verified_goals if verified_goals is not None
                else status == "succeeded" and (
                    not goal.predicate or bool(goal.predicate.get("operation"))
                )
            )
            else goal
            for goal in state.goals
        ]
        update = state.model_copy(update={
            "status": status, "pending_approval": None, "plan": plan, "goals": goals,
            "completed_steps": [*state.completed_steps, proposal_id] if receipt_id else state.completed_steps,
        })
        self.storage._checkpoint(conn, row, update, uuid4().hex, "proposal_resolved",
                                 {"status": status, "receipt_id": receipt_id})
