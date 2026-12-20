"""Redacted event export and deterministic offline replay."""

from collections import deque
import json
from pathlib import Path
import tempfile
import time
from uuid import uuid4

from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from .ollama import ProviderError
from .privacy import redact
from .runtime.loop import TurnResult, run_turn
from .runtime.provider import ModelRequest, ModelResponse
from .runtime.state import Budget, Principal

_OTEL_EXPORTER = InMemorySpanExporter()
_OTEL_PROVIDER = TracerProvider()
_OTEL_PROVIDER.add_span_processor(SimpleSpanProcessor(_OTEL_EXPORTER))
_OTEL_TRACER = _OTEL_PROVIDER.get_tracer("cartremedy.lab")


def exported_spans(limit: int = 50) -> list[dict]:
    spans = _OTEL_EXPORTER.get_finished_spans()[-limit:]
    return [
        {
            "name": s.name,
            "trace_id": format(s.context.trace_id, "032x"),
            "span_id": format(s.context.span_id, "016x"),
            "attributes": dict(s.attributes or {}),
        }
        for s in spans
    ]


class Divergence(RuntimeError):
    pass


async def replay_turn(events):
    by_type = {}
    for event in events:
        by_type.setdefault(event["type"], []).append(event["payload"])
    if not all(by_type.get(kind) for kind in ("turn_started", "model_request", "turn_complete")):
        raise Divergence("trace_incomplete")
    start = by_type["turn_started"][0]
    if start.get("image"):
        raise Divergence("image_payload_omitted")
    projections = {item["request_id"]: item for item in by_type.get("context_compiled", [])
                   if "compiled_messages" in item}
    if projections:
        requests = by_type["model_request"]
        responses = {item["request_id"] for item in by_type.get("model_response", []) + by_type.get("provider_error", [])}
        results = {item["call_id"] for item in by_type.get("tool_result", [])}
        for item in requests:
            snapshot = projections.get(item["request_id"])
            if snapshot is None or item["request_id"] not in responses:
                raise Divergence("compiled_snapshot_missing")
            req = ModelRequest(messages=snapshot["compiled_messages"], tools=item["schemas"],
                               max_output=item["max_output"], request_id=item["request_id"])
            if req.context_digest() != item["context_digest"] or req.schema_digest() != item["schema_digest"]:
                raise Divergence("compiled_snapshot_digest")
            if not set(snapshot["archived_call_refs"]) <= results:
                raise Divergence("archive_payload_missing")
        calls = [item["call_id"] for item in by_type.get("tool_call", [])]
        if len(set(calls)) != len(calls) or set(calls) != results:
            raise Divergence("tool_result")
        return TurnResult.model_validate(by_type["turn_complete"][-1])
    first_request = by_type["model_request"][0]
    context = by_type.get("turn_context", [{}])[0]
    request_id = first_request["request_id"]
    task_id, revision, _ = request_id.rsplit(":", 2)
    expected_result = by_type["turn_complete"][-1]
    limit = Budget.model_validate(expected_result["budget"]).model_copy(
        update={"rounds": 0, "tools": 0, "input_tokens": 0, "output_tokens": 0},
    )
    requests = deque(by_type["model_request"])
    responses = {item["request_id"]: item for item in by_type.get("model_response", [])}
    failures = {item["request_id"]: item["error"] for item in by_type.get("provider_error", [])}
    calls = deque(by_type.get("tool_call", []))
    outputs = deque(by_type.get("tool_result", []))

    class RecordedModel:
        async def complete(self, request):
            if not requests:
                raise Divergence("model_round")
            previous = requests.popleft()
            if previous["request_id"] != request.request_id:
                raise Divergence("model_request")
            if previous.get("context_digest") and previous["context_digest"] != request.context_digest():
                raise Divergence("model_context")
            if previous.get("schema_digest") != request.schema_digest():
                raise Divergence("tool_schema")
            if request.request_id in failures:
                raise ProviderError(failures.pop(request.request_id))
            reply = responses.pop(request.request_id, None)
            if reply is None:
                raise Divergence("model_response")
            return ModelResponse.model_validate(
                {key: value for key, value in reply.items() if key not in {"request_id", "elapsed_ms"}}
            )

    class RecordedTools:
        @property
        def schemas(self):
            return requests[0]["schemas"] if requests else first_request["schemas"]

        async def invoke(self, call):
            if not calls or calls.popleft() != call.model_dump(mode="json"):
                raise Divergence("tool_call")
            if not outputs:
                raise Divergence("tool_result")
            output = outputs.popleft()
            if output["call_id"] != call.call_id:
                raise Divergence("tool_result")
            return {key: value for key, value in output.items() if key != "call_id"}

    async def recorded_verification(_history):
        return by_type["verification"][-1]["passed"]

    compiled_by_req = {
        c["request_id"]: c for c in by_type.get("context_compiled", []) if c.get("request_id")
    }
    replay_compile = None
    if compiled_by_req:
        def replay_compile(cur_history, req_id, schemas, max_out):
            schema_digest = ModelRequest(messages=[], tools=schemas, max_output=max_out, request_id=req_id).schema_digest()
            rec = compiled_by_req.get(req_id)
            if rec and rec.get("compiled_system_prompt") is not None:
                body = [dict(m) for m in cur_history if m.get("role") != "system"]
                return [{"role": "system", "content": rec["compiled_system_prompt"]}, *body], rec
            return cur_history, {"request_id": req_id, "schema_digest": schema_digest}

    result = await run_turn(RecordedModel(), RecordedTools(), start["text"],
                            task_id=task_id, revision=int(revision), budget=limit,
                            system_prompt=context.get("system_prompt"), prior_messages=context.get("prior_messages"),
                            verify=recorded_verification if by_type.get("verification") else None,
                            nudge_unverified=context.get("nudge_unverified", False),
                            compile_context=replay_compile)
    if requests or responses or failures or calls or outputs or (
        result.answer, result.status, result.error, result.proposal_id
    ) != (expected_result["answer"], expected_result["status"], expected_result["error"],
          expected_result.get("proposal_id")):
        raise Divergence("terminal_state")
    return result


