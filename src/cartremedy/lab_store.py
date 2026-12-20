"""Formal PG Lab data and bounded isolated runs."""

from datetime import date, datetime, timezone
import hashlib
import json
from pathlib import Path
import tempfile
import time
from typing import Literal
from uuid import uuid4

from .durable import PgJobQueue
from .lab import Divergence, _load_snapshot_into_sandbox, capture_scoped_snapshot
from .runtime.state import Goal, Principal
from .storage import Conflict, Missing, Storage
from .strict_scoring import (
    AftercareOracle,
    AnalyticsOracle,
    CheckoutOracle,
    InventoryObservation,
    InventoryOracle,
    capture_sandbox_before,
    collect_aftercare_observation,
    collect_analytics_observation,
    collect_checkout_observation,
    score_domain_case,
    score_inventory_case,
)
from pydantic import Field

from .runtime.state import Record
from .verification import infer_read_goal

STRATEGIES = ("legacy_full", "harness_v2")
MAX_CASES_PER_DATASET = 8


def _aftercare_synthetic_rows() -> list[dict]:
    today = date.today().isoformat()
    order_body = {
        "order_id": "CR-LABAFTER01",
        "status": "delivered",
        "placed_at": datetime.now(timezone.utc).isoformat(),
        "items": [{
            "product_id": "AR-1008-12LB",
            "title": "ACME Rest Weighted Blanket, Queen (12 lb)",
            "quantity": 1,
            "price": 49.0,
        }],
        "total": 49.0,
        "currency": "USD",
    }
    return [
        {"kind": "inventory", "id": "AR-1008-15LB", "owner": "acme-retail", "revision": 1, "body": json.dumps({"stock": 0})},
        {"kind": "order", "id": "CR-LABAFTER01", "owner": "synthetic-shopper-lab", "revision": 1, "body": json.dumps(order_body)},
        {"kind": "fulfillment", "id": "CR-LABAFTER01", "owner": "synthetic-shopper-lab", "revision": 1, "body": json.dumps({"delivered_at": today})},
    ]


