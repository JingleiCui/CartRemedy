"""Verified candidate skill lifecycle: extract -> isolated regression -> approve/reject -> versioned active/revoke."""

from datetime import UTC, datetime
import json
import re
from typing import Callable
from uuid import uuid4

from .governance import Rejected
from .runtime.state import Principal


class SkillCandidateStore:
    def __init__(self, storage):
        self.storage = storage

    def extract_from_verified_trace(
        self,
        principal: Principal,
        task_id: str,
        *,
        name: str,
        triggers: list[str],
        content: str,
    ) -> dict:
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{1,60}", name):
            raise Rejected("invalid_skill_name")
        if not content.strip() or len(content) > 8192:
            raise Rejected("invalid_skill_content")
        task = self.storage.get_task(task_id, principal)
        if task is None:
            raise Rejected("source_task_not_found")
        # Only verified completed tasks (succeeded or with applied receipt) can seed candidate skills.
        with self.storage.connection() as conn:
            has_receipt = conn.execute(
                "SELECT 1 FROM receipts r JOIN proposals p ON p.id = r.proposal_id WHERE p.task_id = ? LIMIT 1",
                (task_id,),
            ).fetchone()
        if task.status != "succeeded" and not has_receipt:
            raise Rejected("unverified_source_trace")

        now = datetime.now(UTC).isoformat()
        candidate_id = uuid4().hex
        with self.storage.connection(write=True) as conn:
            row = conn.execute(
                "SELECT COALESCE(MAX(version), 0) FROM skill_candidates WHERE tenant_id = ? AND role = ? AND name = ?",
                (principal.tenant_id, principal.role, name),
            ).fetchone()
            version = int(row[0]) + 1
            conn.execute(
                "INSERT INTO skill_candidates VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'draft', NULL, ?, ?)",
                (candidate_id, principal.tenant_id, principal.role, name, version, task_id,
                 json.dumps(triggers, ensure_ascii=False), content.strip(), now, now),
            )
        return {"id": candidate_id, "name": name, "version": version, "status": "draft", "source_task_id": task_id}

    def run_regression(self, principal: Principal, candidate_id: str, evaluator: Callable[[dict], dict]) -> dict:
        with self.storage.connection() as conn:
            row = conn.execute(
                "SELECT * FROM skill_candidates WHERE id = ? AND tenant_id = ? AND role = ?",
                (candidate_id, principal.tenant_id, principal.role),
            ).fetchone()
        if row is None:
            raise Rejected("not_found")
        if row["status"] != "draft":
            raise Rejected("invalid_transition")
        report = evaluator(dict(row))
        passed = bool(report.get("passed"))
        new_status = "regressed" if passed else "draft"
        now = datetime.now(UTC).isoformat()
        with self.storage.connection(write=True) as conn:
            conn.execute(
                "UPDATE skill_candidates SET status = ?, regression_report_json = ?, updated_at = ? WHERE id = ?",
                (new_status, json.dumps(report, ensure_ascii=False), now, candidate_id),
            )
        return {"id": candidate_id, "status": new_status, "regression": report}

    def decide(self, principal: Principal, candidate_id: str, *, approve: bool) -> dict:
        now = datetime.now(UTC).isoformat()
        with self.storage.connection(write=True) as conn:
            row = conn.execute(
                "SELECT * FROM skill_candidates WHERE id = ? AND tenant_id = ? AND role = ?",
                (candidate_id, principal.tenant_id, principal.role),
            ).fetchone()
            if row is None:
                raise Rejected("not_found")
            if approve:
                if row["status"] != "regressed":
                    raise Rejected("regression_required")
                conn.execute(
                    "UPDATE skill_candidates SET status = 'revoked', updated_at = ? "
                    "WHERE tenant_id = ? AND role = ? AND name = ? AND status = 'active'",
                    (now, principal.tenant_id, principal.role, row["name"]),
                )
                conn.execute(
                    "UPDATE skill_candidates SET status = 'active', updated_at = ? WHERE id = ?",
                    (now, candidate_id),
                )
                return {"id": candidate_id, "name": row["name"], "version": row["version"], "status": "active"}
            conn.execute(
                "UPDATE skill_candidates SET status = 'rejected', updated_at = ? WHERE id = ?",
                (now, candidate_id),
            )
            return {"id": candidate_id, "name": row["name"], "version": row["version"], "status": "rejected"}

    def revoke(self, principal: Principal, candidate_id: str) -> dict:
        now = datetime.now(UTC).isoformat()
        with self.storage.connection(write=True) as conn:
            changed = conn.execute(
                "UPDATE skill_candidates SET status = 'revoked', updated_at = ? "
                "WHERE id = ? AND tenant_id = ? AND role = ? AND status = 'active'",
                (now, candidate_id, principal.tenant_id, principal.role),
            )
            if changed.rowcount != 1:
                raise Rejected("not_found")
        return {"id": candidate_id, "status": "revoked"}

    def active_for(self, principal: Principal) -> list[dict]:
        with self.storage.connection() as conn:
            rows = conn.execute(
                "SELECT id, name, version, triggers_json, content, source_task_id FROM skill_candidates "
                "WHERE tenant_id = ? AND role = ? AND status = 'active' ORDER BY name",
                (principal.tenant_id, principal.role),
            ).fetchall()
        return [
            {"id": r["id"], "name": r["name"], "version": r["version"],
             "triggers": json.loads(r["triggers_json"]), "content": r["content"],
             "source_task_id": r["source_task_id"]}
            for r in rows
        ]