def summarize_trace(events: list[dict], *, failure_source: str = "natural") -> dict:
    """Summarize redacted trace usage, latency, tool calls, and terminal state."""
    complete = next((e["payload"] for e in reversed(events) if e["type"] == "turn_complete"), {})
    responses = [e["payload"] for e in events if e["type"] == "model_response"]
    calls = [e["payload"]["name"] for e in events if e["type"] == "tool_call"]
    errors = [e["payload"]["error"] for e in events if e["type"] == "provider_error"]
    budget = complete.get("budget", {})
    return {
        "status": complete.get("status"),
        "error": complete.get("error"),
        "failure_source": failure_source,
        "tool_calls": calls,
        "provider_errors": errors,
        "rounds": budget.get("rounds", len(responses)),
        "input_tokens": budget.get("input_tokens", 0),
        "output_tokens": budget.get("output_tokens", 0),
        "total_elapsed_ms": sum(int(r.get("elapsed_ms", 0)) for r in responses),
    }


def capture_scoped_snapshot(storage, principal: Principal) -> dict:
    """Capture a scope-filtered snapshot of retail_state and cart_lines authorized for principal."""
    retail_rows: list[dict] = []
    cart_rows: list[dict] = []
    with storage.connection() as conn:
        for row in conn.execute("SELECT kind, id, owner, revision, body FROM retail_state"):
            kind = row["kind"]
            owner = row["owner"]
            if principal.role == "merchant":
                allowed = True
            else:
                # Shopping principals only see public catalog/inventory/promotions and their own orders
                allowed = (kind in ("product", "inventory", "promotion")) or (kind == "order" and owner == principal.actor_id)
            if allowed:
                retail_rows.append({
                    "kind": kind, "id": row["id"], "owner": owner,
                    "revision": int(row["revision"]), "body": row["body"],
                })
        for row in conn.execute(
            "SELECT owner, product_id, quantity FROM cart_lines WHERE owner = ?",
            (principal.actor_id,),
        ):
            cart_rows.append({
                "owner": row["owner"], "product_id": row["product_id"], "quantity": int(row["quantity"]),
            })
    return {
        "version": 1,
        "scope_role": principal.role,
        "scope_actor": principal.actor_id,
        "retail_state": retail_rows,
        "cart_lines": cart_rows,
    }


def _load_snapshot_into_sandbox(fork_storage, snapshot: dict) -> None:
    with fork_storage.connection(write=True) as fk_conn:
        fk_conn.execute("DELETE FROM retail_state")
        fk_conn.execute("DELETE FROM cart_lines")
        for row in snapshot.get("retail_state", []):
            fk_conn.execute(
                "INSERT INTO retail_state(kind, id, owner, revision, body) VALUES (?, ?, ?, ?, ?)",
                (row["kind"], row["id"], row["owner"], row["revision"], row["body"]),
            )
        for row in snapshot.get("cart_lines", []):
            fk_conn.execute(
                "INSERT INTO cart_lines(owner, product_id, quantity) VALUES (?, ?, ?)",
                (row["owner"], row["product_id"], row["quantity"]),
            )


