"""CartRemedy's authenticated local HTTP host."""

import asyncio
from uuid import uuid4
import base64
import binascii
import json
import os
from contextlib import asynccontextmanager
from typing import Annotated, Literal, Mapping

from .governance import Controller, Rejected, ToolRegistry

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field

from .lab import Divergence, fork_task, replay_turn, summarize_trace
from .privacy import redact
from .runtime.loop import TurnResult
from .runtime.provider import Provider
from .runtime.state import Goal, Principal, Session, TaskState
from .storage import Conflict, Missing, Storage
from .verification import ReadGoal, infer_read_goal


class OpenSession(BaseModel):
    model_config = ConfigDict(extra="forbid")
    profile: Literal["basic", "full"] = "basic"


class TurnRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(min_length=1, max_length=6000)
    image: str | None = Field(default=None, max_length=1_400_000)
    constraints: dict[str, str] = Field(default_factory=dict, max_length=12)
    inferred_constraints: dict[str, str] = Field(default_factory=dict, max_length=12)
    goal: ReadGoal | None = None
    continue_task: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")
    question_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")
    question_revision: int | None = Field(default=None, ge=0)
    strategy_mode: Literal["legacy_full", "harness_v2"] = "harness_v2"



class ProposalDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    digest: str = Field(pattern=r"^[0-9a-f]{64}$")


class TurnResponse(BaseModel):
    task: TaskState
    result: TurnResult


class NoTools:
    schemas = []

    async def invoke(self, call):
        return {"status": "unknown_tool", "error": "unknown_tool"}