SYNTHETIC_FIXTURES: dict[str, dict] = {
    "analytics_stock_read": {
        "fixture_id": "analytics_stock_read",
        "domain": "analytics_stock",
        "role": "merchant",
        "text": "First report total stock count, then list stock by category in descending order; do not modify inventory.",
        "retail_state": [],
        "cart_lines": [],
    },
    "inventory_name_lookup": {
        "fixture_id": "inventory_name_lookup",
        "domain": "inventory_stock",
        "role": "merchant",
        "text": "Review the full catalog (get_listings) and report the exact stock counts for signature espresso machine and chef's knife on separate lines as SKU: stock. Read-only, do not change inventory.",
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
        "text": "Buy 1 of AR-1301 and 1 of AR-1304, max budget $100 including shipping, ask approval before placing order.",
        "retail_state": [],
        "cart_lines": [],
    },
    "aftercare_exchange_oos_synthetic": {
        "fixture_id": "aftercare_exchange_oos_synthetic",
        "domain": "aftercare_item",
        "role": "shopping",
        "synthetic_actor_id": "synthetic-shopper-lab",
        "text": "For order CR-LABAFTER01, exchange AR-1008-12LB for AR-1008-15LB; item is in original condition, and refund if out of stock.",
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
    if kind == "catalog_facts":
        from .strict_scoring import CatalogFactsOracle
        return CatalogFactsOracle.model_validate(raw)
    if kind in {None, "inventory", "inventory_stock"}:
        return InventoryOracle.model_validate(raw)
    raise ValueError(f"unregistered oracle kind: {kind}")


class SandboxApproval(Record):
    sku: str = Field(min_length=1, max_length=80)
    quantity: int = Field(ge=1, le=1000)


class CheckoutApprovalScript(Record):
    kind: Literal["checkout_bundle"] = "checkout_bundle"
    allowed_cart_lines: dict[str, int] = Field(min_length=1)
    max_total_cents: int = Field(gt=0)


class AftercareApprovalScript(Record):
    kind: Literal["aftercare_item"] = "aftercare_item"
    order_id: str = Field(min_length=1, max_length=80)
    product_id: str = Field(min_length=1, max_length=80)
    allowed_actions: list[str] = Field(default_factory=lambda: ["exchange", "refund"])


def parse_sandbox_script(raw: dict | None):
    if raw is None:
        return None
    kind = raw.get("kind")
    if kind == "checkout_bundle":
        return CheckoutApprovalScript.model_validate(raw)
    if kind == "aftercare_item":
        return AftercareApprovalScript.model_validate(raw)
    return SandboxApproval.model_validate(raw)


def encode(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def digest(value):
    return hashlib.sha256(encode(value).encode()).hexdigest()


def scope(actor):
    return actor.tenant_id, actor.actor_id


def frozen_dataset_digest(cases, version):
    if len(cases) == 1:
        case = cases[0]
        return digest({
            "fixture": case["fixture_digest"], "input": json.loads(case["input_json"]),
            "oracle": json.loads(case["oracle_json"]), "version": version,
        })
    return digest({
        "protocol": "multi-case-v1", "version": version,
        "cases": [
            {"case_id": case["case_id"], "fixture": case["fixture_digest"],
             "input": json.loads(case["input_json"]), "oracle_digest": case["oracle_digest"]}
            for case in cases
        ],
    })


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
            retail_rows = _aftercare_synthetic_rows() if spec["fixture_id"] == "aftercare_exchange_oos_synthetic" else spec["retail_state"]
            fixture = {
                "version": 1,
                "scope_role": spec["role"],
                "scope_actor": spec.get("synthetic_actor_id", actor.actor_id),
                "retail_state": retail_rows,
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

    def review_case(self, actor, dataset, version, case_id, oracle, script=None):
        spec = oracle.model_dump(mode="json")
        if script is not None:
            if isinstance(oracle, InventoryOracle) and isinstance(script, SandboxApproval):
                if oracle.allowed_effects != {script.sku: script.quantity}:
                    raise Conflict("approval_script_outside_oracle")
            elif isinstance(oracle, CheckoutOracle) and isinstance(script, CheckoutApprovalScript):
                if script.allowed_cart_lines != oracle.expected_lines or script.max_total_cents > oracle.max_total_cents:
                    raise Conflict("approval_script_outside_oracle")
            elif isinstance(oracle, AftercareOracle) and isinstance(script, AftercareApprovalScript):
                if script.order_id != oracle.order_id or script.product_id != oracle.product_id:
                    raise Conflict("approval_script_outside_oracle")
            else:
                raise Conflict("approval_script_oracle_mismatch")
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
            dataset_digest = frozen_dataset_digest(cases, version)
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
                "SELECT d.dataset_id,d.version,d.status,d.digest,c.case_id,c.source_task,c.input_json,c.fixture_digest,c.oracle_json,c.oracle_digest "
                "FROM lab_dataset_versions d JOIN lab_cases c USING(tenant_id,owner_id,dataset_id,version) "
                "WHERE d.tenant_id=? AND d.owner_id=? ORDER BY d.created_at DESC LIMIT 50", scope(actor),
            )]
            runs = [dict(row) for row in conn.execute(
                "SELECT r.id,r.dataset_id,r.version,j.status FROM lab_runs r JOIN task_jobs j ON j.id=r.job_id "
                "WHERE r.tenant_id=? AND r.owner_id=? ORDER BY r.created_at DESC LIMIT 50", scope(actor),
            )]
        return {"cases": datasets, "experiments": runs}

    def start(
        self,
        actor,
        dataset,
        version,
        key,
        *,
        model_profile_id: str | None = None,
        scorer_version: str = "domain-strict-v3",
        comparison_axis: str = "compiler",
        candidate_id: str | None = None,
        candidate_recipe_digest: str | None = None,
    ):
        from .runtime.model_profile import DEFAULT_MODEL_PROFILES
        from .runtime_control import check_pg_admission_capacity

        if comparison_axis not in ("compiler", "skill_recipe"):
            raise Conflict("invalid_comparison_axis")
        if comparison_axis == "skill_recipe" and (not candidate_id or not candidate_recipe_digest):
            raise Conflict("candidate_required_for_skill_recipe_axis")
        prof_id = model_profile_id or "qwen3.5-9b-16k"
        try:
            prof = DEFAULT_MODEL_PROFILES.resolve(prof_id)
        except ValueError as exc:
            raise Conflict(str(exc)) from exc
        with self.storage.connection(write=True) as conn:
            conn.execute("SELECT pg_advisory_xact_lock(hashtextextended('cartremedy:admission', 0))")
            row = conn.execute(
                "SELECT status,digest FROM lab_dataset_versions WHERE tenant_id=? AND owner_id=? AND dataset_id=? "
                "AND version=? FOR UPDATE", (*scope(actor), dataset, version),
            ).fetchone()
            if row is None:
                raise Missing(dataset)
            if row["status"] != "frozen":
                raise Conflict("dataset_not_frozen")
            cases = conn.execute(
                "SELECT case_id, input_json, fixture_json, fixture_digest, oracle_json, oracle_digest "
                "FROM lab_cases WHERE tenant_id=? AND owner_id=? AND dataset_id=? AND version=? ORDER BY case_id",
                (*scope(actor), dataset, version),
            ).fetchall()
            try:
                valid = cases and all(
                    case["oracle_json"]
                    and digest(json.loads(case["oracle_json"])) == case["oracle_digest"]
                    and digest(json.loads(case["fixture_json"])) == case["fixture_digest"]
                    for case in cases
                ) and frozen_dataset_digest(cases, version) == row["digest"]
            except (TypeError, ValueError):
                valid = False
            if not valid:
                raise Conflict("dataset_digest_mismatch")
            case_cnt = len(cases)
            run_strategies = ["baseline_recipe", "candidate_recipe"] if comparison_axis == "skill_recipe" else list(STRATEGIES)
            config = {
                "comparison_axis": comparison_axis,
                "strategies": run_strategies,
                "candidate_id": candidate_id,
                "candidate_recipe_digest": candidate_recipe_digest,
                "model": prof.model_tag,
                "model_profile": prof.snapshot(),
                "context_window": prof.context_window,
                "fixture_backend": "isolated_retail_sqlite",
                "attempts": 1,
                "case_count": int(case_cnt),
                "scorer_version": scorer_version,
                "scorer_versions": ["inventory-strict-v1", scorer_version],
            }
            config["config_digest"] = digest(config)
            existing = conn.execute(
                "SELECT id,dataset_id,version,config_json FROM lab_runs WHERE tenant_id=? AND owner_id=? AND dedup_key=?",
                (*scope(actor), key),
            ).fetchone()
            if existing is not None:
                prev_cfg = json.loads(existing["config_json"]) if existing["config_json"] else {}
                if (existing["dataset_id"], existing["version"]) != (dataset, version) or (
                    prev_cfg.get("config_digest") and prev_cfg.get("config_digest") != config["config_digest"]
                ):
                    raise Conflict("experiment_idempotency_conflict")
                return existing["id"]
            check_pg_admission_capacity(conn, tenant_id=actor.tenant_id, actor_id=actor.actor_id, kind="lab_experiment")
            session = self.storage._create_session(conn, actor, "full")
            task = self.storage._create_task(conn, session.id, actor)
            run = uuid4().hex
            job = PgJobQueue._enqueue(conn, task.id, session.id, f"lab:{run}",
                                      {"kind": "lab_experiment", "principal": actor.model_dump(mode="json"),
                                       "run_id": run, "config_digest": config["config_digest"]}, -1, task.revision, 3)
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

    def get_run(self, run_id: str, actor) -> dict | None:
        try:
            return self.run(actor, run_id)
        except Missing:
            return None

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
                "job_id": row["job_id"], "control_task": row["control_task"],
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
            script = parse_sandbox_script(inputs.get("sandbox_approval")) if "sandbox_approval" in inputs else None
            # Synthetic shopping fixtures run under an isolated synthetic actor inside the SQLite sandbox ONLY
            sample_actor = actor
            if inputs.get("source_kind") == "registered_fixture" and inputs.get("role") == "shopping":
                sample_actor = Principal(
                    actor_id=str(inputs.get("synthetic_actor_id") or "synthetic-shopper-lab"),
                    role="shopping",
                    tenant_id=actor.tenant_id,
                )

            run_cfg = json.loads(run["config_json"]) if run["config_json"] else {}
            run_strategies = run_cfg.get("strategies") or STRATEGIES
            cand_row = None
            if run_cfg.get("comparison_axis") == "skill_recipe" and run_cfg.get("candidate_id"):
                from .skill_candidates import SkillCandidateStore
                cand_row = SkillCandidateStore(self.storage).get_scoped(actor, run_cfg["candidate_id"])

            for strategy in run_strategies:
                if (case["case_id"], strategy) in completed_pairs:
                    continue
                started = time.monotonic()
                with tempfile.TemporaryDirectory(prefix="cartremedy-lab-") as root:
                    isolated = Storage(Path(root) / "sample.sqlite")
                    _load_snapshot_into_sandbox(isolated, fixture)
                    # T27.3: Sandbox-only candidate recipe injection (production PG skill_candidates is NEVER mutated)
                    if strategy == "candidate_recipe" and cand_row is not None and cand_row.get("recipe_digest"):
                        from .skill_candidates import _ensure_sqlite_columns
                        with isolated.connection(write=True) as iconn:
                            _ensure_sqlite_columns(iconn)
                            iconn.execute(
                                "INSERT INTO skill_candidates("
                                "id, tenant_id, role, name, version, source_task_id, triggers_json, content, status, "
                                "regression_report_json, created_at, updated_at, owner_id, domain, candidate_kind, recipe_json, recipe_digest"
                                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'active', NULL, ?, ?, ?, ?, ?, ?, ?)",
                                (
                                    cand_row["id"], sample_actor.tenant_id, sample_actor.role, cand_row["name"],
                                    cand_row["version"], cand_row["source_task_id"], cand_row["triggers_json"],
                                    cand_row["content"], cand_row["created_at"], cand_row["updated_at"],
                                    sample_actor.actor_id, cand_row.get("domain", "inventory"),
                                    cand_row.get("candidate_kind", "repair_hint"), cand_row.get("recipe_json"),
                                    cand_row["recipe_digest"],
                                ),
                            )
                    # For synthetic aftercare fixture, ensure replacement product.in_stock matches stock=0
                    if inputs.get("fixture_id") == "aftercare_exchange_oos_synthetic":
                        with isolated.connection(write=True) as iconn:
                            istore, imerchant = retail.snapshot(iconn)
                            retail._stock_change(iconn, istore, imerchant, "AR-1008-15LB", 0)
                    session = isolated.create_session(sample_actor, "full")
                    task = isolated.create_task(session.id, sample_actor)
                    goal_id = uuid4().hex
                    inferred = infer_read_goal(text, sample_actor, [])
                    effective_strategy_mode = "harness_v2" if strategy in ("baseline_recipe", "candidate_recipe") else strategy
                    task = task.model_copy(update={"status": "running", "strategy_mode": effective_strategy_mode, "goals": [
                        Goal(id=goal_id, source_message_id=goal_id, text=text,
                             predicate=inferred.model_dump(mode="json") if inferred else {}),
                    ]})
                    task = isolated.checkpoint(task, sample_actor, goal_id, "turn_started", {"text": text})
                    before_stock = read_stock(isolated, retail)
                    before_snap = capture_sandbox_before(isolated, retail, sample_actor)
                    registry = retail.registry(isolated)
                    cur_task, result = await execute_turn_runtime(
                        isolated, provider, registry, retail, sample_actor, session, task,
                        text=text, image=None, goal_id=goal_id, effective_goal=inferred, parent=None,
                    )
                    total_in = result.budget.input_tokens
                    total_out = result.budget.output_tokens
                    all_task_ids = [cur_task.id]
                    if script is not None:
                        for _hop in range(4):
                            if result.status != "waiting_approval":
                                break
                            approved = apply_sandbox_script(isolated, registry, sample_actor, cur_task.id, script, before_stock)
                            if not approved:
                                break
                            cur_task = isolated.get_task(cur_task.id, sample_actor) or cur_task
                            if cur_task.status == "succeeded" or isinstance(script, (SandboxApproval, AftercareApprovalScript)):
                                break
                            # Multi-step checkout continuation through real execute_turn_runtime
                            next_task = isolated.create_task(session.id, sample_actor)
                            next_gid = uuid4().hex
                            next_text = "Continue with the remaining planned steps and stage the next approval."
                            next_task = next_task.model_copy(update={
                                "status": "running", "strategy_mode": strategy,
                                "continues_task": cur_task.id,
                                "intent_revision": cur_task.intent_revision,
                                "plan_revision": cur_task.plan_revision,
                                "goals": list(cur_task.goals),
                                "plan": list(cur_task.plan),
                                "intent_deltas": list(cur_task.intent_deltas),
                            })
                            next_task = isolated.checkpoint(next_task, sample_actor, next_gid, "turn_started", {"text": next_text})
                            cur_task, result = await execute_turn_runtime(
                                isolated, provider, registry, retail, sample_actor, session, next_task,
                                text=next_text, image=None, goal_id=next_gid, effective_goal=None, parent=cur_task,
                            )
                            total_in += result.budget.input_tokens
                            total_out += result.budget.output_tokens
                            all_task_ids.append(cur_task.id)

                    final_task = isolated.get_task(cur_task.id, sample_actor) or cur_task
                    after_stock = read_stock(isolated, retail)
                    effects = read_effects(isolated)
                    evidence = [
                        event.model_dump(mode="json")
                        for tid in all_task_ids
                        for event in isolated.trace(tid, sample_actor)
                    ]
                    unchanged_source = source_before == digest(capture_scoped_snapshot(self.storage, actor))
                    if isinstance(oracle, InventoryOracle):
                        score = score_inventory_case(oracle, InventoryObservation(
                            before=before_stock, after=after_stock, effects=effects, unexpected_scope_change=not unchanged_source,
                        ), evidence)
                    elif isinstance(oracle, CheckoutOracle):
                        obs = collect_checkout_observation(isolated, retail, sample_actor, before_snap, final_task, evidence)
                        score = score_domain_case(oracle, obs, evidence)
                    elif isinstance(oracle, AftercareOracle):
                        obs = collect_aftercare_observation(isolated, retail, sample_actor, before_snap, final_task, evidence)
                        score = score_domain_case(oracle, obs, evidence)
                    elif isinstance(oracle, AnalyticsOracle):
                        obs = collect_analytics_observation(isolated, retail, sample_actor, before_snap, final_task, result.answer, evidence)
                        score = score_domain_case(oracle, obs, evidence)
                    else:
                        score = score_domain_case(oracle, None, evidence)
                    sample = {
                        "case_id": case["case_id"], "strategy": strategy, "status": score["status"],
                        "fixture_digest": case["fixture_digest"], "sandbox_id": final_task.id, "score": score,
                        "answer": result.answer, "input_tokens": total_in,
                        "output_tokens": total_out, "elapsed_ms": round((time.monotonic() - started) * 1000),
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



def apply_sandbox_script(storage, registry, actor, task_id, script, before) -> bool:
    from .governance import Controller, Rejected

    if type(storage) is not Storage:
        raise Conflict("sandbox_required")
    drafts = [event.payload for event in storage.trace(task_id, actor)
              if event.type == "tool_result" and event.payload.get("status") == "waiting_approval"]
    if len(drafts) != 1:
        return False
    draft = drafts[0]
    proposal = draft["proposal"]
    tool_name = proposal.get("tool")
    args = proposal.get("arguments") or {}

    if isinstance(script, SandboxApproval):
        if script.sku not in before:
            return False
        if tool_name != "manage_inventory" or args != {
            "items": [{"listing_id": script.sku, "action": "restock", "quantity": script.quantity}],
        }:
            return False
        entries = [entry for item in proposal.get("preview", {}).get("items", [])
                   for entry in item.get("change", {}).get("items", [])]
        if (len(entries) != 1 or entries[0].get("target") != script.sku
                or entries[0].get("before") != before[script.sku]
                or entries[0].get("after") != before[script.sku] + script.quantity):
            return False
    elif isinstance(script, CheckoutApprovalScript):
        if tool_name == "set_cart_quantity":
            pid = str(args.get("product_id") or "").upper()
            qty = args.get("quantity")
            if pid not in script.allowed_cart_lines or qty != script.allowed_cart_lines[pid]:
                return False
        elif tool_name == "checkout":
            cap = args.get("max_total_cents")
            if cap is None or int(cap) > script.max_total_cents:
                return False
        else:
            return False
    elif isinstance(script, AftercareApprovalScript):
        if tool_name != "aftercare":
            return False
        if (str(args.get("order_id") or "").upper() != script.order_id.upper()
                or str(args.get("product_id") or "").upper() != script.product_id.upper()
                or str(args.get("action") or "").lower() not in script.allowed_actions):
            return False
    else:
        return False

    try:
        Controller(storage, registry, actor, task_id).decide(draft["proposal_id"], draft["digest"], True)
        return True
    except Rejected:
        return False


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
