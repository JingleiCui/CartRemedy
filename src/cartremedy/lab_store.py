"""Formal PG Lab data and bounded isolated runs."""

import hashlib
import json
from pathlib import Path
import tempfile
import time
from uuid import uuid4

from .durable import PgJobQueue
from .lab import Divergence, _load_snapshot_into_sandbox, capture_scoped_snapshot
from .runtime.state import Goal, Principal
from .storage import Conflict, Missing, Storage
from .strict_scoring import (
    AftercareObservation,
    AftercareOracle,
    AnalyticsObservation,
    AnalyticsOracle,
    CheckoutObservation,
    CheckoutOracle,
    InventoryObservation,
    InventoryOracle,
    score_domain_case,
    score_inventory_case,
)
from pydantic import Field

from .runtime.state import Record
from .verification import infer_read_goal

STRATEGIES = ("legacy_full", "harness_v2")
MAX_CASES_PER_DATASET = 8

SYNTHETIC_FIXTURES: dict[str, dict] = {
    "analytics_stock_read": {
        "fixture_id": "analytics_stock_read",
        "domain": "analytics_stock",
        "role": "merchant",
        "text": "Run a read-only SQL query on listings to report the total stock across all listings and the stock per category in descending order. Do not modify inventory.",
        "retail_state": [],
        "cart_lines": [],
    },
    "inventory_name_lookup": {
        "fixture_id": "inventory_name_lookup",
        "domain": "inventory_stock",
        "role": "merchant",
        "text": "Inspect the full catalog with get_listings() and recover the exact SKU and stock for 'signature espresso machine' and 'chef\\'s knife' (read-only).",
        "retail_state": [
            {"kind": "inventory", "id": "AR-1002", "owner": "acme-retail", "revision": 1, "body": "{\"stock\":3}"},
            {"kind": "inventory", "id": "AR-1003", "owner": "acme-retail", "revision": 1, "body": "{\"stock\":17}"},
        ],
        "cart_lines": [],
    },
    "checkout_bundle_synthetic": {
        "fixture_id": "checkout_bundle_synthetic",
        "domain": "checkout_bundle",
        "role": "shopping",
        "synthetic_actor_id": "synthetic-shopper-lab",
        "text": "Find in-stock kitchen items under $80 and list up to 2 matching products with SKU and price (read-only recommendation).",
        "retail_state": [],
        "cart_lines": [],
    },
}