def create_app(
    storage: Storage, principals_by_token: Mapping[str, Principal], *, provider: Provider | None = None,
    registry: ToolRegistry | None = None, retail=None, embedded_worker: bool = True,
) -> FastAPI:
    if retail is not None:
        registry = registry or retail.registry(storage)
    is_pg = getattr(storage, "dialect", "sqlite") == "postgresql"
    worker_loop_running = False

    @asynccontextmanager
    async def lifespan(_app):
        nonlocal worker_loop_running
        tasks = []
        stop_event = asyncio.Event()
        if retail is not None:
            from .events import RetailEvents

            events = RetailEvents(storage, retail)

            async def consume():
                while not stop_event.is_set():
                    await asyncio.to_thread(events.consume)
                    await asyncio.sleep(2)

            tasks.append(asyncio.create_task(consume()))
        if is_pg and embedded_worker and provider is not None:
            from .worker import AgentWorker

            agent_worker = AgentWorker(storage, provider, registry, retail)
            worker_loop_running = True
            tasks.append(asyncio.create_task(agent_worker.run_forever(stop_event=stop_event)))
        try:
            yield
        finally:
            worker_loop_running = False
            stop_event.set()
            for t in tasks:
                t.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)

    app = FastAPI(title="CartRemedy", lifespan=lifespan)
    bearer = HTTPBearer(auto_error=False)
    inference = asyncio.Lock()
    active = {}
    if retail is not None:
        app.mount("/products", StaticFiles(
            directory=retail.root / "examples/retail/storefront-web/public/products"
        ))
    app.add_middleware(CORSMiddleware, allow_origins=[
        f"http://{host}:{port}" for host in ("127.0.0.1", "localhost") for port in (20831, 20832)
    ], allow_methods=["GET", "POST", "PUT", "DELETE"],
        allow_headers=["Authorization", "Content-Type", "Last-Event-ID", "Idempotency-Key", "Prefer", "X-Operator-Token"],
        expose_headers=["Location", "Retry-After"])


    def principal_from_token(credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]) -> Principal:
        principal = principals_by_token.get(credentials.credentials) if credentials else None
        if principal is None:
            raise HTTPException(status_code=401, detail="Authentication required", headers={"WWW-Authenticate": "Bearer"})
        return principal

    def require_operator(credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]) -> str:
        import hmac, os

        expected = os.environ.get("CARTREMEDY_OPERATOR_TOKEN", "")
        if not expected:
            raise HTTPException(status_code=403, detail="Operator capability is not configured")
        if credentials is None or not hmac.compare_digest(credentials.credentials, expected):
            raise HTTPException(status_code=403, detail="Operator authorization required")
        return "local-operator"

    Actor = Annotated[Principal, Depends(principal_from_token)]
    Operator = Annotated[str, Depends(require_operator)]

    @app.get("/health/live")
    def health_live():
        return {"status": "alive"}

    @app.get("/health/ready")
    def health_ready():
        from fastapi.responses import JSONResponse
        from .runtime.provider import MlxOpenAIProvider, OllamaProvider

        checks: dict[str, object] = {"storage": "ok", "provider": "ok", "worker": "ok"}
        ok = True
        is_pg = getattr(storage, "dialect", "sqlite") == "postgresql"
        if is_pg:
            try:
                with storage.connection() as conn:
                    conn.execute("SELECT 1").fetchone()
                    ver = conn.execute("SELECT version_num FROM alembic_version").fetchone()
                    checks["migration"] = ver["version_num"] if ver else "unknown"
                    stale_row = conn.execute(
                        "SELECT COUNT(*) AS n FROM worker_health WHERE status='running' AND last_heartbeat >= NOW() - INTERVAL '30 seconds'"
                    ).fetchone()
                    checks["fresh_workers"] = int(stale_row["n"])
                    if not embedded_worker and int(stale_row["n"]) == 0:
                        checks["worker"] = "no_fresh_worker_heartbeat"
                        ok = False
                    slot_row = conn.execute(
                        "SELECT state, last_reason FROM model_runtime_slots WHERE state='quarantined' LIMIT 1"
                    ).fetchone()
                    if slot_row is not None:
                        checks["slot"] = f"quarantined:{slot_row['last_reason']}"
                        ok = False
                    brk_row = conn.execute(
                        "SELECT state, last_error FROM provider_circuit_breakers WHERE state='open' AND open_until > NOW() LIMIT 1"
                    ).fetchone()
                    if brk_row is not None:
                        checks["breaker"] = f"open:{brk_row['last_error']}"
                        ok = False
            except Exception:
                checks["storage"] = "unavailable"
                ok = False
        if isinstance(provider, OllamaProvider):
            try:
                meta = provider.endpoint.metadata()
                checks["model"] = meta.get("model")
                checks["provider_kind"] = "ollama"
            except Exception:
                checks["provider"] = "unavailable"
                ok = False
        elif isinstance(provider, MlxOpenAIProvider):
            try:
                meta = provider.verify_live_identity()
                checks["model"] = meta.get("model")
                checks["provider_kind"] = "mlx_openai"
                checks["model_digest"] = meta["digest"]
                checks["actual_context_ceiling"] = meta["context_window"]
            except Exception:
                checks["provider"] = "unavailable"
                ok = False
        elif provider is None:
            checks["provider"] = "unconfigured"
            ok = False
        prof = getattr(provider, "profile", None)
        if prof is not None:
            checks["profile_id"] = prof.profile_id
            checks["profile_digest"] = prof.profile_digest
            checks["vision"] = bool(prof.capabilities.vision)
        body = {"status": "ready" if ok else "degraded", "checks": checks, "retail": retail is not None}
        if not ok:
            return JSONResponse(status_code=503, content=body)
        return body

    @app.get("/health")
    def health():
        return {"status": "ready", "provider": provider is not None, "retail": retail is not None}

    @app.get("/ops/summary")
    def ops_summary(operator: Operator, window_hours: int = 1, max_samples: int = 1000):
        from .runtime_control import compute_ops_summary

        return compute_ops_summary(storage, window_hours=window_hours, max_samples=max_samples)

    class SlotResetRequest(BaseModel):
        model_config = ConfigDict(extra="forbid")
        server_key: str = Field(default="local-apple-silicon-gpu", min_length=1, max_length=128)

    @app.post("/ops/slots/reset")
    async def ops_reset_slot(req: SlotResetRequest, operator: Operator):
        from urllib.parse import urlsplit

        from .context import _embed_once
        from .ollama import DEFAULT_URL
        from .runtime.daemon_identity import daemon_boot_id, verified_replacement
        from .runtime.provider import MlxOpenAIProvider, ModelRequest, OllamaProvider, ProviderError
        from .runtime_control import DEFAULT_DEVICE_SLOT_KEY, InferenceGate

        device_key = os.environ.get("CARTREMEDY_DEVICE_SLOT_KEY", DEFAULT_DEVICE_SLOT_KEY)
        if not is_pg or req.server_key != device_key:
            raise HTTPException(status_code=409, detail="operator_reset_scope_mismatch")
        with storage.connection() as conn:
            slot = conn.execute(
                "SELECT state, slot_epoch, boot_id FROM model_runtime_slots WHERE server_key=?",
                (device_key,),
            ).fetchone()
        if slot is None or slot["state"] != "quarantined":
            raise HTTPException(status_code=409, detail="operator_reset_requires_quarantined_state")

        previous = slot["boot_id"]
        selected_url = provider.url if isinstance(provider, (OllamaProvider, MlxOpenAIProvider)) else None
        url = next((
            endpoint for endpoint in (selected_url, DEFAULT_URL)
            if endpoint and previous.startswith(f"local:{urlsplit(endpoint).port}:")
        ), None)
        if url is None:
            raise HTTPException(status_code=409, detail="daemon_identity_unavailable")
        gate = InferenceGate(storage, server_key=device_key)
        try:
            replacement = await asyncio.to_thread(verified_replacement, url, previous)
            epoch = await asyncio.to_thread(gate.reserve_recovery, previous, int(slot["slot_epoch"]), replacement)
            if url == selected_url:
                from .runtime.provider import build_provider

                # The quarantined slot reserves this one probe. No business tools are available.
                probe = build_provider(provider.profile)
                probe.timeout = min(probe.timeout, 30)
                tools = [{"type": "function", "function": {
                    "name": "health_check", "description": "Confirm the local daemon works.",
                    "parameters": {"type": "object", "properties": {}},
                }}]
                messages = [{"role": "user", "content": "Call health_check once with no arguments."}]
                request = ModelRequest(messages=messages, tools=tools, max_output=128, request_id=uuid4().hex)
                result = await probe.complete(request)
                if len(result.calls) != 1 or result.calls[0].name != "health_check" or result.calls[0].arguments:
                    raise ProviderError("daemon_recovery_probe_failed")
            else:
                _, vectors = await _embed_once(["Local embedding health check."], url)
                if len(vectors[0]) != 1024:
                    raise ProviderError("daemon_recovery_probe_failed")
            if await asyncio.to_thread(daemon_boot_id, url) != replacement:
                raise ProviderError("daemon_restart_unverified")
            return await asyncio.to_thread(gate.finish_recovery, replacement, epoch)
        except (Conflict, ProviderError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.get("/sessions")
    def list_sessions(principal: Actor, limit: int = 20):
        """T23.6: Scoped session list so browsers recover active sessions without creating a new session on every login."""
        with storage.connection() as conn:
            rows = conn.execute(
                "SELECT id, actor_id, role, tenant_id, profile, state_version, created_at FROM sessions "
                "WHERE actor_id=? AND role=? AND tenant_id=? ORDER BY created_at DESC LIMIT ?",
                (principal.actor_id, principal.role, principal.tenant_id, min(max(1, limit), 100)),
            ).fetchall()
        return {"sessions": [dict(r) for r in rows]}

    @app.get("/sessions/{session_id}/tasks")
    def list_session_tasks(session_id: str, principal: Actor, limit: int = 30):
        """T23.6: Scoped task list + pending proposals/questions projection for a session."""
        if storage.get_session(session_id, principal) is None:
            raise HTTPException(status_code=404, detail="Session not found")
        with storage.connection() as conn:
            rows = conn.execute(
                "SELECT id, revision, status, state FROM tasks WHERE session_id=? ORDER BY revision DESC LIMIT ?",
                (session_id, min(max(1, limit), 100)),
            ).fetchall()
        items = []
        for r in rows:
            ts = TaskState.model_validate_json(r["state"])
            evs = storage.trace(ts.id, principal)
            start_ev = next((e.payload for e in evs if e.type == "turn_started"), {})
            done_ev = next((e.payload for e in reversed(evs) if e.type == "turn_complete"), {})
            items.append({
                "task_id": ts.id,
                "session_id": ts.session_id,
                "revision": ts.revision,
                "status": ts.status,
                "continues_task": ts.continues_task,
                "user_text": start_ev.get("text", ""),
                "answer": done_ev.get("answer", ""),
                "error": done_ev.get("error"),
                "pending_approval": ts.pending_approval,
                "open_questions": [q.model_dump(mode="json") for q in ts.pending_questions if q.status == "open"],
                "continue_eligible": ts.status in {"partial", "waiting_user", "waiting_approval", "budget_exhausted", "cancelled"},
            })
        return {"session_id": session_id, "tasks": items}

    @app.get("/proposals/pending")
    def list_pending_proposals(principal: Actor, limit: int = 50):
        """T23.6/T12.4: Scoped server-authoritative queue of proposals (pending/applied/rejected/unknown) for the caller."""
        application_status = "j.status" if is_pg else "NULL"
        application_join = "LEFT JOIN task_jobs j ON j.dedup_key = 'approve:' || p.id " if is_pg else ""
        with storage.connection() as conn:
            rows = conn.execute(
                "SELECT p.id, p.task_id, p.digest, p.body, t.status AS task_status, "
                f"a.decision AS approval_decision, r.result AS receipt_json, {application_status} AS application_status "
                "FROM proposals p "
                "JOIN tasks t ON t.id = p.task_id "
                "JOIN sessions s ON s.id = t.session_id "
                "LEFT JOIN approvals a ON a.proposal_id = p.id "
                "LEFT JOIN receipts r ON r.proposal_id = p.id "
                f"{application_join}"
                "WHERE s.actor_id=? AND s.role=? AND s.tenant_id=? "
                "ORDER BY p.id DESC LIMIT ?",
                (principal.actor_id, principal.role, principal.tenant_id, min(max(1, limit), 100)),
            ).fetchall()
        out = []
        for r in rows:
            body = json.loads(r["body"])
            rcpt = json.loads(r["receipt_json"]) if r["receipt_json"] else None
            if rcpt is not None:
                p_status = rcpt.get("status", "applied")
            elif r["approval_decision"] == "rejected":
                p_status = "rejected"
            elif r["application_status"] == "ready":
                p_status = "queued"
            elif r["application_status"] == "running":
                p_status = "applying"
            elif r["application_status"] in ("succeeded", "effect_unknown"):
                p_status = "effect_unknown"
            elif r["application_status"] is not None:
                p_status = r["application_status"]
            elif r["approval_decision"] == "approved":
                p_status = "effect_unknown"
            else:
                p_status = "pending" if r["task_status"] == "waiting_approval" else r["task_status"]
            out.append({
                "proposal_id": r["id"],
                "task_id": r["task_id"],
                "digest": r["digest"],
                "status": p_status,
                "proposal": body,
                "receipt": rcpt,
            })
        return {"proposals": out}

    @app.post("/sessions", status_code=201)
    def open_session(request: OpenSession, principal: Actor) -> Session:
        return storage.create_session(principal, request.profile)

    @app.get("/sessions/{session_id}")
    def get_session(session_id: str, principal: Actor) -> Session:
        session = storage.get_session(session_id, principal)
        if session is None:
            raise HTTPException(status_code=404, detail="Session not found")
        return session

    @app.post("/sessions/{session_id}/turns", status_code=201)
    async def turn(
        session_id: str,
        request: TurnRequest,
        principal: Actor,
        idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
        prefer: Annotated[str | None, Header(alias="Prefer")] = None,
    ):
        from .runtime_control import (
            MAX_IMAGE_BYTES,
            MAX_TEXT_CHARS,
            OverloadedError,
            canonical_digest,
            check_pg_admission_capacity,
            check_turn_submission_idempotency,
        )

        if len(request.text) > MAX_TEXT_CHARS:
            raise HTTPException(status_code=413, detail="Request text exceeds limit")
        session = storage.get_session(session_id, principal)
        if session is None:
            raise HTTPException(status_code=404, detail="Session not found")
        if provider is None:
            raise HTTPException(status_code=503, detail="Local model provider is unavailable")
        image_digest = None
        if request.image:
            if principal.role != "shopping":
                raise HTTPException(status_code=403, detail="Images are only available for shopping")
            try:
                image_data = base64.b64decode(request.image, validate=True)
            except binascii.Error as exc:
                raise HTTPException(status_code=422, detail="Invalid image encoding") from exc
            if len(image_data) > MAX_IMAGE_BYTES:
                raise HTTPException(status_code=413, detail="Image exceeds 4 MiB limit")
            if not image_data.startswith((b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff")):
                raise HTTPException(status_code=422, detail="Use a PNG or JPEG image")
            import hashlib

            image_digest = hashlib.sha256(image_data).hexdigest()
        hard_constraints = request.constraints
        inferred_constraints = {key: value for key, value in request.inferred_constraints.items()
                                if key not in hard_constraints}
        if any(len(key) > 80 or len(value) > 600 for key, value in (hard_constraints | inferred_constraints).items()):
            raise HTTPException(status_code=422, detail="Invalid constraint size")

        if idempotency_key is not None and not (1 <= len(idempotency_key) <= 128):
            raise HTTPException(status_code=422, detail="Invalid Idempotency-Key length")

        is_pg = getattr(storage, "dialect", "sqlite") == "postgresql"
        prov_profile = getattr(provider, "profile", None)
        req_digest = canonical_digest({
            "text": request.text,
            "continue_task": request.continue_task,
            "question_id": request.question_id,
            "question_revision": request.question_revision,
            "constraints": hard_constraints,
            "inferred_constraints": inferred_constraints,
            "goal": request.goal.model_dump(mode="json") if request.goal else None,
            "strategy_mode": request.strategy_mode,
            "image_digest": image_digest,
            "profile_digest": prov_profile.profile_digest if prov_profile is not None else None,
        })

        # T05.3: Reject image uploads explicitly when selected ModelProfile does not support vision
        if request.image and prov_profile is not None and not prov_profile.capabilities.vision:
            raise HTTPException(
                status_code=422,
                detail=f"Selected model profile '{prov_profile.profile_id}' does not support image input; continue with text.",
            )

        if is_pg:
            from .durable import PgJobQueue
            from .intent import apply_intent_update, needs_structured_contract
            from .planner import build_plan, derive_progress, local_replan
            from .task_contract import checkout_revision_scope, inventory_revision_scope
            from .worker import AgentWorker

            # Capture scoped business snapshot outside the admission lock
            business_snapshot = None
            if retail is not None:
                from .lab import capture_scoped_snapshot
                business_snapshot = capture_scoped_snapshot(storage, principal)

            def _parent_supersede(conn):
                if not request.continue_task:
                    return None
                prow = storage._task(conn, request.continue_task, principal)
                if prow is None or prow["session_id"] != session_id:
                    raise HTTPException(status_code=404, detail="Task not found")
                p_task = TaskState.model_validate_json(prow["state"])
                if p_task.status == "waiting_approval":
                    if checkout_revision_scope(p_task, request.text) is not None or inventory_revision_scope(p_task, request.text) is not None:
                        superseded_id = p_task.pending_approval
                        p_task = storage._checkpoint(
                            conn, prow,
                            p_task.model_copy(update={
                                "status": "partial",
                                "pending_approval": None,
                                "intent_revision": p_task.intent_revision + 1,
                            }),
                            uuid4().hex, "proposal_superseded",
                            {"superseded_proposal_id": superseded_id, "reason": "user_intent_revision"},
                        )
                        return p_task
                    raise HTTPException(status_code=409, detail="Complete or reject any pending action first")
                if p_task.status not in {"partial", "waiting_user", "budget_exhausted", "cancelled"}:
                    raise HTTPException(status_code=409, detail="Complete or reject any pending action first")
                return p_task

            def _build_state(conn, initial_task, parent_task):
                user_id = uuid4().hex
                previous = parent_task
                if previous is None:
                    prev_row = conn.execute(
                        "SELECT t.state FROM tasks t JOIN sessions s ON s.id = t.session_id "
                        "WHERE t.session_id = ? AND t.id != ? AND s.actor_id = ? AND s.role = ? AND s.tenant_id = ? "
                        "ORDER BY t.revision DESC LIMIT 1",
                        (session_id, initial_task.id, principal.actor_id, principal.role, principal.tenant_id),
                    ).fetchone()
                    previous = TaskState.model_validate_json(prev_row["state"]) if prev_row else None
                effective_goal = request.goal or (infer_read_goal(request.text, principal, previous.constraints if previous else []) if retail else None)
                predicate = effective_goal.model_dump(mode="json") if effective_goal else {}
                goal = Goal(id=user_id, source_message_id=user_id, text=redact(request.text), predicate=predicate)
                goals, constraints, plan, questions, intent_delta, conflicts, clarification = apply_intent_update(
                    previous_goals=list(parent_task.goals) if parent_task else [],
                    previous_constraints=list(previous.constraints) if previous else [],
                    previous_plan=list(parent_task.plan) if parent_task else [],
                    previous_questions=list(previous.pending_questions) if previous else [],
                    previous_intent_revision=previous.intent_revision if previous else 0,
                    text=request.text,
                    user_msg_id=user_id,
                    hard_constraints=hard_constraints,
                    inferred_constraints=inferred_constraints,
                    role=principal.role,
                    base_goal=goal, question_id=request.question_id, question_revision=request.question_revision,
                    known_target_refs=tuple(
                        g.target_ref for g in previous.goals
                        if g.target_ref and (g.status == "satisfied" or
                                             any(step.target_ref == g.target_ref and step.evidence_id for step in previous.plan))
                    ) if previous else (),
                )
                if request.goal is None and retail is not None:
                    effective_goal = infer_read_goal(request.text, principal, constraints)
                    if effective_goal is not None:
                        goals = [
                            g.model_copy(update={"predicate": effective_goal.model_dump(mode="json")}) if g.id == user_id else g
                            for g in goals
                        ]
                state = {
                    "status": "waiting_user" if (conflicts or clarification is not None) else "running",
                    "intent_revision": intent_delta.revision,
                    "goals": goals,
                    "constraints": constraints,
                    "plan": plan,
                    "completed_steps": list(parent_task.completed_steps) if parent_task else [],
                    "continues_task": parent_task.id if parent_task else None,
                    "pending_questions": questions,
                    "intent_deltas": [*(previous.intent_deltas[-5:] if previous else []), intent_delta],
                    "strategy_mode": request.strategy_mode,
                    "model_profile_snapshot": prov_profile.snapshot() if prov_profile is not None else None,
                }
                if session.profile == "full":
                    allowed = {tool.name for tool in registry.permitted(principal.role)} if registry else set()
                    has_parent_structured = bool(
                        parent_task and any(d.source == "model_structured" for d in parent_task.intent_deltas)
                    )
                    proposed_plan = (
                        [] if (has_parent_structured or needs_structured_contract(request.text, principal, allowed, parent=parent_task))
                        else build_plan(principal.role, request.text, state["goals"], constraints)
                    )
                    if proposed_plan:
                        state["plan"] = local_replan(state.get("plan", []), proposed_plan)
                    state["progress"] = derive_progress(state["plan"], state["goals"], state["pending_questions"])
                turn_start_payload = {
                    "text": redact(request.text),
                    "image": bool(request.image),
                    "intent_revision": intent_delta.revision,
                    "strategy_mode": request.strategy_mode,
                }
                if business_snapshot is not None:
                    turn_start_payload["business_snapshot"] = business_snapshot
                updated_task = initial_task.model_copy(update=state)
                intent_payload = intent_delta.model_dump(mode="json") if session.profile == "full" else None
                immediate_result = None
                clar_payload = None
                if conflicts:
                    immediate_result = TurnResult(
                        status="waiting_user", error="constraint_conflict",
                        answer="Please confirm the current values for " + ", ".join(conflicts) + ".",
                        budget=updated_task.budget,
                    )
                elif clarification is not None:
                    clar_payload = clarification.model_dump(mode="json")
                    immediate_result = TurnResult(
                        status="waiting_user", error="clarification_required",
                        answer=clarification.prompt, budget=updated_task.budget,
                    )
                return {
                    "task": updated_task,
                    "user_id": user_id,
                    "turn_start_payload": turn_start_payload,
                    "intent_payload": intent_payload,
                    "immediate_result": immediate_result,
                    "clarification_payload": clar_payload,
                    "job_input": {
                        "kind": "turn",
                        "text": request.text,
                        "image": request.image,
                        "goal_id": goal.id,
                        "effective_goal": effective_goal.model_dump(mode="json") if effective_goal else None,
                        "continue_task": parent_task.id if parent_task else None,
                        "principal": principal.model_dump(mode="json"),
                    },
                }

            queue = PgJobQueue(storage)
            try:
                outcome, task_or_id, job_id, immediate_result = await asyncio.to_thread(
                    queue.admit_turn_atomic,
                    session_id=session_id,
                    principal=principal,
                    idempotency_key=idempotency_key,
                    request_digest=req_digest,
                    build_state_fn=_build_state,
                    parent_supersede_fn=_parent_supersede,
                    check_capacity=True,
                )
            except Conflict as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            except OverloadedError as exc:
                raise HTTPException(status_code=429, detail=exc.reason, headers={"Retry-After": str(exc.retry_after)}) from exc

            if outcome == "existing":
                existing_tid = str(task_or_id)
                existing_task = storage.get_task(existing_tid, principal)
                if existing_task is None:
                    raise HTTPException(status_code=404, detail="Task not found")
                evs = storage.trace(existing_tid, principal)
                done_ev = next((e.payload for e in reversed(evs) if e.type == "turn_complete"), None)
                if done_ev:
                    return TurnResponse(task=existing_task, result=TurnResult.model_validate(done_ev))
                # Never mislabel an in-flight queued/running task as partial!
                if prefer and "respond-async" in prefer.lower():
                    return JSONResponse(
                        status_code=202,
                        headers={"Location": f"/tasks/{existing_task.id}", "Retry-After": "1"},
                        content={"task": existing_task.model_dump(mode="json"), "status": existing_task.status, "async": True},
                    )
                # Sync caller waiting on an in-flight duplicate submission
                deadline = asyncio.get_running_loop().time() + 240.0
                while True:
                    cur = storage.get_task(existing_tid, principal)
                    if cur is not None and cur.status not in ("created", "running"):
                        existing_task = cur
                        break
                    if asyncio.get_running_loop().time() > deadline:
                        raise HTTPException(status_code=504, detail="Worker job timed out")
                    await asyncio.sleep(0.08)
                evs = storage.trace(existing_tid, principal)
                done_ev = next((e.payload for e in reversed(evs) if e.type == "turn_complete"), None)
                if done_ev:
                    return TurnResponse(task=existing_task, result=TurnResult.model_validate(done_ev))
                return TurnResponse(
                    task=existing_task,
                    result=TurnResult(status=existing_task.status if existing_task.status in {"succeeded", "partial", "waiting_user", "waiting_approval", "failed", "cancelled", "budget_exhausted"} else "partial", error=None, answer="", budget=existing_task.budget),
                )

            task = task_or_id
            if immediate_result is not None:
                return TurnResponse(task=task, result=immediate_result)

            # T23.6: Explicit async mode returns 202 + Location immediately after durable PG commit
            if prefer and "respond-async" in prefer.lower():
                if embedded_worker and not worker_loop_running:
                    asyncio.create_task(AgentWorker(storage, provider, registry, retail).run_once())
                return JSONResponse(
                    status_code=202,
                    headers={"Location": f"/tasks/{task.id}", "Retry-After": "1"},
                    content={"task": task.model_dump(mode="json"), "job_id": job_id, "status": "queued", "async": True},
                )

            if embedded_worker and not worker_loop_running:
                await AgentWorker(storage, provider, registry, retail).run_once()
            deadline = asyncio.get_running_loop().time() + 240.0
            while True:
                job_row = await asyncio.to_thread(queue.get_job, job_id)
                if job_row is None or job_row["status"] not in ("ready", "running"):
                    break
                if asyncio.get_running_loop().time() > deadline:
                    raise HTTPException(status_code=504, detail="Worker job timed out")
                await asyncio.sleep(0.08)
            final_task = storage.get_task(task.id, principal) or task
            trace_events = storage.trace(task.id, principal)
            turn_complete = next((e.payload for e in reversed(trace_events) if e.type == "turn_complete"), None)
            if turn_complete is not None:
                result = TurnResult(**turn_complete)
            else:
                result = TurnResult(status=final_task.status, error="worker_failed", answer="", budget=final_task.budget)
            return TurnResponse(task=final_task, result=result)

        async with inference:
            parent = None
            if request.continue_task:
                parent = storage.get_task(request.continue_task, principal)
                if parent is None or parent.session_id != session_id:
                    raise HTTPException(status_code=404, detail="Task not found")
                if parent.status == "waiting_approval":
                    from .task_contract import checkout_revision_scope, inventory_revision_scope

                    if checkout_revision_scope(parent, request.text) is not None or inventory_revision_scope(parent, request.text) is not None:
                        superseded_id = parent.pending_approval
                        parent = storage.checkpoint(
                            parent.model_copy(update={
                                "status": "partial",
                                "pending_approval": None,
                                "intent_revision": parent.intent_revision + 1,
                            }),
                            principal, uuid4().hex, "proposal_superseded",
                            {"superseded_proposal_id": superseded_id, "reason": "user_intent_revision"},
                        )
                    else:
                        raise HTTPException(status_code=409, detail="Complete or reject any pending action first")
                elif parent.status not in {"partial", "waiting_user", "budget_exhausted", "cancelled"}:
                    raise HTTPException(status_code=409, detail="Complete or reject any pending action first")
            user_id = uuid4().hex
            task = storage.create_task(session_id, principal)
            from .intent import apply_intent_update

            previous = parent or storage.latest_task(session_id, principal, exclude=task.id)
            effective_goal = request.goal or (infer_read_goal(request.text, principal, previous.constraints if previous else []) if retail else None)
            predicate = effective_goal.model_dump(mode="json") if effective_goal else {}
            goal = Goal(id=user_id, source_message_id=user_id, text=redact(request.text), predicate=predicate)
            goals, constraints, plan, questions, intent_delta, conflicts, clarification = apply_intent_update(
                previous_goals=list(parent.goals) if parent else [],
                previous_constraints=list(previous.constraints) if previous else [],
                previous_plan=list(parent.plan) if parent else [],
                previous_questions=list(previous.pending_questions) if previous else [],
                previous_intent_revision=previous.intent_revision if previous else 0,
                text=request.text,
                user_msg_id=user_id,
                hard_constraints=hard_constraints,
                inferred_constraints=inferred_constraints,
                role=principal.role,
                base_goal=goal, question_id=request.question_id, question_revision=request.question_revision,
                known_target_refs=tuple(
                    goal.target_ref for goal in previous.goals
                    if goal.target_ref and (goal.status == "satisfied" or
                                            any(step.target_ref == goal.target_ref and step.evidence_id for step in previous.plan))
                ) if previous else (),
            )
            if request.goal is None and retail is not None:
                effective_goal = infer_read_goal(request.text, principal, constraints)
                if effective_goal is not None:
                    goals = [
                        g.model_copy(update={"predicate": effective_goal.model_dump(mode="json")}) if g.id == user_id else g
                        for g in goals
                    ]
            state = {
                "status": "running",
                "intent_revision": intent_delta.revision,
                "goals": goals,
                "constraints": constraints,
                "plan": plan,
                "completed_steps": list(parent.completed_steps) if parent else [],
                "continues_task": parent.id if parent else None,
                "pending_questions": questions,
                "intent_deltas": [*(previous.intent_deltas[-5:] if previous else []), intent_delta],
                "strategy_mode": request.strategy_mode,
            }
            if session.profile == "full":
                from .intent import needs_structured_contract
                from .planner import build_plan, derive_progress, local_replan

                allowed = {tool.name for tool in registry.permitted(principal.role)} if registry else set()
                has_parent_structured = bool(
                    parent and any(d.source == "model_structured" for d in parent.intent_deltas)
                )
                proposed_plan = (
                    [] if (has_parent_structured or needs_structured_contract(request.text, principal, allowed, parent=parent))
                    else build_plan(principal.role, request.text, state["goals"], constraints)
                )
                if proposed_plan:
                    state["plan"] = local_replan(state.get("plan", []), proposed_plan)
                state["progress"] = derive_progress(state["plan"], state["goals"], state["pending_questions"])
            turn_start_payload = {
                "text": redact(request.text),
                "image": bool(request.image),
                "intent_revision": intent_delta.revision,
                "strategy_mode": request.strategy_mode,
            }
            if retail is not None:
                from .lab import capture_scoped_snapshot

                turn_start_payload["business_snapshot"] = capture_scoped_snapshot(storage, principal)
            task = task.model_copy(update=state)
            intent_payload = intent_delta.model_dump(mode="json") if session.profile == "full" else None
            task = storage.checkpoint(task, principal, user_id, "turn_started", turn_start_payload)
            if intent_payload is not None:
                storage.append_event(task.id, principal, uuid4().hex, "intent_updated", intent_payload)
            if conflicts:
                result = TurnResult(status="waiting_user", error="constraint_conflict",
                                    answer="Please confirm the current values for " + ", ".join(conflicts) + ".",
                                    budget=task.budget)
                task = storage.checkpoint(task.model_copy(update={"status": result.status}), principal, uuid4().hex,
                                          "turn_complete", result.model_dump(mode="json"))
                return TurnResponse(task=task, result=result)
            if clarification is not None:
                storage.append_event(task.id, principal, uuid4().hex, "clarification_requested", clarification.model_dump(mode="json"))
                result = TurnResult(status="waiting_user", error="clarification_required",
                                    answer=clarification.prompt, budget=task.budget)
                task = storage.checkpoint(task.model_copy(update={"status": result.status}), principal, uuid4().hex,
                                          "turn_complete", result.model_dump(mode="json"))
                return TurnResponse(task=task, result=result)
            from .worker import execute_turn_runtime
            task, result = await execute_turn_runtime(
                storage, provider, registry, retail, principal, session, task,
                text=request.text, image=request.image, goal_id=goal.id,
                effective_goal=effective_goal, parent=parent, active_registry=active,
            )
            return TurnResponse(task=task, result=result)

    @app.get("/sessions/{session_id}/events")
    def read_events(session_id: str, request: Request, principal: Actor, after: int = 0, follow: bool = False):
        cursor = request.headers.get("last-event-id")
        if cursor is not None:
            try:
                after = max(after, int(cursor))
            except ValueError as exc:
                raise HTTPException(status_code=422, detail="Invalid event cursor") from exc
        try:
            events = storage.events(session_id, principal, max(0, after))
        except Missing as exc:
            raise HTTPException(status_code=404, detail="Session not found") from exc
        if "text/event-stream" in request.headers.get("accept", ""):
            def encode(event):
                return f"id: {event.seq}\nevent: {event.type}\ndata: {event.model_dump_json()}\n\n"

            async def live():
                cursor = max(0, after)
                while not await request.is_disconnected():
                    batch = await asyncio.to_thread(storage.events, session_id, principal, cursor)
                    for item in batch:
                        cursor = item.seq
                        yield encode(item)
                    if not batch:
                        yield ": keepalive\n\n"
                    await asyncio.sleep(0.75)

            return StreamingResponse(live() if follow else (encode(event) for event in events),
                                     media_type="text/event-stream", headers={"Cache-Control": "no-store"})
        return events

    @app.post("/tasks/{task_id}/cancel")
    async def cancel_task(task_id: str, principal: Actor):
        task = storage.get_task(task_id, principal)
        if task is None:
            raise HTTPException(status_code=404, detail="Task not found")
        if task.status == "cancelled":
            return {"status": "cancelled"}
        if task.status == "succeeded":
            raise HTTPException(status_code=409, detail="Task already succeeded; committed effects cannot be rolled back")
        if is_pg:
            from .durable import PgJobQueue

            status = await asyncio.to_thread(PgJobQueue(storage).cancel_task_jobs, task_id, principal)
            if status is not None:
                return {"status": status}
        job = active.get(task_id)
        if job is None:
            raise HTTPException(status_code=409, detail="Task is not running")
        job.cancel()
        return {"status": "cancelling"}

    @app.get("/proposals/{proposal_id}/application")
    def proposal_application(proposal_id: str, principal: Actor):
        if not is_pg:
            raise HTTPException(status_code=404, detail="Proposal application not found")
        with storage.connection() as conn:
            row = conn.execute(
                "SELECT p.task_id, j.status, r.result FROM proposals p "
                "JOIN task_jobs j ON j.task_id = p.task_id AND j.dedup_key = ? "
                "LEFT JOIN receipts r ON r.proposal_id = p.id WHERE p.id = ?",
                (f"approve:{proposal_id}", proposal_id),
            ).fetchone()
        if row is None or storage.get_task(row["task_id"], principal) is None:
            raise HTTPException(status_code=404, detail="Proposal application not found")
        if row["result"] is not None:
            return json.loads(row["result"])
        if row["status"] in ("ready", "running"):
            return {
                "status": "queued" if row["status"] == "ready" else "applying",
                "task_id": row["task_id"],
            }
        for event in reversed(storage.trace(row["task_id"], principal)):
            if event.payload.get("proposal_id") != proposal_id:
                continue
            if event.type == "effect_unknown":
                return event.payload
            if event.type == "proposal_apply_error":
                return {"status": "failed", "error": event.payload.get("error", "apply_failed")}
        status = row["status"]
        if status == "succeeded":
            return {"status": "effect_unknown", "task_id": row["task_id"]}
        return {"status": status, "task_id": row["task_id"]}

    async def decide(proposal_id: str, decision: ProposalDecision, principal: Principal, approved: bool, prefer_async: bool = False):
        if registry is None:
            raise HTTPException(status_code=404, detail="Proposal not found")
        with storage.connection() as conn:
            row = conn.execute("SELECT task_id, digest FROM proposals WHERE id = ?", (proposal_id,)).fetchone()
            existing_receipt = conn.execute("SELECT result FROM receipts WHERE proposal_id = ?", (proposal_id,)).fetchone()
            existing_approval = conn.execute("SELECT decision FROM approvals WHERE proposal_id = ?", (proposal_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Proposal not found")
        task_id = row["task_id"]
        if is_pg and approved:
            task = storage.get_task(task_id, principal)
            if task is None:
                raise HTTPException(status_code=404, detail="not_found")
            if decision.digest != row["digest"]:
                raise HTTPException(status_code=409, detail="digest_mismatch")
            if existing_receipt is not None:
                return json.loads(existing_receipt["result"])
            if existing_approval is not None and existing_approval["decision"] == "rejected":
                raise HTTPException(status_code=409, detail="rejected")
            from .durable import PgJobQueue
            from .worker import AgentWorker

            queue = PgJobQueue(storage)
            job_id = await asyncio.to_thread(
                queue.enqueue,
                task_id,
                task.session_id,
                dedup_key=f"approve:{proposal_id}",
                priority=10,
                task_revision=task.revision,
                input_data={
                    "kind": "apply_proposal",
                    "proposal_id": proposal_id,
                    "digest": decision.digest,
                    "principal": principal.model_dump(mode="json"),
                },
            )
            if prefer_async:
                application = await asyncio.to_thread(proposal_application, proposal_id, principal)
                if application["status"] not in ("queued", "applying"):
                    return application
                return JSONResponse(
                    status_code=202, content=application,
                    headers={"Location": f"/proposals/{proposal_id}/application", "Retry-After": "1"},
                )
            if embedded_worker and not worker_loop_running:
                await AgentWorker(storage, provider, registry, retail).run_once()
            deadline = asyncio.get_running_loop().time() + 60.0
            while True:
                job_row = await asyncio.to_thread(queue.get_job, job_id)
                if job_row is None or job_row["status"] not in ("ready", "running"):
                    break
                if asyncio.get_running_loop().time() > deadline:
                    raise HTTPException(status_code=504, detail="Approval worker timed out")
                await asyncio.sleep(0.05)
            with storage.connection() as conn:
                receipt_row = conn.execute("SELECT result FROM receipts WHERE proposal_id = ?", (proposal_id,)).fetchone()
            if receipt_row is not None:
                return json.loads(receipt_row["result"])
            trace_events = storage.trace(task_id, principal)
            unknown_ev = next((e.payload for e in reversed(trace_events) if e.type == "effect_unknown" and e.payload.get("proposal_id") == proposal_id), None)
            if unknown_ev is not None:
                return unknown_ev
            err_ev = next((e.payload for e in reversed(trace_events) if e.type == "proposal_apply_error" and e.payload.get("proposal_id") == proposal_id), None)
            detail = err_ev.get("error", "apply_failed") if err_ev else "apply_failed"
            raise HTTPException(status_code=404 if detail == "not_found" else 409, detail=detail)
        try:
            return Controller(storage, registry, principal, task_id).decide(
                proposal_id, decision.digest, approved,
            )
        except Rejected as exc:
            raise HTTPException(status_code=404 if str(exc) == "not_found" else 409, detail=str(exc)) from exc

    @app.post("/proposals/{proposal_id}/approve")
    async def approve(proposal_id: str, decision: ProposalDecision, principal: Actor, request: Request):
        prefer_async = "respond-async" in request.headers.get("prefer", "").lower()
        return await decide(proposal_id, decision, principal, True, prefer_async=prefer_async)

    @app.post("/proposals/{proposal_id}/reject")
    async def reject(proposal_id: str, decision: ProposalDecision, principal: Actor):
        return await decide(proposal_id, decision, principal, False)

    @app.get("/tasks/{task_id}")
    def get_task(task_id: str, principal: Actor) -> TaskState:
        task = storage.get_task(task_id, principal)
        if task is None:
            raise HTTPException(status_code=404, detail="Task not found")
        return task

    @app.get("/lab/traces/{task_id}")
    def trace(task_id: str, principal: Actor):
        try:
            return redact([event.model_dump(mode="json") for event in storage.trace(task_id, principal)])
        except Missing as exc:
            raise HTTPException(status_code=404, detail="Trace not found") from exc

    @app.get("/lab/traces/{task_id}/evidence/{call_id:path}")
    def read_trace_evidence(task_id: str, call_id: str, principal: Actor):
        try:
            events = storage.trace(task_id, principal)
        except Missing as exc:
            raise HTTPException(status_code=404, detail="Trace not found") from exc
        for event in events:
            if event.type == "tool_result" and event.payload.get("call_id") == call_id:
                return redact({"task_id": task_id, "call_id": call_id, "seq": event.seq, "payload": event.payload})
        raise HTTPException(status_code=404, detail="Evidence ref not found")

    @app.post("/lab/traces/{task_id}/replay")
    async def replay(task_id: str, principal: Actor):
        try:
            data = [event.model_dump(mode="json") for event in storage.trace(task_id, principal)]
            return await replay_turn(data)
        except Missing as exc:
            raise HTTPException(status_code=404, detail="Trace not found") from exc
        except Divergence as exc:
            raise HTTPException(status_code=409, detail=f"replay_divergence:{exc}") from exc

    class ForkRequest(BaseModel):
        model_config = ConfigDict(extra="forbid")
        profile: Literal["basic", "full"] = "full"
        strategy_version: str = Field(default="fork-v1", min_length=1, max_length=64)
        system_prompt_note: str = Field(default="", max_length=500)
        mode: Literal["historical_checkpoint", "current_snapshot"] = "historical_checkpoint"

    @app.get("/lab/traces/{task_id}/summary")
    def trace_summary(task_id: str, principal: Actor):
        try:
            data = redact([event.model_dump(mode="json") for event in storage.trace(task_id, principal)])
            return summarize_trace(data)
        except Missing as exc:
            raise HTTPException(status_code=404, detail="Trace not found") from exc

    @app.get("/lab/traces/{task_id}/inspect")
    def trace_inspect(task_id: str, principal: Actor):
        from .lab import inspect_trace

        try:
            return inspect_trace(storage, task_id, principal)
        except Missing as exc:
            raise HTTPException(status_code=404, detail="Trace not found") from exc

    @app.post("/lab/traces/{task_id}/extract-case")
    def trace_extract_case(task_id: str, principal: Actor):
        from .lab import LabExperimentStore

        try:
            if is_pg:
                return formal_lab(principal).extract(task_id, principal)
            return LabExperimentStore().extract_dev_case_draft(storage, task_id, principal)
        except Missing as exc:
            raise HTTPException(status_code=404, detail="Trace not found") from exc
        except Divergence as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.get("/lab/experiments")
    def list_experiments(principal: Actor):
        from .lab import LabExperimentStore

        if principal.role != "merchant":
            raise HTTPException(status_code=403, detail="Merchant role required for Lab experiments")
        if is_pg:
            return formal_lab(principal).list(principal)
        store = LabExperimentStore()
        return {"experiments": store.list_experiments(), "cases": store.list_cases()}

    from .lab_store import SandboxApproval
    from .strict_scoring import InventoryOracle

    def formal_lab(principal):
        from .lab_store import PgLabStore

        if principal.role != "merchant":
            raise HTTPException(status_code=403, detail="Merchant role required for Lab experiments")
        if not is_pg:
            raise HTTPException(status_code=409, detail="Formal experiments require PostgreSQL")
        return PgLabStore(storage)

    class ExperimentStart(BaseModel):
        model_config = ConfigDict(extra="forbid")
        dataset_id: str = Field(pattern=r"^[0-9a-f]{32}$")
        version: int = Field(default=1, ge=1)
        idempotency_key: str = Field(min_length=8, max_length=128)

    class ExperimentAnnotation(BaseModel):
        model_config = ConfigDict(extra="forbid")
        decision: Literal["keep_baseline", "recommend_candidate", "needs_evidence"]
        reason: str = Field(min_length=1, max_length=1000)

    def lab_operation(operation, *args, **kwargs):
        try:
            return operation(*args, **kwargs)
        except Missing as exc:
            raise HTTPException(status_code=404, detail="Lab resource not found") from exc
        except (Conflict, Divergence) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.get("/lab/traces")
    def list_lab_traces(principal: Actor, limit: int = 30, task_id: str | None = None):
        with storage.connection() as conn:
            order_column = "t.seq" if is_pg else "t.rowid"
            rows = conn.execute(
                "SELECT t.id,t.session_id,t.status,t.revision FROM tasks t JOIN sessions s ON t.session_id=s.id "
                "WHERE s.actor_id=? AND s.tenant_id=? AND s.role=? AND (? = '' OR t.id = ?) "
                f"ORDER BY {order_column} DESC LIMIT ?",
                (principal.actor_id, principal.tenant_id, principal.role, task_id or "", task_id or "",
                 max(1, min(50, limit))),
            )
            return [dict(row) for row in rows]

    class ExperimentReview(InventoryOracle):
        sandbox_approval: SandboxApproval | None = None

    class AppendCaseRequest(BaseModel):
        model_config = ConfigDict(extra="forbid")
        source_task: str | None = None
        fixture_id: str | None = None

    class ReviewCaseRequest(BaseModel):
        model_config = ConfigDict(extra="forbid")
        oracle: dict
        sandbox_approval: dict | None = None

    @app.get("/lab/fixtures")
    def list_lab_fixtures(principal: Actor):
        from .lab_store import SYNTHETIC_FIXTURES

        formal_lab(principal)
        return {"fixtures": [
            {"fixture_id": f["fixture_id"], "domain": f["domain"], "role": f["role"], "text": f["text"]}
            for f in SYNTHETIC_FIXTURES.values()
        ]}

    @app.post("/lab/datasets/{dataset_id}/{version}/cases", status_code=201)
    def append_lab_case(dataset_id: str, version: int, req: AppendCaseRequest, principal: Actor):
        return lab_operation(
            formal_lab(principal).append_case, principal, dataset_id, version,
            source_task=req.source_task, fixture_id=req.fixture_id,
        )

    @app.post("/lab/datasets/{dataset_id}/{version}/cases/{case_id}/review")
    def review_lab_case(dataset_id: str, version: int, case_id: str, req: ReviewCaseRequest, principal: Actor):
        from .lab_store import parse_oracle_spec, parse_sandbox_script

        try:
            oracle = parse_oracle_spec(req.oracle)
            script = parse_sandbox_script(req.sandbox_approval)
        except Exception as exc:
            raise HTTPException(status_code=422, detail=f"invalid_oracle:{exc}") from exc
        return lab_operation(
            formal_lab(principal).review_case, principal, dataset_id, version, case_id, oracle, script,
        )

    @app.post("/lab/datasets/{dataset_id}/{version}/freeze-all")
    def freeze_lab_all(dataset_id: str, version: int, principal: Actor):
        return lab_operation(formal_lab(principal).freeze_dataset, principal, dataset_id, version)

    @app.post("/lab/datasets/{dataset_id}/{version}/freeze")
    def freeze_lab(dataset_id: str, version: int, review: ExperimentReview, principal: Actor):
        oracle = InventoryOracle.model_validate(review.model_dump(exclude={"sandbox_approval"}))
        return lab_operation(formal_lab(principal).freeze, principal, dataset_id, version, oracle,
                             review.sandbox_approval)

    @app.post("/lab/experiments", status_code=202)
    def start_lab(request: ExperimentStart, principal: Actor):
        if retail is None or provider is None:
            raise HTTPException(status_code=409, detail="Local Retail and Ollama are required")
        lab = formal_lab(principal)
        run = lab_operation(lab.start, principal, request.dataset_id, request.version, request.idempotency_key)
        return lab_operation(lab.run, principal, run)

    @app.get("/lab/experiments/{run_id}")
    def read_lab(run_id: str, principal: Actor):
        return lab_operation(formal_lab(principal).run, principal, run_id)

    @app.post("/lab/experiments/{run_id}/cancel")
    def cancel_lab(run_id: str, principal: Actor):
        return {"status": lab_operation(formal_lab(principal).cancel, principal, run_id)}

    @app.post("/lab/experiments/{run_id}/annotations", status_code=201)
    def annotate_lab(run_id: str, request: ExperimentAnnotation, principal: Actor):
        return {"id": lab_operation(formal_lab(principal).annotate, principal, run_id,
                                    request.decision, request.reason)}

    @app.post("/lab/traces/{task_id}/fork")
    async def fork(task_id: str, request: ForkRequest, principal: Actor):
        if provider is None:
            raise HTTPException(status_code=503, detail="Local model provider is unavailable")
        try:
            async with inference:
                return await fork_task(
                    storage, retail, provider, task_id, principal,
                    profile=request.profile, strategy_version=request.strategy_version,
                    system_prompt_note=request.system_prompt_note, mode=request.mode,
                )
        except Missing as exc:
            raise HTTPException(status_code=404, detail="Trace not found") from exc
        except Divergence as exc:
            raise HTTPException(status_code=409, detail=f"fork_error:{exc}") from exc

    if retail is not None:
        from .business_api import routes

        routes(app, Actor, storage, retail, registry)

    from .knowledge import KnowledgeBase

    kb = KnowledgeBase(storage)

    class IngestDocument(BaseModel):
        model_config = ConfigDict(extra="forbid")
        doc_id: str = Field(min_length=1, max_length=120)
        content: str = Field(min_length=1, max_length=200_000)
        format: Literal["markdown", "text", "json", "pdf_base64"] = "markdown"
        source: str = Field(default="", max_length=256)
        roles: list[Literal["shopping", "merchant"]] | None = None

    class QueryKnowledge(BaseModel):
        model_config = ConfigDict(extra="forbid")
        query: str = Field(min_length=1, max_length=500)
        limit: int = Field(default=5, ge=1, le=10)
        mode: Literal["bm25", "dense", "hybrid"] = "hybrid"

    @app.post("/kb/documents", status_code=201)
    async def kb_ingest(payload: IngestDocument, principal: Actor):
        raw: str | bytes = payload.content
        fmt = payload.format
        if fmt == "pdf_base64":
            try:
                raw = base64.b64decode(payload.content, validate=True)
            except binascii.Error as exc:
                raise HTTPException(status_code=422, detail="Invalid base64 PDF") from exc
            fmt = "pdf"
        try:
            return await kb.ingest(
                principal, doc_id=payload.doc_id, content=raw, fmt=fmt,
                source=payload.source, roles=set(payload.roles) if payload.roles else None,
            )
        except Rejected as exc:
            raise HTTPException(status_code=403 if str(exc) == "denied" else 422, detail=str(exc)) from exc

    @app.get("/kb/documents")
    def kb_list(principal: Actor):
        return {"documents": kb.list_documents(principal)}

    @app.delete("/kb/documents/{doc_id}")
    def kb_delete(doc_id: str, principal: Actor):
        try:
            deleted = kb.delete(principal, doc_id)
        except Rejected as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        if not deleted:
            raise HTTPException(status_code=404, detail="Document not found")
        return {"status": "deleted", "doc_id": doc_id}

    @app.post("/kb/query")
    async def kb_query(payload: QueryKnowledge, principal: Actor):
        try:
            return await kb.query(principal, payload.query, limit=payload.limit, mode=payload.mode)
        except Rejected as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    # --- T26.9 & T27.1-T27.4: Governed Diagnostics & Skill Candidate Endpoints ---
    class DiagnoseRequest(BaseModel):
        model_config = ConfigDict(extra="forbid")
        source_type: Literal["task", "lab_sample"] = "task"
        source_id: str = Field(min_length=1, max_length=128)
        domain: Literal["inventory", "checkout", "aftercare", "analytics"] = "inventory"
        score: dict | None = None
        observation: dict | None = None

    class GenerateCandidateRequest(BaseModel):
        model_config = ConfigDict(extra="forbid")
        source_task_id: str = Field(min_length=1, max_length=128)
        domain: Literal["inventory", "checkout", "aftercare", "analytics"]
        name: str = Field(min_length=2, max_length=61)
        triggers: list[str] = Field(min_length=1, max_length=12)
        diagnostic_category: str | None = None
        diagnostic_summary: str | None = None
        use_model: bool = True
        hint_keys: list[str] | None = None

    class RegressCandidateRequest(BaseModel):
        model_config = ConfigDict(extra="forbid")
        run_id: str = Field(min_length=1, max_length=128)
        min_cases: int = Field(default=4, ge=1, le=20)

    class ActivateCandidateRequest(BaseModel):
        model_config = ConfigDict(extra="forbid")
        expected_recipe_digest: str | None = None
        expected_regression_digest: str | None = None
        approve: bool = True

    class RevokeCandidateRequest(BaseModel):
        model_config = ConfigDict(extra="forbid")
        reason: str = Field(default="operator_revoked", min_length=1, max_length=200)

    @app.get("/lab/diagnostics")
    def lab_list_diagnostics(principal: Actor, limit: int = 50):
        from .diagnostics import list_diagnostic_reports

        return {"diagnostics": list_diagnostic_reports(storage, principal, limit=limit)}

    @app.post("/lab/diagnostics", status_code=201)
    def lab_create_diagnostic(payload: DiagnoseRequest, principal: Actor):
        from .diagnostics import diagnose_source, persist_diagnostic_report

        task_status = None
        task_error = None
        events: list[dict] = []
        if payload.source_type == "task":
            t = storage.get_task(payload.source_id, principal)
            if t is None:
                raise HTTPException(status_code=404, detail="Task not found")
            task_status = t.status
            evs = storage.trace(payload.source_id, principal)
            events = [e.model_dump(mode="json") for e in evs]
            done = next((e.payload for e in reversed(evs) if e.type == "turn_complete"), None)
            if isinstance(done, dict):
                task_error = done.get("error")
        report = diagnose_source(
            source_type=payload.source_type,
            source_id=payload.source_id,
            principal=principal,
            domain=payload.domain,
            task_status=task_status,
            task_error=task_error,
            events=events,
            score=payload.score,
            observation=payload.observation,
        )
        return persist_diagnostic_report(storage, principal, report)

    @app.get("/lab/candidates")
    def lab_list_candidates(principal: Actor):
        from .skill_candidates import SkillCandidateStore

        return {"candidates": SkillCandidateStore(storage).list_for(principal)}

    @app.post("/lab/candidates/generate", status_code=201)
    async def lab_generate_candidate(payload: GenerateCandidateRequest, principal: Actor):
        from .skill_candidates import SkillCandidateStore, SkillRecipe, propose_skill_recipe_with_model, validate_skill_recipe

        store = SkillCandidateStore(storage)
        if payload.use_model:
            if provider is None:
                raise HTTPException(status_code=503, detail="Local model provider is unavailable")
            recipe, meta = await propose_skill_recipe_with_model(
                provider,
                {"category": payload.diagnostic_category or "unknown", "summary": payload.diagnostic_summary or ""},
                domain=payload.domain,
                role=principal.role,
                name=payload.name,
                triggers=payload.triggers,
            )
            if recipe is None:
                raise HTTPException(status_code=422, detail=f"candidate_generation_rejected:{meta.get('error')}")
        else:
            try:
                recipe = SkillRecipe(
                    domain=payload.domain,
                    role=principal.role,
                    name=payload.name,
                    triggers=payload.triggers,
                    hint_keys=payload.hint_keys or [],
                )
                validate_skill_recipe(recipe, expected_domain=payload.domain, expected_role=principal.role)
            except Exception as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            meta = {"ok": True, "attempts": 0}
        try:
            draft = store.create_draft_from_recipe(principal, recipe, source_task_id=payload.source_task_id, source_type="repair_hint")
        except Rejected as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {"candidate": draft, "generation": meta}

    @app.post("/lab/candidates/{candidate_id}/regress")
    def lab_regress_candidate(candidate_id: str, payload: RegressCandidateRequest, principal: Actor):
        from .skill_candidates import SkillCandidateStore

        if not getattr(storage, "dialect", "sqlite") == "postgresql":
            raise HTTPException(status_code=501, detail="Candidate regression requires PostgreSQL Lab store")
        from .lab_store import PgLabStore

        try:
            return SkillCandidateStore(storage).run_regression_from_experiment(
                principal, candidate_id, run_id=payload.run_id, lab_store=PgLabStore(storage), min_cases=payload.min_cases,
            )
        except Rejected as exc:
            raise HTTPException(status_code=404 if str(exc) == "not_found" else 409, detail=str(exc)) from exc

    @app.post("/lab/candidates/{candidate_id}/activate")
    def lab_activate_candidate(
        candidate_id: str,
        payload: ActivateCandidateRequest,
        principal: Actor,
        x_operator_token: str | None = Header(default=None),
    ):
        import os
        from .skill_candidates import SkillCandidateStore

        expected_op = os.environ.get("CARTREMEDY_OPERATOR_TOKEN", "")
        if not expected_op or not x_operator_token or x_operator_token != expected_op:
            raise HTTPException(status_code=403, detail="operator_auth_required")
        try:
            return SkillCandidateStore(storage).decide(
                principal,
                candidate_id,
                approve=payload.approve,
                operator_id="operator:token",
                expected_recipe_digest=payload.expected_recipe_digest,
                expected_regression_digest=payload.expected_regression_digest,
            )
        except Rejected as exc:
            raise HTTPException(status_code=404 if str(exc) == "not_found" else 409, detail=str(exc)) from exc

    @app.post("/lab/candidates/{candidate_id}/revoke")
    def lab_revoke_candidate(
        candidate_id: str,
        payload: RevokeCandidateRequest,
        principal: Actor,
        x_operator_token: str | None = Header(default=None),
    ):
        import os
        from .skill_candidates import SkillCandidateStore

        expected_op = os.environ.get("CARTREMEDY_OPERATOR_TOKEN", "")
        if not expected_op or not x_operator_token or x_operator_token != expected_op:
            raise HTTPException(status_code=403, detail="operator_auth_required")
        try:
            return SkillCandidateStore(storage).revoke(
                principal, candidate_id, operator_id="operator:token", reason=payload.reason,
            )
        except Rejected as exc:
            raise HTTPException(status_code=404 if str(exc) == "not_found" else 409, detail=str(exc)) from exc

    return app


def _recent_conversation(events, current):
    starts = {}
    pairs = []
    size = 0
    for event in events:
        if event.task_id == current:
            continue
        if event.type == "turn_started" and event.payload.get("text"):
            starts[event.task_id] = event.payload["text"]
        elif event.type == "turn_complete" and event.task_id in starts and event.payload.get("answer"):
            user_msg = starts.pop(event.task_id)
            if event.payload.get("status") == "waiting_approval":
                continue
            pairs.append([{"role": "user", "content": user_msg},
                          {"role": "assistant", "content": event.payload["answer"]}])
    recent = []
    for pair in reversed(pairs[-6:]):
        size += len(json.dumps(pair, ensure_ascii=False).encode())
        if size > 5000:
            break
        recent[0:0] = pair
    return recent