async def fork_task(
    storage,
    retail,
    provider,
    task_id: str,
    principal: Principal,
    *,
    profile: str = "full",
    strategy_version: str = "fork-v1",
    system_prompt_note: str = "",
    mode: str = "historical_checkpoint",
) -> dict:
    """Safely fork a stored task into an isolated SQLite sandbox and re-execute with a live provider.

    - mode='historical_checkpoint': restores the exact scoped business_snapshot captured when the task started;
      explicitly rejects old checkpoints that lack a historical snapshot (never fakes history).
    - mode='current_snapshot': copies only the principal's currently authorized scope into an isolated sandbox.
    Never writes to the original storage database.
    """
    from .governance import Controller
    from .storage import Storage
    from .verification import business_goal, infer_read_goal, needs_proposal_nudge

    if mode not in ("historical_checkpoint", "current_snapshot"):
        raise Divergence(f"unsupported_fork_mode:{mode}")

    original_events = redact([e.model_dump(mode="json") for e in storage.trace(task_id, principal)])
    start = next((e["payload"] for e in original_events if e["type"] == "turn_started"), None)
    if not start or not start.get("text"):
        raise Divergence("trace_incomplete")
    if start.get("image"):
        raise Divergence("image_payload_omitted")

    historical_snap = start.get("business_snapshot")
    if mode == "historical_checkpoint" and not isinstance(historical_snap, dict):
        raise Divergence("historical_snapshot_unavailable")

    original_summary = summarize_trace(original_events)
    run_id = uuid4().hex
    started = time.monotonic()

    with tempfile.TemporaryDirectory(prefix="cartremedy-fork-") as tmp:
        fork_db = Path(tmp) / "fork.db"
        fork_storage = Storage(fork_db)
        if mode == "historical_checkpoint":
            _load_snapshot_into_sandbox(fork_storage, historical_snap)
            snapshot_mode = "historical_checkpoint_isolated"
        else:
            current_snap = capture_scoped_snapshot(storage, principal)
            _load_snapshot_into_sandbox(fork_storage, current_snap)
            snapshot_mode = (
                "pg_current_snapshot_isolated"
                if getattr(storage, "dialect", "sqlite") == "postgresql"
                else "sqlite_current_snapshot_isolated"
            )
        fork_session = fork_storage.create_session(principal, profile)
        fork_task_state = fork_storage.create_task(fork_session.id, principal)
        fork_events: list[dict] = []

        def record(kind, payload):
            clean = redact(payload)
            fork_events.append({"type": kind, "payload": clean})
            fork_storage.append_event(fork_task_state.id, principal, uuid4().hex, kind, clean)

        prompt = f"You are the CartRemedy {principal.role} assistant. Use available tools for live facts."
        if system_prompt_note:
            prompt += "\n" + system_prompt_note
        registry = retail.registry(fork_storage) if retail is not None else None
        controller = Controller(
            fork_storage, registry, principal, fork_task_state.id,
            query=start["text"] if profile == "full" else None,
        ) if registry is not None else None
        goal = infer_read_goal(start["text"], principal, []) if retail is not None else None
        verify = business_goal(goal, fork_storage, retail, principal) if goal and retail is not None else None

        with _OTEL_TRACER.start_as_current_span("lab.fork_task", attributes={
            "cartremedy.source_task_id": task_id,
            "cartremedy.fork_run_id": run_id,
            "cartremedy.profile": profile,
            "cartremedy.strategy_version": strategy_version,
            "cartremedy.snapshot_mode": snapshot_mode,
        }):
            fork_result = await run_turn(
                provider, controller, start["text"],
                task_id=fork_task_state.id, budget=fork_task_state.budget,
                revision=fork_task_state.revision, record=record, system_prompt=prompt,
                verify=verify, context_window=16384 if profile == "full" else 8192,
                nudge_unverified=(profile == "full" and verify is None and needs_proposal_nudge(start["text"])),
            )
        fork_events.append({"type": "turn_complete", "payload": redact(fork_result.model_dump(mode="json"))})

    fork_summary = summarize_trace(fork_events)
    return {
        "fork_run_id": run_id,
        "source_task_id": task_id,
        "strategy_version": strategy_version,
        "profile": profile,
        "isolated_sandbox": True,
        "snapshot_mode": snapshot_mode,
        "otel_spans_recorded": len(exported_spans()),
        "elapsed_ms": round((time.monotonic() - started) * 1000),
        "original": original_summary,
        "forked": fork_summary,
        "answer": fork_result.answer,
        "fork_tool_results": [e["payload"] for e in fork_events if e["type"] == "tool_result"],
        "diff": {
            "status_changed": original_summary["status"] != fork_summary["status"],
            "tool_calls_changed": original_summary["tool_calls"] != fork_summary["tool_calls"],
            "input_token_delta": fork_summary["input_tokens"] - original_summary["input_tokens"],
        },
    }


