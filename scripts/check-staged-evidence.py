#!/usr/bin/env python3
"""Read-only staged-file hygiene check. Never print matching credential text.

Usage: python3 scripts/check-staged-evidence.py
This is a bounded heuristic check, not a full secret scanner or image reviewer.
"""
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

MAX_EVIDENCE_BYTES = 5 * 1024 * 1024
EVIDENCE = "docs/evidence/"
TEXT_EXTENSIONS = {".md", ".json", ".jsonl", ".log", ".txt", ".csv", ".yaml", ".yml", ".xml", ".html", ".svg", ".toml", ".tsv"}
PATTERNS = {
    "url_userinfo": re.compile(r"(?i)\b(?:postgres(?:ql)?(?:\+[\w]+)?|redis|mysql|https?)://[^\s\"'<>/@:]+:[^\s\"'<>@]+@"),
    "home_path": re.compile(r"(?i)(?:/Users/[^/\s\"']+|/home/[^/\s\"']+|[A-Z]:\\Users\\[^\\\s\"']+)"),
    "bearer_token": re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{24,}"),
    "token_or_private_key": re.compile(r"(?:\bsk-[A-Za-z0-9_-]{20,}|\bgh[pousr]_[A-Za-z0-9]{20,}|-----BEGIN [A-Z ]*PRIVATE KEY-----)"),
    "full_host_inventory": re.compile(r'"(?:high_memory_processes_ps_rss|ollama_processes|mlx_processes|cartremedy_api_worker|ollama_api_tags)"\s*:'),
}
CREDENTIAL_FIELD = re.compile(r'(?i)"(?:password|api[_-]?key|secret|access[_-]?token|refresh[_-]?token)"\s*:\s*"([^"]+)"')
SAFE_PLACEHOLDER = {"redacted", "[redacted]", "<redacted>", "***", "[removed]"}


def git(root: Path, *args: str, data: bytes | None = None, allowed: tuple[int, ...] = (0,)) -> subprocess.CompletedProcess[bytes]:
    result = subprocess.run(["git", "-C", str(root), *args], input=data, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)
    if result.returncode not in allowed:
        # Never echo arbitrary Git stderr (paths/config may carry secrets).
        raise RuntimeError(f"git operation {args[0]} failed (exit {result.returncode})")
    return result


def paths_from_nul(raw: bytes) -> list[str]:
    return [x.decode("utf-8", errors="surrogateescape") for x in raw.split(b"\0") if x]


def text_findings(body: str) -> set[str]:
    # JSON can escape slash separators; inspect the equivalent slash spelling.
    normalized = body.replace(r"\/", "/")
    problems = {kind for kind, pattern in PATTERNS.items() if pattern.search(normalized)}
    if any(match.group(1).strip().lower() not in SAFE_PLACEHOLDER for match in CREDENTIAL_FIELD.finditer(normalized)):
        problems.add("credential_field")
    return problems


def main() -> int:
    root = Path(git(Path.cwd(), "rev-parse", "--show-toplevel").stdout.decode().strip())
    # Only index contents, not the working tree; deletions are not publications.
    raw = git(root, "diff", "--cached", "--name-only", "--diff-filter=ACMR", "-z").stdout
    paths = paths_from_nul(raw)
    if not paths:
        print("No staged added/copied/modified/renamed files; nothing checked.")
        return 0
    ignored = set(paths_from_nul(git(root, "check-ignore", "--no-index", "--stdin", "-z", data=raw, allowed=(0, 1)).stdout))
    errors: list[tuple[str, str]] = [(path, "ignored_artifact_staged") for path in sorted(ignored)]
    manual: list[str] = []
    scanned = 0
    for path in paths:
        if path in ignored or not path.startswith(EVIDENCE):
            continue
        # Check the exact staged blob (worktree edits cannot clear a finding).
        staged = ":" + path
        size = int(git(root, "cat-file", "-s", staged).stdout)
        if size > MAX_EVIDENCE_BYTES:
            errors.append((path, "evidence_over_5_mib_review_required"))
            continue
        ext = Path(path).suffix.lower()
        if ext not in TEXT_EXTENSIONS:
            manual.append(path)
            continue
        blob = git(root, "cat-file", "blob", staged).stdout
        try:
            body = blob.decode("utf-8")
        except UnicodeDecodeError:
            errors.append((path, "declared_text_is_not_utf8_review_required"))
            continue
        scanned += 1
        errors.extend((path, item) for item in sorted(text_findings(body)))
    # Report filenames and categories only, never matching content/values.
    for path, category in errors:
        print(f"BLOCK {category}: {path!r}")
    for path in manual:
        print(f"MANUAL REVIEW (binary or other): {path!r}")
    print(f"Staged paths={len(paths)}, evidence text scanned={scanned}, manual review={len(manual)}, findings={len(errors)}.")
    if manual:
        print("Inspect screenshots and other non-text artifacts before committing.")
    if errors:
        print("Remove or redact findings, preserve raw evidence privately, restage, and rerun.")
        return 1
    print("Targeted staged hygiene checks passed; not a guarantee that all secrets or images are safe.")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (RuntimeError, OSError, UnicodeError, ValueError) as exc:
        # Fail closed without printing raw subprocess output.
        print(f"Staged evidence check could not complete: {type(exc).__name__}", file=sys.stderr)
        raise SystemExit(2)
