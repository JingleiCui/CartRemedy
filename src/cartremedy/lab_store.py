"""Formal PG Lab data and bounded isolated runs."""

import hashlib
import json
from pathlib import Path
import tempfile
import time
from uuid import uuid4

from .durable import PgJobQueue
from .lab import Divergence, _load_snapshot_into_sandbox, capture_scoped_snapshot
from .runtime.state import Goal
from .storage import Conflict, Missing, Storage
from .strict_scoring import InventoryObservation, InventoryOracle, score_inventory_case
from pydantic import Field

from .runtime.state import Record
from .verification import infer_read_goal

STRATEGIES = ("legacy_full", "harness_v2")


class SandboxApproval(Record):
    sku: str = Field(min_length=1, max_length=80)
    quantity: int = Field(ge=1, le=1000)


def encode(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def digest(value):
    return hashlib.sha256(encode(value).encode()).hexdigest()


def scope(actor):
    return actor.tenant_id, actor.actor_id


class PgLabStore:
    def __init__(self, storage):
        self.storage = storage

    def extract(self, task_id, actor):
        trace = self.storage.trace(task_id, actor)
        start = next((event.payload for event in trace if event.type == "turn_started"), {})
        fixture = start.get("business_snapshot")
        if not isinstance(fixture, dict) or not start.get("text") or start.get("image"):
            raise Divergence("historical_fixture_unavailable")
        source = self.storage.get_task(task_id, actor)
        dataset, case = uuid4().hex, uuid4().hex
        with self.storage.connection(write=True) as conn:
            conn.execute(
                "INSERT INTO lab_dataset_versions(tenant_id,owner_id,dataset_id,version,split,status) "
                "VALUES(?,?,?,1,'dev','draft')", (*scope(actor), dataset),
            )
            conn.execute(
                "INSERT INTO lab_cases(tenant_id,owner_id,dataset_id,version,case_id,source_task,source_revision,"
                "input_json,fixture_json,fixture_digest) VALUES(?,?,?,1,?,?,?,?,?,?)",
                (*scope(actor), dataset, case, task_id, source.revision, encode({"text": start["text"]}),
                 encode(fixture), digest(fixture)),
            )
        return {"dataset_id": dataset, "case_id": case, "version": 1, "status": "draft",
                "source_task": task_id, "text": start["text"], "fixture_digest": digest(fixture)}

    def freeze(self, actor, dataset, version, oracle: InventoryOracle, script: SandboxApproval | None = None):
        spec = oracle.model_dump(mode="json")
        if script is not None and oracle.allowed_effects != {script.sku: script.quantity}:
            raise Conflict("approval_script_outside_oracle")
        with self.storage.connection(write=True) as conn:
            row = conn.execute(
                "SELECT status FROM lab_dataset_versions WHERE tenant_id=? AND owner_id=? AND dataset_id=? "
                "AND version=? FOR UPDATE", (*scope(actor), dataset, version),
            ).fetchone()
            if row is None:
                raise Missing(dataset)
            if row["status"] != "draft":
                raise Conflict("immutable_dataset")
            case = conn.execute(
                "SELECT case_id, fixture_digest, input_json FROM lab_cases WHERE tenant_id=? AND owner_id=? "
                "AND dataset_id=? AND version=?", (*scope(actor), dataset, version),
            ).fetchone()
            approved_input = json.loads(case["input_json"])
            if script is not None:
                approved_input["sandbox_approval"] = script.model_dump(mode="json")
            dataset_digest = digest({"fixture": case["fixture_digest"], "input": approved_input,
                                     "oracle": spec, "version": version})
            conn.execute(
                "UPDATE lab_cases SET oracle_json=?, oracle_digest=?, reviewer=?,input_json=? WHERE tenant_id=? AND owner_id=? "
                "AND dataset_id=? AND version=?",
                (encode(spec), digest(spec), actor.actor_id, encode(approved_input), *scope(actor), dataset, version),
            )
            conn.execute(
                "UPDATE lab_dataset_versions SET status='frozen',digest=?,reviewed_at=NOW() "
                "WHERE tenant_id=? AND owner_id=? AND dataset_id=? AND version=?",
                (dataset_digest, *scope(actor), dataset, version),
            )
        return {"dataset_id": dataset, "version": version, "digest": dataset_digest, "status": "frozen"}

    def list(self, actor):
        with self.storage.connection() as conn:
            datasets = [dict(row) for row in conn.execute(
                "SELECT d.dataset_id,d.version,d.status,d.digest,c.case_id,c.source_task,c.input_json,c.fixture_digest "
                "FROM lab_dataset_versions d JOIN lab_cases c USING(tenant_id,owner_id,dataset_id,version) "
                "WHERE d.tenant_id=? AND d.owner_id=? ORDER BY d.created_at DESC LIMIT 50", scope(actor),
            )]
            runs = [dict(row) for row in conn.execute(
                "SELECT r.id,r.dataset_id,r.version,j.status FROM lab_runs r JOIN task_jobs j ON j.id=r.job_id "
                "WHERE r.tenant_id=? AND r.owner_id=? ORDER BY r.created_at DESC LIMIT 50", scope(actor),
            )]
        return {"cases": datasets, "experiments": runs}

    def start(self, actor, dataset, version, key):
        with self.storage.connection(write=True) as conn:
            row = conn.execute(
                "SELECT status,digest FROM lab_dataset_versions WHERE tenant_id=? AND owner_id=? AND dataset_id=? "
                "AND version=? FOR UPDATE", (*scope(actor), dataset, version),
            ).fetchone()
            if row is None:
                raise Missing(dataset)
            if row["status"] != "frozen":
                raise Conflict("dataset_not_frozen")
            conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(?,0))",
                         (encode([*scope(actor), key]),))
            existing = conn.execute(
                "SELECT id,dataset_id,version FROM lab_runs WHERE tenant_id=? AND owner_id=? AND dedup_key=?",
                (*scope(actor), key),
            ).fetchone()
            if existing is not None:
                if (existing["dataset_id"], existing["version"]) != (dataset, version):
                    raise Conflict("experiment_idempotency_conflict")
                return existing["id"]
            session = self.storage.create_session(actor, "full")
            task = self.storage.create_task(session.id, actor)
            run = uuid4().hex
            job = PgJobQueue._enqueue(conn, task.id, session.id, f"lab:{run}",
                                      {"kind": "lab_experiment", "principal": actor.model_dump(mode="json"),
                                       "run_id": run}, -1, task.revision, 3)
            config = {"strategies": STRATEGIES, "model": "qwen3.5:9b", "context_window": 16384,
                      "fixture_backend": "isolated_retail_sqlite", "attempts": 1}
            conn.execute(
                "INSERT INTO lab_runs(id,tenant_id,owner_id,dataset_id,version,dataset_digest,config_json,dedup_key,job_id,control_task) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)", (run, *scope(actor), dataset, version, row["digest"], encode(config),
                                             key, job, task.id),
            )
            return run

    @staticmethod
    def _run(conn, actor, run):
        found = conn.execute("SELECT * FROM lab_runs WHERE id=? AND tenant_id=? AND owner_id=?",
                             (run, *scope(actor))).fetchone()
        if found is None:
            raise Missing(run)
        return found

    def run(self, actor, run):
        with self.storage.connection() as conn:
            row = self._run(conn, actor, run)
            status = conn.execute("SELECT status FROM task_jobs WHERE id=?", (row["job_id"],)).fetchone()["status"]
            samples = [json.loads(item["result_json"]) for item in conn.execute(
                "SELECT result_json FROM lab_sample_results WHERE run_id=? ORDER BY case_id,strategy,attempt", (run,),
            )]
            reviews = [dict(item) for item in conn.execute(
                "SELECT id,reviewer,decision,reason FROM lab_annotations WHERE run_id=? ORDER BY created_at", (run,),
            )]
        return {"id": run, "status": status, "dataset_id": row["dataset_id"], "version": row["version"],
                "config": json.loads(row["config_json"]), "samples": samples, "annotations": reviews}

    def cancel(self, actor, run):
        with self.storage.connection() as conn:
            row = self._run(conn, actor, run)
        return PgJobQueue(self.storage).cancel_task_jobs(row["control_task"], actor)

    def annotate(self, actor, run, decision, reason):
        with self.storage.connection(write=True) as conn:
            self._run(conn, actor, run)
            item = uuid4().hex
            conn.execute("INSERT INTO lab_annotations(id,run_id,reviewer,decision,reason) VALUES(?,?,?,?,?)",
                         (item, run, actor.actor_id, decision, reason))
            return item

    async def execute(self, job, actor, retail, provider):
        from .worker import execute_turn_runtime

        run_id = job.input_data["run_id"]
        if retail is None:
            raise Divergence("retail_required")
        with self.storage.connection() as conn:
            run = self._run(conn, actor, run_id)
            case = conn.execute(
                "SELECT * FROM lab_cases WHERE tenant_id=? AND owner_id=? AND dataset_id=? AND version=?",
                (*scope(actor), run["dataset_id"], run["version"]),
            ).fetchone()
            completed = {item["strategy"] for item in conn.execute(
                "SELECT strategy FROM lab_sample_results WHERE run_id=? AND case_id=?", (run_id, case["case_id"]),
            )}
        fixture, oracle = json.loads(case["fixture_json"]), InventoryOracle.model_validate_json(case["oracle_json"])
        if digest(fixture) != case["fixture_digest"] or digest(oracle.model_dump(mode="json")) != case["oracle_digest"]:
            raise Conflict("lab_digest_mismatch")
        inputs = json.loads(case["input_json"])
        if digest({"fixture": case["fixture_digest"], "input": inputs,
                   "oracle": oracle.model_dump(mode="json"), "version": case["version"]}) != run["dataset_digest"]:
            raise Conflict("lab_dataset_digest_mismatch")
        text = inputs["text"]
        script = SandboxApproval.model_validate(inputs["sandbox_approval"]) if "sandbox_approval" in inputs else None
        source_before = digest(capture_scoped_snapshot(self.storage, actor))
        for strategy in STRATEGIES:
            if strategy in completed:
                continue
            started = time.monotonic()
            with tempfile.TemporaryDirectory(prefix="cartremedy-lab-") as root:
                isolated = Storage(Path(root) / "sample.sqlite")
                _load_snapshot_into_sandbox(isolated, fixture)
                session = isolated.create_session(actor, "full")
                task = isolated.create_task(session.id, actor)
                goal_id = uuid4().hex
                inferred = infer_read_goal(text, actor, [])
                task = task.model_copy(update={"status": "running", "strategy_mode": strategy, "goals": [
                    Goal(id=goal_id, source_message_id=goal_id, text=text,
                         predicate=inferred.model_dump(mode="json") if inferred else {}),
                ]})
                task = isolated.checkpoint(task, actor, goal_id, "turn_started", {"text": text})
                before = read_stock(isolated, retail)
                registry = retail.registry(isolated)
                _, result = await execute_turn_runtime(
                    isolated, provider, registry, retail, actor, session, task,
                    text=text, image=None, goal_id=goal_id, effective_goal=inferred, parent=None,
                )
                if script and result.status == "waiting_approval":
                    apply_sandbox_script(isolated, registry, actor, task.id, script, before)
                after = read_stock(isolated, retail)
                effects = read_effects(isolated)
                evidence = [event.model_dump(mode="json") for event in isolated.trace(task.id, actor)]
                unchanged_source = source_before == digest(capture_scoped_snapshot(self.storage, actor))
                score = score_inventory_case(oracle, InventoryObservation(
                    before=before, after=after, effects=effects, unexpected_scope_change=not unchanged_source,
                ), evidence)
                sample = {
                    "case_id": case["case_id"], "strategy": strategy, "status": score["status"],
                    "fixture_digest": case["fixture_digest"], "sandbox_id": task.id, "score": score,
                    "answer": result.answer, "input_tokens": result.budget.input_tokens,
                    "output_tokens": result.budget.output_tokens, "elapsed_ms": round((time.monotonic() - started) * 1000),
                    "trace": evidence, "source_unchanged": unchanged_source,
                }
                with self.storage.connection(write=True) as conn:
                    PgJobQueue.verify_fence(conn, job)
                    conn.execute(
                        "INSERT INTO lab_sample_results(run_id,case_id,strategy,attempt,fixture_digest,result_json) "
                        "VALUES(?,?,?,?,?,?) ON CONFLICT DO NOTHING",
                        (run_id, case["case_id"], strategy, job.attempt_count, case["fixture_digest"], encode(sample)),
                    )
        PgJobQueue(self.storage).complete(job)
        return "succeeded"


