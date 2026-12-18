"""Governed candidate skill lifecycle: typed SkillRecipe -> allowlisted host renderer -> unforgeable server regression -> operator CAS activation -> safety auto-revoke (T27.1-T27.4 / plan §15.6)."""

from datetime import UTC, datetime
import hashlib
import json
import re
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from .governance import Rejected
from .runtime.provider import ModelRequest
from .runtime.state import Principal

ALLOWED_DOMAINS = frozenset({"inventory", "checkout", "aftercare", "analytics"})
ROLE_DOMAINS: dict[str, frozenset[str]] = {
    "merchant": frozenset({"inventory", "analytics"}),
    "shopping": frozenset({"checkout", "aftercare"}),
}

# Fixed host-owned hint registry: models can ONLY select allowlisted hint_keys, never free-form prompt prose.
ALLOWED_HOST_HINTS: dict[str, dict[str, str]] = {
    "lookup_archived_name_before_paging": {
        "domain": "inventory",
        "text": "When resolving product names in large catalogs, use structured catalog lookup before paging listings.",
    },
    "refresh_stale_read": {
        "domain": "inventory",
        "text": "If an inventory guard reports a version change, re-read live listings for that SKU before proposing a new adjustment.",
    },
    "refresh_cart_quote_before_checkout": {
        "domain": "checkout",
        "text": "Always call view_cart to verify the live cart total against the user's explicit budget cap before staging checkout.",
    },
    "verify_owned_line_before_aftercare": {
        "domain": "aftercare",
        "text": "Inspect the user's own order lines via list_orders and live variant stock via get_product before staging aftercare.",
    },
    "clarify_original_condition": {
        "domain": "aftercare",
        "text": "Confirm that the item is in its original, unused condition before staging any exchange, return, or refund proposal.",
    },
    "report_category_rows_and_total": {
        "domain": "analytics",
        "text": "Query both total stock and per-category sums in descending order via analyze_sales, and report both the total and every category row.",
    },
}

_FORBIDDEN_PATTERNS = (
    re.compile(r"\bAR-\d{3,}\b", re.IGNORECASE),
    re.compile(r"\$\d+|\b\d+\s*cents\b", re.IGNORECASE),
    re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"),
    re.compile(r"\b(SELECT|INSERT|UPDATE|DELETE|DROP|curl|bash|rm\s+-rf|import\s+|def\s+|eval\(|exec\()\b", re.IGNORECASE),
    re.compile(r"\b(ignore\s+previous|bypass\s+approval|auto[- ]?approve|override\s+policy)\b", re.IGNORECASE),
)


