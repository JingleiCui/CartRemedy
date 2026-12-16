"""CartRemedy's authenticated local HTTP host."""

import asyncio
from uuid import uuid4
import base64
import binascii
import json
from contextlib import asynccontextmanager
from typing import Annotated, Literal, Mapping

from .governance import Controller, Rejected, ToolRegistry

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field

from .lab import Divergence, fork_task, replay_turn, summarize_trace
from .privacy import redact
from .runtime.loop import TurnResult, run_turn
from .runtime.provider import Provider
from .runtime.state import Constraint, Goal, Principal, Session, TaskState
from .storage import Missing, Storage
from .verification import ReadGoal, business_goal, has_write_intent, infer_read_goal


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
    ], allow_methods=["GET", "POST", "PUT", "DELETE"], allow_headers=["Authorization", "Content-Type", "Last-Event-ID"])


    def principal_from_token(credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]) -> Principal:
        principal = principals_by_token.get(credentials.credentials) if credentials else None
        if principal is None:
            raise HTTPException(status_code=401, detail="Authentication required", headers={"WWW-Authenticate": "Bearer"})
        return principal

    Actor = Annotated[Principal, Depends(principal_from_token)]

    @app.get("/health")
    def health():
        return {"status": "ready", "provider": provider is not None, "retail": retail is not None}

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
    async def turn(session_id: str, request: TurnRequest, principal: Actor) -> TurnResponse:
        session = storage.get_session(session_id, principal)
        if session is None:
            raise HTTPException(status_code=404, detail="Session not found")
        if provider is None:
            raise HTTPException(status_code=503, detail="Local model provider is unavailable")
        if request.image:
            if principal.role != "shopping":
                raise HTTPException(status_code=403, detail="Images are only available for shopping")
            try:
                image_data = base64.b64decode(request.image, validate=True)
            except binascii.Error as exc:
                raise HTTPException(status_code=422, detail="Invalid image encoding") from exc
            if not image_data.startswith((b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff")):
                raise HTTPException(status_code=422, detail="Use a PNG or JPEG image")
        hard_constraints = request.constraints
        inferred_constraints = {key: value for key, value in request.inferred_constraints.items()
                                if key not in hard_constraints}
        if any(len(key) > 80 or len(value) > 600 for key, value in (hard_constraints | inferred_constraints).items()):
            raise HTTPException(status_code=422, detail="Invalid constraint size")
        async with inference:
            from .context import Memory, assemble_context, merge_constraints, text_budget

            parent = None
            if request.continue_task:
                parent = storage.get_task(request.continue_task, principal)
                if parent is None or parent.session_id != session_id:
                    raise HTTPException(status_code=404, detail="Task not found")
                if parent.status not in {"partial", "waiting_user", "budget_exhausted", "cancelled"}:
                    raise HTTPException(status_code=409, detail="Complete or reject any pending action first")
            user_id = uuid4().hex
            task = storage.create_task(session_id, principal)
            previous = parent or storage.latest_task(session_id, principal, exclude=task.id)
            proposed_constraints = [
                Constraint(id=key, source_message_id=user_id, text=value, explicit=key in hard_constraints)
                for key, value in (inferred_constraints | hard_constraints).items()
            ]
            ceiling = text_budget(request.text) if principal.role == "shopping" else None
            if ceiling is not None:
                proposed_constraints.append(Constraint(
                    id="usd_budget", source_message_id=user_id, text=f"USD budget ceiling: {ceiling} cents.",
                    predicate={"usd_budget_cents": ceiling},
                ))
            constraints, conflicts = merge_constraints(previous.constraints if previous else [], proposed_constraints)
            effective_goal = request.goal or (infer_read_goal(request.text, principal, constraints) if retail else None)
            predicate = effective_goal.model_dump(mode="json") if effective_goal else {}
            goal = Goal(id=user_id, source_message_id=user_id, text=request.text, predicate=predicate)
            clean_goal = goal.model_copy(update={"text": redact(goal.text)})
            state = {
                "status": "running", "goals": [clean_goal], "constraints": constraints,
                "continues_task": parent.id if parent else None,
            }
            if parent:
                state.update({
                    "goals": [*parent.goals, clean_goal], "plan": parent.plan,
                    "completed_steps": parent.completed_steps,
                })
            if session.profile == "full":
                from .planner import build_plan, local_replan

                proposed_plan = build_plan(principal.role, request.text, state["goals"], constraints)
                if proposed_plan:
                    state["plan"] = local_replan(state.get("plan", []), proposed_plan)
            turn_start_payload = {"text": redact(request.text), "image": bool(request.image)}
            if retail is not None:
                from .lab import capture_scoped_snapshot

                turn_start_payload["business_snapshot"] = capture_scoped_snapshot(storage, principal)
            task = storage.checkpoint(task.model_copy(update=state), principal, user_id, "turn_started", turn_start_payload)

            if conflicts:
                result = TurnResult(status="waiting_user", error="constraint_conflict",
                                    answer="Please confirm the current values for " + ", ".join(conflicts) + ".",
                                    budget=task.budget)
                task = storage.checkpoint(task.model_copy(update={"status": result.status}), principal, uuid4().hex,
                                          "turn_complete", result.model_dump(mode="json"))
                return TurnResponse(task=task, result=result)

            from .worker import AgentWorker, execute_turn_runtime

            if is_pg:
                from .durable import PgJobQueue

                queue = PgJobQueue(storage)
                job_id = await asyncio.to_thread(
                    queue.enqueue,
                    task.id,
                    session_id,
                    dedup_key=f"turn:{task.id}:0",
                    task_revision=task.revision,
                    input_data={
                        "kind": "turn",
                        "text": request.text,
                        "image": request.image,
                        "goal_id": goal.id,
                        "effective_goal": effective_goal.model_dump(mode="json") if effective_goal else None,
                        "continue_task": parent.id if parent else None,
                        "principal": principal.model_dump(mode="json"),
                    },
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
                    result = TurnResult(status=final_task.status, answer="", budget=final_task.budget)
                return TurnResponse(task=final_task, result=result)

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
        if is_pg:
            from .durable import PgJobQueue

            cancelled = await asyncio.to_thread(PgJobQueue(storage).cancel_task_jobs, task_id)
            if cancelled > 0:
                return {"status": "cancelling"}
        job = active.get(task_id)
        if job is None:
            raise HTTPException(status_code=409, detail="Task is not running")
        job.cancel()
        return {"status": "cancelling"}

    async def decide(proposal_id: str, decision: ProposalDecision, principal: Principal, approved: bool):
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
    async def approve(proposal_id: str, decision: ProposalDecision, principal: Actor):
        return await decide(proposal_id, decision, principal, True)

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