def parse_oracle_spec(raw: dict):
    kind = raw.get("kind")
    if kind == "checkout_bundle":
        return CheckoutOracle.model_validate(raw)
    if kind == "aftercare_item":
        return AftercareOracle.model_validate(raw)
    if kind == "analytics_stock":
        return AnalyticsOracle.model_validate(raw)
    return InventoryOracle.model_validate(raw)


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

    def append_case(self, actor, dataset, version, *, source_task: str | None = None, fixture_id: str | None = None):
        if bool(source_task) == bool(fixture_id):
            raise Conflict("specify_exactly_one_case_source")
        if source_task:
            trace = self.storage.trace(source_task, actor)
            start = next((event.payload for event in trace if event.type == "turn_started"), {})
            fixture = start.get("business_snapshot")
            if not isinstance(fixture, dict) or not start.get("text") or start.get("image"):
                raise Divergence("historical_fixture_unavailable")
            source = self.storage.get_task(source_task, actor)
            input_payload = {"text": start["text"], "source_kind": "trace"}
            src_task_val, src_rev_val = source_task, source.revision
        else:
            spec = SYNTHETIC_FIXTURES.get(str(fixture_id))
            if spec is None:
                raise Conflict("unknown_fixture")
            fixture = {
                "version": 1,
                "scope_role": spec["role"],
                "scope_actor": spec.get("synthetic_actor_id", actor.actor_id),
                "retail_state": spec["retail_state"],
                "cart_lines": spec["cart_lines"],
            }
            input_payload = {
                "text": spec["text"],
                "source_kind": "registered_fixture",
                "fixture_id": spec["fixture_id"],
                "domain": spec["domain"],
                "role": spec["role"],
                "synthetic_actor_id": spec.get("synthetic_actor_id"),
            }
            src_task_val, src_rev_val = f"fixture:{spec['fixture_id']}", 0

        case_id = uuid4().hex
        f_digest = digest(fixture)
        with self.storage.connection(write=True) as conn:
            row = conn.execute(
                "SELECT status FROM lab_dataset_versions WHERE tenant_id=? AND owner_id=? AND dataset_id=? "
                "AND version=? FOR UPDATE", (*scope(actor), dataset, version),
            ).fetchone()
            if row is None:
                raise Missing(dataset)
            if row["status"] != "draft":
                raise Conflict("immutable_dataset")
            cnt = conn.execute(
                "SELECT COUNT(*) AS c FROM lab_cases WHERE tenant_id=? AND owner_id=? AND dataset_id=? AND version=?",
                (*scope(actor), dataset, version),
            ).fetchone()["c"]
            if int(cnt) >= MAX_CASES_PER_DATASET:
                raise Conflict("max_cases_exceeded")
            conn.execute(
                "INSERT INTO lab_cases(tenant_id,owner_id,dataset_id,version,case_id,source_task,source_revision,"
                "input_json,fixture_json,fixture_digest) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (*scope(actor), dataset, version, case_id, src_task_val, src_rev_val,
                 encode(input_payload), encode(fixture), f_digest),
            )
        return {"dataset_id": dataset, "version": version, "case_id": case_id, "fixture_digest": f_digest,
                "source_kind": input_payload["source_kind"], "text": input_payload["text"]}

    def review_case(self, actor, dataset, version, case_id, oracle, script: SandboxApproval | None = None):
        spec = oracle.model_dump(mode="json")
        if script is not None and isinstance(oracle, InventoryOracle) and oracle.allowed_effects != {script.sku: script.quantity}:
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
                "SELECT input_json FROM lab_cases WHERE tenant_id=? AND owner_id=? AND dataset_id=? AND version=? AND case_id=?",
                (*scope(actor), dataset, version, case_id),
            ).fetchone()
            if case is None:
                raise Missing(case_id)
            approved_input = json.loads(case["input_json"])
            if script is not None:
                approved_input["sandbox_approval"] = script.model_dump(mode="json")
            conn.execute(
                "UPDATE lab_cases SET oracle_json=?, oracle_digest=?, reviewer=?, input_json=? "
                "WHERE tenant_id=? AND owner_id=? AND dataset_id=? AND version=? AND case_id=?",
                (encode(spec), digest(spec), actor.actor_id, encode(approved_input),
                 *scope(actor), dataset, version, case_id),
            )
        return {"dataset_id": dataset, "version": version, "case_id": case_id, "oracle_digest": digest(spec)}

    def freeze_dataset(self, actor, dataset, version):
        with self.storage.connection(write=True) as conn:
            row = conn.execute(
                "SELECT status FROM lab_dataset_versions WHERE tenant_id=? AND owner_id=? AND dataset_id=? "
                "AND version=? FOR UPDATE", (*scope(actor), dataset, version),
            ).fetchone()
            if row is None:
                raise Missing(dataset)
            if row["status"] != "draft":
                raise Conflict("immutable_dataset")
            cases = conn.execute(
                "SELECT case_id, fixture_digest, input_json, oracle_json, oracle_digest FROM lab_cases "
                "WHERE tenant_id=? AND owner_id=? AND dataset_id=? AND version=? ORDER BY case_id",
                (*scope(actor), dataset, version),
            ).fetchall()
            if not cases:
                raise Conflict("empty_dataset")
            for c in cases:
                if not c["oracle_json"] or not c["oracle_digest"]:
                    raise Conflict(f"oracle_missing:{c['case_id']}")
            if len(cases) == 1:
                c0 = cases[0]
                dataset_digest = digest({
                    "fixture": c0["fixture_digest"],
                    "input": json.loads(c0["input_json"]),
                    "oracle": json.loads(c0["oracle_json"]),
                    "version": version,
                })
            else:
                dataset_digest = digest({
                    "protocol": "multi-case-v1",
                    "version": version,
                    "cases": [
                        {"case_id": c["case_id"], "fixture": c["fixture_digest"],
                         "input": json.loads(c["input_json"]), "oracle_digest": c["oracle_digest"]}
                        for c in cases
                    ],
                })
            conn.execute(
                "UPDATE lab_dataset_versions SET status='frozen', digest=?, reviewed_at=NOW() "
                "WHERE tenant_id=? AND owner_id=? AND dataset_id=? AND version=?",
                (dataset_digest, *scope(actor), dataset, version),
            )
        return {"dataset_id": dataset, "version": version, "digest": dataset_digest, "status": "frozen", "case_count": len(cases)}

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
            cases = conn.execute(
                "SELECT * FROM lab_cases WHERE tenant_id=? AND owner_id=? AND dataset_id=? AND version=? ORDER BY case_id",
                (*scope(actor), run["dataset_id"], run["version"]),
            ).fetchall()
            completed_pairs = {
                (item["case_id"], item["strategy"]) for item in conn.execute(
                    "SELECT case_id, strategy FROM lab_sample_results WHERE run_id=?", (run_id,),
                )
            }
        if not cases:
            raise Conflict("empty_dataset")
        source_before = digest(capture_scoped_snapshot(self.storage, actor))

        for case in cases:
            fixture = json.loads(case["fixture_json"])
            oracle_raw = json.loads(case["oracle_json"])
            oracle = parse_oracle_spec(oracle_raw)
            if digest(fixture) != case["fixture_digest"] or digest(oracle_raw) != case["oracle_digest"]:
                raise Conflict("lab_digest_mismatch")
            inputs = json.loads(case["input_json"])
            text = inputs["text"]
            script = SandboxApproval.model_validate(inputs["sandbox_approval"]) if "sandbox_approval" in inputs else None
            # Synthetic shopping fixtures run under an isolated synthetic actor inside the SQLite sandbox ONLY
            sample_actor = actor
            if inputs.get("source_kind") == "registered_fixture" and inputs.get("role") == "shopping":
                sample_actor = Principal(
                    actor_id=str(inputs.get("synthetic_actor_id") or "synthetic-shopper-lab"),
                    role="shopping",
                    tenant_id=actor.tenant_id,
                )

            for strategy in STRATEGIES:
                if (case["case_id"], strategy) in completed_pairs:
                    continue
                started = time.monotonic()
                with tempfile.TemporaryDirectory(prefix="cartremedy-lab-") as root:
                    isolated = Storage(Path(root) / "sample.sqlite")
                    _load_snapshot_into_sandbox(isolated, fixture)
                    session = isolated.create_session(sample_actor, "full")
                    task = isolated.create_task(session.id, sample_actor)
                    goal_id = uuid4().hex
                    inferred = infer_read_goal(text, sample_actor, [])
                    task = task.model_copy(update={"status": "running", "strategy_mode": strategy, "goals": [
                        Goal(id=goal_id, source_message_id=goal_id, text=text,
                             predicate=inferred.model_dump(mode="json") if inferred else {}),
                    ]})
                    task = isolated.checkpoint(task, sample_actor, goal_id, "turn_started", {"text": text})
                    before = read_stock(isolated, retail)
                    registry = retail.registry(isolated)
                    _, result = await execute_turn_runtime(
                        isolated, provider, registry, retail, sample_actor, session, task,
                        text=text, image=None, goal_id=goal_id, effective_goal=inferred, parent=None,
                    )
                    if script and result.status == "waiting_approval":
                        apply_sandbox_script(isolated, registry, sample_actor, task.id, script, before)
                    after = read_stock(isolated, retail)
                    effects = read_effects(isolated)
                    evidence = [event.model_dump(mode="json") for event in isolated.trace(task.id, sample_actor)]
                    unchanged_source = source_before == digest(capture_scoped_snapshot(self.storage, actor))
                    if isinstance(oracle, InventoryOracle):
                        score = score_inventory_case(oracle, InventoryObservation(
                            before=before, after=after, effects=effects, unexpected_scope_change=not unchanged_source,
                        ), evidence)
                    elif isinstance(oracle, AnalyticsOracle):
                        score = score_domain_case(oracle, AnalyticsObservation(
                            terminal_status=result.status,
                            reported_total_stock=sum(after.values()) if str(sum(after.values())) in result.answer else None,
                            reported_category_stocks=oracle.expected_category_stocks if not oracle.expected_category_stocks else None,
                            writes_count=len(effects),
                        ), evidence)
                    else:
                        score = score_domain_case(oracle, None, evidence)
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