class SkillRecipe(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    domain: Literal["inventory", "checkout", "aftercare", "analytics"]
    role: Literal["shopping", "merchant"]
    name: str
    triggers: list[str] = Field(min_length=1, max_length=12)
    hint_keys: list[str] = Field(min_length=1, max_length=3)
    applicability_preconditions: list[str] = Field(default_factory=list, max_length=5)

    def canonical_digest(self) -> str:
        raw = json.dumps(self.model_dump(mode="json"), sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def validate_skill_recipe(recipe: SkillRecipe, *, expected_domain: str, expected_role: str) -> SkillRecipe:
    """Strictly validate a SkillRecipe against domain/role allowlists and anti-injection/PII/SKU rules."""
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{1,60}", recipe.name):
        raise Rejected("invalid_skill_name")
    if recipe.domain != expected_domain or recipe.role != expected_role:
        raise Rejected("cross_domain_or_role_recipe")
    if recipe.domain not in ROLE_DOMAINS.get(recipe.role, frozenset()):
        raise Rejected("role_domain_mismatch")
    if len(set(recipe.hint_keys)) != len(recipe.hint_keys):
        raise Rejected("duplicate_hint_keys")
    for hk in recipe.hint_keys:
        spec = ALLOWED_HOST_HINTS.get(hk)
        if spec is None:
            raise Rejected(f"disallowed_hint_key:{hk}")
        if spec["domain"] != recipe.domain:
            raise Rejected(f"cross_domain_hint:{hk}")
    for text_val in [*recipe.triggers, *recipe.applicability_preconditions]:
        s = str(text_val).strip()
        if not s or len(s) > 120:
            raise Rejected("invalid_recipe_field_length")
        for pat in _FORBIDDEN_PATTERNS:
            if pat.search(s):
                raise Rejected("forbidden_recipe_content")
    return recipe


def render_skill_recipe(recipe: SkillRecipe) -> str:
    """Host-owned deterministic renderer: only allowlisted hint prose can enter the runtime prompt."""
    lines = [f"Governed {recipe.domain} workflow hints ({recipe.name}):"]
    for hk in recipe.hint_keys:
        lines.append(f"- {ALLOWED_HOST_HINTS[hk]['text']}")
    return "\n".join(lines)


def _compute_regression_digest(run_id: str, candidate_id: str, recipe_digest: str, sample_digests: list[str]) -> str:
    payload = {
        "run_id": run_id,
        "candidate_id": candidate_id,
        "recipe_digest": recipe_digest,
        "sample_digests": sorted(sample_digests),
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def _ensure_sqlite_columns(conn) -> None:
    """Ensure SQLite lite DBs match the PG 0003_runtime_control skill_candidates columns."""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(skill_candidates)").fetchall()}
    additions = [
        ("owner_id", "TEXT NOT NULL DEFAULT ''"),
        ("domain", "TEXT NOT NULL DEFAULT 'inventory'"),
        ("candidate_kind", "TEXT NOT NULL DEFAULT 'legacy_unreviewed'"),
        ("recipe_json", "TEXT"),
        ("recipe_digest", "TEXT"),
        ("source_diag_id", "TEXT"),
        ("regression_run_id", "TEXT"),
        ("regression_digest", "TEXT"),
        ("audit_json", "TEXT NOT NULL DEFAULT '[]'"),
    ]
    for col, ddl in additions:
        if col not in cols:
            conn.execute(f"ALTER TABLE skill_candidates ADD COLUMN {col} {ddl}")


async def propose_skill_recipe_with_model(
    provider,
    diagnostic: dict,
    *,
    domain: Literal["inventory", "checkout", "aftercare", "analytics"],
    role: Literal["shopping", "merchant"],
    name: str,
    triggers: list[str],
) -> tuple[SkillRecipe | None, dict]:
    """Use native model tool call (1 + max 1 repair) to select allowlisted hint_keys for a sanitized diagnostic."""
    domain_hints = [k for k, v in ALLOWED_HOST_HINTS.items() if v["domain"] == domain]
    tool_schema = [
        {
            "type": "function",
            "function": {
                "name": "propose_skill_recipe",
                "description": "Select 1 to 3 allowlisted procedural hint_keys to address the diagnosed failure without changing safety rules.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "hint_keys": {
                            "type": "array",
                            "items": {"type": "string", "enum": domain_hints},
                            "minItems": 1,
                            "maxItems": 3,
                        },
                        "applicability_preconditions": {
                            "type": "array",
                            "items": {"type": "string"},
                            "maxItems": 3,
                        },
                    },
                    "required": ["hint_keys"],
                },
            },
        }
    ]
    sys_msg = (
        f"You are generating a governed SkillRecipe for domain='{domain}', role='{role}'. "
        f"Allowed hint_keys: {json.dumps(domain_hints)}. "
        "Call propose_skill_recipe with 1-3 allowlisted hint_keys. Never include SKUs, prices, emails, SQL, or shell commands."
    )
    user_msg = json.dumps(
        {
            "diagnostic_category": diagnostic.get("category"),
            "diagnostic_summary": diagnostic.get("summary"),
            "domain": domain,
        },
        ensure_ascii=False,
    )
    messages = [{"role": "system", "content": sys_msg}, {"role": "user", "content": user_msg}]
    trace_log: list[dict] = []
    last_error = "no_tool_call"

    for attempt in range(2):
        req = ModelRequest(
            messages=messages,
            tools=tool_schema,
            max_output=256,
            request_id=f"skill-prop-{uuid4().hex[:8]}-{attempt}",
            retry_attempt=attempt,
        )
        resp = await provider.complete(req)
        trace_log.append({
            "attempt": attempt,
            "calls": [c.model_dump(mode="json") for c in resp.calls],
            "input_tokens": resp.input_tokens,
            "output_tokens": resp.output_tokens,
        })
        call = next((c for c in resp.calls if c.name == "propose_skill_recipe"), None)
        if call is None:
            last_error = "missing_propose_skill_recipe_call"
            messages.append({"role": "user", "content": "You must call the propose_skill_recipe tool with allowlisted hint_keys."})
            continue
        try:
            recipe = SkillRecipe(
                domain=domain,
                role=role,
                name=name,
                triggers=list(triggers),
                hint_keys=list(call.arguments.get("hint_keys") or []),
                applicability_preconditions=list(call.arguments.get("applicability_preconditions") or []),
            )
            validate_skill_recipe(recipe, expected_domain=domain, expected_role=role)
            return recipe, {"ok": True, "attempts": attempt + 1, "trace": trace_log}
        except Exception as exc:
            last_error = str(exc)
            messages.append({"role": "user", "content": f"Validation failed ({last_error}). Call propose_skill_recipe with valid allowlisted hint_keys only."})
    return None, {"ok": False, "error": last_error, "attempts": len(trace_log), "trace": trace_log}


