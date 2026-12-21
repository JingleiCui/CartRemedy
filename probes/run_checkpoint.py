"""Per-case checkpoint and resume helper for existing acceptance probes."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import time


def resolve_run_dir(default: Path, argv_path: str | None = None) -> Path:
    if argv_path:
        return Path(argv_path)
    run_id = os.environ.get("CARTREMEDY_RUN_ID") or f"{int(time.time())}"
    return default.parent / f"{default.name}-{run_id}"


def selected_cases(default: list[str]) -> list[str]:
    raw = os.environ.get("CARTREMEDY_PROBE_CASES", "").strip()
    if not raw:
        return list(default)
    wanted = [item.strip() for item in raw.split(",") if item.strip()]
    unknown = [item for item in wanted if item not in default]
    if unknown:
        raise SystemExit(f"unknown probe cases: {unknown}")
    return wanted


def dry_run_requested() -> bool:
    return os.environ.get("CARTREMEDY_PROBE_DRY_RUN", "") == "1"


def next_case_action(store: "CaseCheckpointStore", case_id: str) -> str:
    if not store.manifest_path.exists():
        store.plan()
    status = store.resume_plan()[case_id]
    if status == "planned":
        store.mark_started(case_id)
        return "run"
    if status == "started":
        return "reconcile"
    if status == "terminal":
        return "skip"
    raise RuntimeError(f"unknown_case_status:{status}")


def fingerprint_digest(fingerprint: dict) -> str:
    payload = json.dumps(fingerprint, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def duplicate_chunk_digest_conflict(rows: list[dict], *, registered_ids: set[str]) -> dict | None:
    by_digest: dict[str, list[str]] = {}
    for row in rows:
        digest = row.get("digest")
        doc_id = row.get("doc_id")
        if not digest or not doc_id:
            continue
        by_digest.setdefault(digest, [])
        if doc_id not in by_digest[digest]:
            by_digest[digest].append(doc_id)
    for digest, doc_ids in by_digest.items():
        registered = [doc_id for doc_id in doc_ids if doc_id in registered_ids]
        aliases = [doc_id for doc_id in doc_ids if doc_id not in registered_ids]
        if registered and aliases:
            return {"digest": digest, "doc_ids": sorted(doc_ids)}
    return None


class CaseCheckpointStore:
    def __init__(self, run_dir: Path, *, run_id: str, fingerprint: dict, cases: list[str]):
        self.run_dir = Path(run_dir)
        self.run_id = run_id
        self.fingerprint = dict(fingerprint)
        self.cases = list(cases)
        self.manifest_path = self.run_dir / "manifest.json"
        self.events_path = self.run_dir / "cases.jsonl"

    def plan(self) -> dict:
        self.run_dir.mkdir(parents=True, exist_ok=True)
        recorded = {
            "run_id": self.run_id,
            "fingerprint": self.fingerprint,
            "fingerprint_sha256": fingerprint_digest(self.fingerprint),
            "cases": self.cases,
        }
        if self.manifest_path.exists():
            existing = json.loads(self.manifest_path.read_text(encoding="utf-8"))
            if existing.get("run_id") != self.run_id or existing.get("fingerprint") != self.fingerprint:
                raise RuntimeError("fingerprint_mismatch")
            if existing.get("cases") != self.cases:
                raise RuntimeError("fingerprint_mismatch")
            return existing
        if self.events_path.exists() or any(self.run_dir.iterdir()):
            leftover = [path.name for path in self.run_dir.iterdir() if path.name != "manifest.json"]
            if leftover:
                raise RuntimeError("run_directory_conflict")
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
        fd = os.open(self.manifest_path, flags, 0o644)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(recorded, handle, indent=2, ensure_ascii=False)
            handle.write("\n")
        for case_id in self.cases:
            self._append({"case_id": case_id, "status": "planned"})
        return recorded

    def resume_plan(self) -> dict[str, str]:
        if not self.manifest_path.exists():
            raise RuntimeError("missing_manifest")
        existing = json.loads(self.manifest_path.read_text(encoding="utf-8"))
        if existing.get("run_id") != self.run_id or existing.get("fingerprint") != self.fingerprint:
            raise RuntimeError("fingerprint_mismatch")
        status = {case_id: "planned" for case_id in self.cases}
        if self.events_path.exists():
            for line in self.events_path.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                event = json.loads(line)
                case_id = event["case_id"]
                if case_id in status:
                    status[case_id] = event["status"]
        return status

    def next_unstarted(self) -> list[str]:
        return [case_id for case_id, status in self.resume_plan().items() if status == "planned"]

    def mark_started(self, case_id: str) -> None:
        status = self.resume_plan()[case_id]
        if status == "started":
            raise RuntimeError("started_without_terminal")
        if status == "terminal":
            raise RuntimeError("already_terminal")
        if status != "planned":
            raise RuntimeError(f"cannot_start:{status}")
        self._append({"case_id": case_id, "status": "started"})

    def mark_terminal(self, case_id: str, payload: dict) -> None:
        status = self.resume_plan()[case_id]
        if status == "terminal":
            raise RuntimeError("already_terminal")
        if status != "started":
            raise RuntimeError("terminal_without_start")
        record = {"case_id": case_id, "status": "terminal", **payload}
        self._append(record)

    def dry_run(self) -> dict:
        status = self.resume_plan() if self.manifest_path.exists() else {case_id: "planned" for case_id in self.cases}
        return {
            "run_id": self.run_id,
            "cases": status,
            "unstarted": [case_id for case_id, value in status.items() if value == "planned"],
            "started_without_terminal": [case_id for case_id, value in status.items() if value == "started"],
            "terminal": [case_id for case_id, value in status.items() if value == "terminal"],
        }

    def _append(self, event: dict) -> None:
        with self.events_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(event, ensure_ascii=False) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