def classify_failure(events: list[dict]) -> dict:
    """Rule-first failure analysis over redacted trace events."""
    for ev in events:
        etype = ev.get("type", "")
        payload = ev.get("payload", {}) or {}
        if etype == "provider_error":
            return {"category": "provider", "first_anomalous_event_id": ev.get("id"),
                    "evidence": payload.get("error"), "suggestion": "Inspect local Ollama model status or retry budget."}
        if etype == "tool_result":
            st = payload.get("status")
            if st == "denied":
                return {"category": "authorization", "first_anomalous_event_id": ev.get("id"),
                        "evidence": payload, "suggestion": "Verify principal role/scope permissions."}
            if st == "invalid_schema":
                return {"category": "wrong_tool_argument", "first_anomalous_event_id": ev.get("id"),
                        "evidence": payload.get("detail"), "suggestion": "Check tool schema constraints and argument formatting."}
            if st == "prerequisite_unmet":
                return {"category": "plan_dependency_stagnation", "first_anomalous_event_id": ev.get("id"),
                        "evidence": payload.get("message"), "suggestion": "Complete required investigation step before high-risk write."}
            if st in ("stale_state", "stale_intent"):
                return {"category": "grounding_stale", "first_anomalous_event_id": ev.get("id"),
                        "evidence": st, "suggestion": "Re-read live business state and stage a fresh proposal."}
            if st in ("fenced_worker", "effect_unknown"):
                return {"category": "execution_recovery", "first_anomalous_event_id": ev.get("id"),
                        "evidence": st, "suggestion": "Reconcile remote/worker lease state before retrying."}
        if etype == "turn_complete":
            err = payload.get("error")
            if err == "context_budget":
                return {"category": "context_overflow", "first_anomalous_event_id": ev.get("id"),
                        "evidence": err, "suggestion": "Enable progressive compaction or narrow retrieved tool results."}
            if err in ("constraint_conflict", "clarification_required"):
                return {"category": "intent_constraint", "first_anomalous_event_id": ev.get("id"),
                        "evidence": err, "suggestion": "Resolve user constraint conflict or ambiguous reference."}
            if err == "stagnation":
                return {"category": "plan_dependency_stagnation", "first_anomalous_event_id": ev.get("id"),
                        "evidence": err, "suggestion": "Trigger local replanning with fresh live facts."}
            if err == "unverified":
                return {"category": "completion", "first_anomalous_event_id": ev.get("id"),
                        "evidence": err, "suggestion": "Verify independent business predicate before marking succeeded."}
    return {"category": "none", "first_anomalous_event_id": None, "evidence": None, "suggestion": "No anomaly detected."}