def read_stock(storage, retail):
    with storage.connection() as conn:
        _, merchant = retail.snapshot(conn)
        return {listing.listing_id: listing.stock for listing in merchant.all_listings()}



def apply_sandbox_script(storage, registry, actor, task_id, script, before):
    from .governance import Controller, Rejected

    if type(storage) is not Storage:
        raise Conflict("sandbox_required")
    drafts = [event.payload for event in storage.trace(task_id, actor)
              if event.type == "tool_result" and event.payload.get("status") == "waiting_approval"]
    if len(drafts) != 1 or script.sku not in before:
        return
    draft = drafts[0]
    proposal = draft["proposal"]
    if proposal.get("tool") != "manage_inventory" or proposal.get("arguments") != {
        "items": [{"listing_id": script.sku, "action": "restock", "quantity": script.quantity}],
    }:
        return
    entries = [entry for item in proposal.get("preview", {}).get("items", [])
               for entry in item.get("change", {}).get("items", [])]
    if (len(entries) != 1 or entries[0].get("target") != script.sku
            or entries[0].get("before") != before[script.sku]
            or entries[0].get("after") != before[script.sku] + script.quantity):
        return
    try:
        Controller(storage, registry, actor, task_id).decide(draft["proposal_id"], draft["digest"], True)
    except Rejected:
        return


def read_effects(storage):
    with storage.connection() as conn:
        rows = conn.execute(
            "SELECT r.id,r.result,a.decision FROM receipts r LEFT JOIN approvals a ON r.proposal_id=a.proposal_id"
        ).fetchall()
    effects = []
    for row in rows:
        data = json.loads(row["result"]).get("data", {})
        for item in data.get("items", []):
            for change in item.get("change", {}).get("items", []):
                if change.get("field") == "stock":
                    effects.append({
                        "sku": change["target"], "quantity": change["after"] - change["before"],
                        "receipt_id": row["id"], "approved": row["decision"] == "approved",
                    })
    return effects