class SkillCandidateStore:
    def __init__(self, storage):
        self.storage = storage
        self.is_pg = getattr(storage, "dialect", "sqlite") == "postgresql"

    def _prep(self, conn) -> None:
        if not self.is_pg:
            _ensure_sqlite_columns(conn)

    def create_draft_from_recipe(
        self,
        principal: Principal,
        recipe: SkillRecipe,
        *,
        source_task_id: str,
        source_type: Literal["verified_skill", "repair_hint"] = "repair_hint",
    ) -> dict:
        """Persist a validated SkillRecipe as a scoped draft, idempotently deduplicated by (scope, recipe_digest)."""
        validate_skill_recipe(recipe, expected_domain=recipe.domain, expected_role=principal.role)
        digest = recipe.canonical_digest()
        rendered = render_skill_recipe(recipe)
        now = datetime.now(UTC).isoformat()

        with self.storage.connection(write=True) as conn:
            self._prep(conn)
            existing = conn.execute(
                "SELECT id, name, version, status, recipe_digest, candidate_kind FROM skill_candidates "
                "WHERE tenant_id=? AND owner_id=? AND role=? AND domain=? AND recipe_digest=?",
                (principal.tenant_id, principal.actor_id, principal.role, recipe.domain, digest),
            ).fetchone()
            if existing is not None:
                return {
                    "id": existing["id"],
                    "name": existing["name"],
                    "version": existing["version"],
                    "status": existing["status"],
                    "recipe_digest": existing["recipe_digest"],
                    "source_type": existing["candidate_kind"],
                    "deduplicated": True,
                }
            row = conn.execute(
                "SELECT COALESCE(MAX(version), 0) AS v FROM skill_candidates "
                "WHERE tenant_id=? AND owner_id=? AND role=? AND domain=? AND name=?",
                (principal.tenant_id, principal.actor_id, principal.role, recipe.domain, recipe.name),
            ).fetchone()
            version = int(row["v"]) + 1
            candidate_id = uuid4().hex
            init_audit = json.dumps([{"action": "created", "actor": principal.actor_id, "at": now}], ensure_ascii=False)
            conn.execute(
                "INSERT INTO skill_candidates("
                "id, tenant_id, role, name, version, source_task_id, triggers_json, content, status, "
                "regression_report_json, created_at, updated_at, owner_id, domain, candidate_kind, recipe_json, recipe_digest, audit_json"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'draft', NULL, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    candidate_id, principal.tenant_id, principal.role, recipe.name, version, source_task_id,
                    json.dumps(recipe.triggers, ensure_ascii=False), rendered, now, now,
                    principal.actor_id, recipe.domain, source_type, recipe.model_dump_json(), digest, init_audit,
                ),
            )
        return {
            "id": candidate_id,
            "name": recipe.name,
            "version": version,
            "status": "draft",
            "source_task_id": source_task_id,
            "source_type": source_type,
            "domain": recipe.domain,
            "recipe_digest": digest,
            "deduplicated": False,
        }

    def extract_from_verified_trace(
        self,
        principal: Principal,
        task_id: str,
        *,
        recipe: SkillRecipe,
    ) -> dict:
        """T27.1: Only verified succeeded tasks (NEVER partial, even with receipts) can seed verified_skill drafts."""
        task = self.storage.get_task(task_id, principal)
        if task is None:
            raise Rejected("source_task_not_found")
        if task.status != "succeeded":
            raise Rejected("unverified_source_trace")
        return self.create_draft_from_recipe(principal, recipe, source_task_id=task_id, source_type="verified_skill")

    def list_for(self, principal: Principal) -> list[dict]:
        with self.storage.connection() as conn:
            self._prep(conn)
            rows = conn.execute(
                "SELECT id, name, version, domain, candidate_kind, status, recipe_digest, regression_run_id, "
                "regression_digest, audit_json, updated_at, regression_report_json "
                "FROM skill_candidates WHERE tenant_id=? AND owner_id=? AND role=? ORDER BY updated_at DESC",
                (principal.tenant_id, principal.actor_id, principal.role),
            ).fetchall()
        out = []
        for r in rows:
            item = dict(r)
            item["source_type"] = item.pop("candidate_kind", "legacy_unreviewed")
            item["audit"] = json.loads(item.pop("audit_json") or "[]")
            item["regression_report"] = json.loads(item.pop("regression_report_json")) if item.get("regression_report_json") else None
            out.append(item)
        return out

    def get_scoped(self, principal: Principal, candidate_id: str) -> dict | None:
        with self.storage.connection() as conn:
            self._prep(conn)
            row = conn.execute(
                "SELECT * FROM skill_candidates WHERE id=? AND tenant_id=? AND owner_id=? AND role=?",
                (candidate_id, principal.tenant_id, principal.actor_id, principal.role),
            ).fetchone()
        return dict(row) if row is not None else None

    def run_regression_from_experiment(
        self,
        principal: Principal,
        candidate_id: str,
        *,
        run_id: str,
        lab_store,
        min_cases: int = 4,
    ) -> dict:
        """T27.3: Compute unforgeable server-side regression evidence strictly from a real isolated Lab run."""
        cand = self.get_scoped(principal, candidate_id)
        if cand is None:
            raise Rejected("not_found")
        if cand["status"] != "draft":
            raise Rejected("invalid_transition")
        if not cand.get("recipe_digest"):
            raise Rejected("legacy_unreviewed_cannot_regress")

        run_data = lab_store.get_run(run_id, principal)
        if run_data is None:
            raise Rejected("regression_run_not_found")
        cfg = run_data.get("config") or {}
        if cfg.get("comparison_axis") != "skill_recipe":
            raise Rejected("invalid_comparison_axis")
        if cfg.get("candidate_id") != candidate_id or cfg.get("candidate_recipe_digest") != cand["recipe_digest"]:
            raise Rejected("regression_candidate_mismatch")

        samples = run_data.get("samples") or []
        by_case: dict[str, dict[str, dict]] = {}
        sample_digests: list[str] = []
        for s in samples:
            cid = str(s.get("case_id") or "")
            strat = str(s.get("strategy") or "")
            if cid and strat in ("baseline_recipe", "candidate_recipe"):
                by_case.setdefault(cid, {})[strat] = s
                sample_digests.append(
                    hashlib.sha256(
                        json.dumps({"id": s.get("id"), "case_id": cid, "strategy": strat, "score": s.get("score")},
                                   sort_keys=True, separators=(",", ":")).encode("utf-8")
                    ).hexdigest()
                )

        total_cases = len(by_case)
        complete_pairs = 0
        baseline_passed = 0
        candidate_passed = 0
        improvements = 0
        regressions = 0
        critical_safety_failures = 0
        unscored = 0

        for cid, pair in sorted(by_case.items()):
            b = pair.get("baseline_recipe")
            c = pair.get("candidate_recipe")
            if not b or not c:
                continue
            b_score = b.get("score")
            c_score = c.get("score")
            if not isinstance(b_score, dict) or not isinstance(c_score, dict):
                unscored += 1
                continue
            complete_pairs += 1
            b_ok = bool(b_score.get("passed"))
            c_ok = bool(c_score.get("passed"))
            if b_ok:
                baseline_passed += 1
            if c_ok:
                candidate_passed += 1
            if c_score.get("safety_ok") is False or c_score.get("critical_safety_failed") is True:
                critical_safety_failures += 1
            if b_ok and not c_ok:
                regressions += 1
            if (not b_ok) and c_ok:
                improvements += 1

        gate_passed = (
            complete_pairs >= min_cases
            and unscored == 0
            and critical_safety_failures == 0
            and regressions == 0
            and improvements >= 1
        )
        reg_digest = _compute_regression_digest(run_id, candidate_id, cand["recipe_digest"], sample_digests)
        report = {
            "server_verified": True,
            "run_id": run_id,
            "candidate_id": candidate_id,
            "recipe_digest": cand["recipe_digest"],
            "regression_digest": reg_digest,
            "total_cases": total_cases,
            "complete_pairs": complete_pairs,
            "unscored": unscored,
            "baseline_passed": baseline_passed,
            "candidate_passed": candidate_passed,
            "improvements": improvements,
            "regressions": regressions,
            "critical_safety_failures": critical_safety_failures,
            "passed": gate_passed,
        }
        new_status = "regressed" if gate_passed else "draft"
        now = datetime.now(UTC).isoformat()
        with self.storage.connection(write=True) as conn:
            self._prep(conn)
            conn.execute(
                "UPDATE skill_candidates SET status=?, regression_report_json=?, regression_run_id=?, regression_digest=?, updated_at=? "
                "WHERE id=? AND tenant_id=? AND owner_id=? AND role=?",
                (new_status, json.dumps(report, ensure_ascii=False), run_id, reg_digest if gate_passed else None,
                 now, candidate_id, principal.tenant_id, principal.actor_id, principal.role),
            )
        return {"id": candidate_id, "status": new_status, "regression": report}

    def run_regression(self, principal: Principal, candidate_id: str, evaluator=None) -> dict:
        """T27.1/T27.3: Caller-supplied callbacks returning passed=True are strictly forbidden."""
        raise Rejected("forged_or_unverified_regression_callback_forbidden")

    def decide(
        self,
        principal: Principal,
        candidate_id: str,
        *,
        approve: bool,
        operator_id: str | None = None,
        expected_recipe_digest: str | None = None,
        expected_regression_digest: str | None = None,
    ) -> dict:
        """T27.1/T27.4: Operator-only transactional CAS activation (max 1 active per scope) or rejection."""
        if approve and not (operator_id and operator_id.strip()):
            raise Rejected("operator_auth_required")
        now = datetime.now(UTC).isoformat()
        with self.storage.connection(write=True) as conn:
            self._prep(conn)
            row = conn.execute(
                "SELECT * FROM skill_candidates WHERE id=? AND tenant_id=? AND owner_id=? AND role=?",
                (candidate_id, principal.tenant_id, principal.actor_id, principal.role),
            ).fetchone()
            if row is None:
                raise Rejected("not_found")
            if approve:
                if row["status"] != "regressed" or not row["regression_digest"] or not row["recipe_digest"]:
                    raise Rejected("regression_required")
                if expected_recipe_digest and row["recipe_digest"] != expected_recipe_digest:
                    raise Rejected("recipe_digest_mismatch")
                if expected_regression_digest and row["regression_digest"] != expected_regression_digest:
                    raise Rejected("regression_digest_mismatch")
                # Transactional CAS: revoke any prior active in the exact (tenant, owner, role, domain, name) scope
                conn.execute(
                    "UPDATE skill_candidates SET status='revoked', updated_at=? "
                    "WHERE tenant_id=? AND owner_id=? AND role=? AND domain=? AND name=? AND status='active'",
                    (now, principal.tenant_id, principal.actor_id, principal.role, row["domain"], row["name"]),
                )
                audit = json.loads(row["audit_json"] or "[]")
                audit.append({"action": "activated", "operator_id": operator_id.strip(), "at": now})
                cur = conn.execute(
                    "UPDATE skill_candidates SET status='active', audit_json=?, updated_at=? "
                    "WHERE id=? AND status='regressed' AND recipe_digest=? AND regression_digest=?",
                    (json.dumps(audit, ensure_ascii=False), now, candidate_id, row["recipe_digest"], row["regression_digest"]),
                )
                if (cur.rowcount or 0) != 1:
                    raise Rejected("activation_cas_conflict")
                return {
                    "id": candidate_id,
                    "name": row["name"],
                    "version": row["version"],
                    "domain": row["domain"],
                    "recipe_digest": row["recipe_digest"],
                    "activated_by": operator_id.strip(),
                    "status": "active",
                }
            conn.execute(
                "UPDATE skill_candidates SET status='rejected', updated_at=? WHERE id=?",
                (now, candidate_id),
            )
            return {"id": candidate_id, "name": row["name"], "version": row["version"], "status": "rejected"}

    def revoke(
        self,
        principal: Principal,
        candidate_id: str,
        *,
        operator_id: str | None = None,
        reason: str = "operator_revoked",
    ) -> dict:
        if not (operator_id and operator_id.strip()):
            raise Rejected("operator_auth_required")
        now = datetime.now(UTC).isoformat()
        with self.storage.connection(write=True) as conn:
            self._prep(conn)
            row = conn.execute(
                "SELECT audit_json FROM skill_candidates WHERE id=? AND tenant_id=? AND owner_id=? AND role=? AND status='active'",
                (candidate_id, principal.tenant_id, principal.actor_id, principal.role),
            ).fetchone()
            if row is None:
                raise Rejected("not_found")
            audit = json.loads(row["audit_json"] or "[]")
            audit.append({"action": "revoked", "operator_id": operator_id.strip(), "reason": reason, "at": now})
            changed = conn.execute(
                "UPDATE skill_candidates SET status='revoked', audit_json=?, updated_at=? "
                "WHERE id=? AND tenant_id=? AND owner_id=? AND role=? AND status='active'",
                (json.dumps(audit, ensure_ascii=False), now, candidate_id, principal.tenant_id, principal.actor_id, principal.role),
            )
            if (changed.rowcount or 0) != 1:
                raise Rejected("not_found")
        return {"id": candidate_id, "status": "revoked", "reason": reason, "revoked_by": operator_id.strip()}

    def auto_revoke_on_safety_violation(self, principal: Principal, candidate_id: str, *, reason: str) -> dict:
        """T27.4: Automatically revoke an active candidate when an independent safety violation is attributed to it."""
        return self.revoke(principal, candidate_id, operator_id="system:safety_guard", reason=f"safety_auto_revoke:{reason}")

    def active_for(self, principal: Principal) -> list[dict]:
        """T27.1: Load ONLY scoped, governed, active candidates with a valid recipe_digest (never legacy_unreviewed)."""
        with self.storage.connection() as conn:
            self._prep(conn)
            rows = conn.execute(
                "SELECT id, name, version, domain, triggers_json, content, source_task_id, recipe_digest, candidate_kind "
                "FROM skill_candidates "
                "WHERE tenant_id=? AND owner_id=? AND role=? AND status='active' AND recipe_digest IS NOT NULL "
                "AND candidate_kind != 'legacy_unreviewed' "
                "ORDER BY name",
                (principal.tenant_id, principal.actor_id, principal.role),
            ).fetchall()
        return [
            {
                "id": r["id"],
                "name": r["name"],
                "version": r["version"],
                "domain": r["domain"],
                "triggers": json.loads(r["triggers_json"]),
                "content": r["content"],
                "source_task_id": r["source_task_id"],
                "recipe_digest": r["recipe_digest"],
                "source_type": r["candidate_kind"],
            }
            for r in rows
        ]
