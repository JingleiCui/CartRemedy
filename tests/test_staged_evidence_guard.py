"""Tests use only disposable Git repositories and synthetic markers."""
from pathlib import Path
import subprocess
import sys

import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
GUARD = ROOT / "scripts" / "check-staged-evidence.py"
IGNORE = ROOT / ".gitignore"


def git(repo: Path, *args: str):
    return subprocess.run(["git", "-C", str(repo), *args], text=True, capture_output=True, check=True)


def add(repo: Path, path: str, content: str | bytes, *, force=False):
    p = repo / path
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(content if isinstance(content, bytes) else content.encode())
    git(repo, "add", *(["-f"] if force else []), "--", path)
    return p


def check(repo):
    return subprocess.run([sys.executable, str(GUARD)], cwd=repo, text=True, capture_output=True)


class TestStagedEvidenceGuard(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name)
        git(self.repo, "init", "-q")
        (self.repo / ".gitignore").write_bytes(IGNORE.read_bytes())

    def test_curated_evidence_and_source_allowed(self):
        add(self.repo, "docs/evidence/T29/run/public.jsonl", '{"case_id":"S1","pass":true}\n')
        add(self.repo, "docs/evidence/T30/run/pytest.log", "249 passed, 1 skipped\n")
        add(self.repo, "uv.lock", "version = 1\n")
        add(self.repo, ".env.example", "DATABASE_URL=\n")
        result = check(self.repo)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("evidence text scanned=2", result.stdout)

    def test_force_staged_runtime_rejected(self):
        for path in (".cache/cartremedy/evidence/RT-04/raw.json", "apps/storefront/.next/server.js", ".env", "model.gguf", "state.sqlite3"):
            with self.subTest(path=path):
                add(self.repo, path, "synthetic", force=True)
                result = check(self.repo)
                self.assertEqual(result.returncode, 1)
                self.assertIn("ignored_artifact_staged", result.stdout)

    def test_secret_and_host_metadata_flag_without_value(self):
        cases = [
            ("postgresql+psycopg://fixture:synthetic-password@127.0.0.1:55432/test", "url_userinfo", "synthetic-password"),
            ("/Users/synthetic-person/project/run.log", "home_path", "synthetic-person"),
            ('{"high_memory_processes_ps_rss":[]}', "full_host_inventory", "high_memory_processes_ps_rss"),
            ("Authorization: Bearer synthetic_bearer_token_012345678901234", "bearer_token", "synthetic_bearer_token_012345678901234"),
            ('{"password":"synthetic-value"}', "credential_field", "synthetic-value"),
        ]
        for body, category, marker in cases:
            with self.subTest(category=category):
                p = add(self.repo, "docs/evidence/T30/run/detail.json", body)
                # Editing only the worktree must not hide the already staged finding.
                p.write_text('{"pass":true}')
                result = check(self.repo)
                self.assertEqual(result.returncode, 1)
                self.assertIn(category, result.stdout)
                self.assertNotIn(marker, result.stdout + result.stderr)

    def test_image_requires_manual_review(self):
        add(self.repo, "docs/evidence/T28/run/screenshot.png", b"fake-image-fixture")
        result = check(self.repo)
        self.assertEqual(result.returncode, 0)
        self.assertIn("MANUAL REVIEW", result.stdout)

    def test_large_file_fails_closed(self):
        add(self.repo, "docs/evidence/T29/run/oversize.json", b"0" * (5 * 1024 * 1024 + 1))
        result = check(self.repo)
        self.assertEqual(result.returncode, 1)
        self.assertIn("evidence_over_5_mib", result.stdout)

    def test_deleted_evidence_not_scanned(self):
        add(self.repo, "docs/evidence/T30/run/public.log", "synthetic old output")
        git(self.repo, "-c", "user.name=Test Fixture", "-c", "user.email=test@example.invalid", "commit", "-qm", "fixture only")
        git(self.repo, "rm", "--", "docs/evidence/T30/run/public.log")
        result = check(self.repo)
        self.assertEqual(result.returncode, 0)
        self.assertIn("nothing checked", result.stdout)


if __name__ == "__main__":
    unittest.main()