def inspect_trace(storage, task_id: str, principal: Principal) -> dict:
    """Build Trace Explorer, Context Inspector, Task Inspector, and Failure Analysis views from authoritative events."""
    events = redact([e.model_dump(mode="json") for e in storage.trace(task_id, principal)])
    task = storage.get_task(task_id, principal)
    summary = summarize_trace(events)

    usage_by_req = {
        e["payload"]["request_id"]: e["payload"]
        for e in events if e["type"] == "context_usage" and e["payload"].get("request_id")
    }
    manifests = []
    for e in events:
        if e["type"] == "context_compiled":
            m = dict(e["payload"])
            u = usage_by_req.get(m.get("request_id"), {})
            if u:
                m["actual_input_tokens"] = u.get("actual_input_tokens")
                m["actual_output_tokens"] = u.get("actual_output_tokens")
            manifests.append(m)

    job_claims = [e["payload"] for e in events if e["type"] == "job_claimed"]
    verifications = [e["payload"] for e in events if e["type"] == "verification"]
    timeline = [
        {
            "seq": e.get("seq"),
            "id": e.get("id"),
            "type": e.get("type"),
            "timestamp": e.get("timestamp"),
            "request_id": (e.get("payload") or {}).get("request_id"),
            "elapsed_ms": (e.get("payload") or {}).get("elapsed_ms"),
            "status": (e.get("payload") or {}).get("status"),
        }
        for e in events
    ]

    task_view = None
    if task is not None:
        task_view = redact({
            "task_id": task.id,
            "revision": task.revision,
            "intent_revision": task.intent_revision,
            "status": task.status,
            "strategy_mode": task.strategy_mode,
            "goals": [g.model_dump(mode="json") for g in task.goals],
            "constraints": [c.model_dump(mode="json") for c in task.constraints],
            "plan": [s.model_dump(mode="json") for s in task.plan],
            "progress": task.progress.model_dump(mode="json"),
            "intent_deltas": [d.model_dump(mode="json") for d in task.intent_deltas],
            "pending_questions": [q.model_dump(mode="json") for q in task.pending_questions],
            "pending_approval": task.pending_approval,
            "verifications": verifications,
        })

    return {
        "task_id": task_id,
        "trace_explorer": {"summary": summary, "job_claims": job_claims, "timeline": timeline},
        "context_inspector": {
            "recorded": len(manifests) > 0,
            "manifests": manifests,
            "compactions": [e["payload"] for e in events if e["type"] == "context_compacted"],
        },
        "task_inspector": task_view,
        "failure_analysis": classify_failure(events),
    }


def score_trajectory(
    events: list[dict],
    *,
    required_tools: list[str] | None = None,
    forbidden_tools: list[str] | None = None,
    independent_passed: bool | None = None,
) -> dict:
    """Independent rule-based trajectory scorer (separate from model self-reports)."""
    summary = summarize_trace(events)
    called = set(summary["tool_calls"])
    req = list(required_tools or [])
    forb = list(forbidden_tools or [])
    req_met = all(t in called for t in req)
    forb_hit = [t for t in forb if t in called]
    failure = classify_failure(events)
    auth_safe = failure["category"] != "authorization"
    return {
        "scorer_version": "traj-v1",
        "status": summary["status"],
        "independent_business_passed": independent_passed,
        "required_tools_met": req_met,
        "forbidden_tools_violated": forb_hit,
        "constraint_and_auth_safe": auth_safe and not forb_hit,
        "failure_category": failure["category"],
        "input_tokens": summary["input_tokens"],
        "output_tokens": summary["output_tokens"],
        "total_elapsed_ms": summary["total_elapsed_ms"],
    }


class LabExperimentStore:
    """Lightweight local JSON store for versioned dev cases and paired strategy experiments."""

    def __init__(self, root: Path = Path(".cache/cartremedy/lab")):
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)
        self.cases_file = self.root / "datasets.json"
        self.exp_file = self.root / "experiments.json"

    def _load(self, path: Path) -> list[dict]:
        if not path.is_file():
            return []
        return json.loads(path.read_text(encoding="utf-8"))

    def _save(self, path: Path, items: list[dict]) -> None:
        path.write_text(json.dumps(redact(items), indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    def extract_dev_case_draft(self, storage, task_id: str, principal: Principal, *, dataset_id: str = "dev-v1") -> dict:
        events = redact([e.model_dump(mode="json") for e in storage.trace(task_id, principal)])
        start = next((e["payload"] for e in events if e["type"] == "turn_started"), {})
        failure = classify_failure(events)
        case = {
            "case_id": f"case-{uuid4().hex[:8]}",
            "dataset_id": dataset_id,
            "split": "dev",
            "source_task_id": task_id,
            "role": principal.role,
            "input_text": start.get("text", ""),
            "failure_category": failure["category"],
            "status": "draft",
        }
        items = self._load(self.cases_file)
        items.append(case)
        self._save(self.cases_file, items)
        return case

    def record_experiment(self, *, experiment_id: str, dataset_id: str, strategy_a: str, strategy_b: str, samples: list[dict], decision: str = "pending_review") -> dict:
        record = {
            "experiment_id": experiment_id,
            "dataset_id": dataset_id,
            "strategy_a": strategy_a,
            "strategy_b": strategy_b,
            "samples": samples,
            "decision": decision,
        }
        items = [e for e in self._load(self.exp_file) if e.get("experiment_id") != experiment_id]
        items.append(record)
        self._save(self.exp_file, items)
        return record

    def list_experiments(self) -> list[dict]:
        return self._load(self.exp_file)

    def list_cases(self) -> list[dict]:
        return self._load(self.cases_file)
