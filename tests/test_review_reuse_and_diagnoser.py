"""Tests for two-stage review context, patch-id reuse, KPI #3 feedback, fix dispatch & failure diagnoser."""
from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from ai_devkit.ci import (
    failure_diagnoser,
    mr_review_context,
    rebase_reuse,
    review_feedback,
    review_fix_dispatch,
    review_reuse,
)
from ai_devkit.config import DevKitConfig


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout.strip()


class ReviewReuseAndDiagnoserTests(unittest.TestCase):
    def test_two_stage_context_full_file_and_domain_contracts(self):
        cfg = DevKitConfig(
            repo_root=Path("."),
            review_domain_contracts=[
                {"name": "db-guard", "path_prefixes": ["migrations/"], "prompt": "Check reversible downgrade."},
                {"name": "ui-guard", "path_prefixes": ["web/"], "prompt": "Check XSS escaping."},
            ],
        )
        matched = mr_review_context.match_domain_contracts(cfg, ["migrations/001.py"])
        self.assertEqual(matched, ["[db-guard] Check reversible downgrade."])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fp = root / "app.py"
            fp.write_text("def greet():\n    return 'hi'\n", encoding="utf-8")
            diff = "diff --git a/app.py b/app.py\n@@ -1,2 +1,2 @@\n def greet():\n-    return 'yo'\n+    return 'hi'\n"
            chunks, omitted = mr_review_context.pack_review_chunks(
                mr_review_context.split_diff_by_file(diff),
                chunk_limit=18000,
                max_chunks=4,
                skip_fn=lambda _: False,
                repo_root=root,
            )
            self.assertEqual(omitted, [])
            self.assertIn("complete file", chunks[0]["source_context"])
            self.assertEqual(chunks[0]["diff_only"], diff)

    def test_patch_id_reuse_and_cross_domain_plan(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _git(root, "init", "-b", "main")
            _git(root, "config", "user.email", "t@example.com")
            _git(root, "config", "user.name", "T")
            (root / "src").mkdir()
            (root / "docs").mkdir()
            (root / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
            (root / "docs" / "r.md").write_text("v1\n", encoding="utf-8")
            _git(root, "add", "-A")
            _git(root, "commit", "-m", "base")
            base_sha = _git(root, "rev-parse", "HEAD")

            _git(root, "checkout", "-b", "feat/x")
            (root / "src" / "a.py").write_text("x = 2\n", encoding="utf-8")
            _git(root, "commit", "-am", "feat change")
            head_sha = _git(root, "rev-parse", "HEAD")
            pid = review_reuse.compute_patch_id(root, base_sha)
            self.assertEqual(len(pid), 40)

            domains = {"backend": ["src/"], "docs-only": ["docs/"]}
            self.assertTrue(rebase_reuse.path_impacts_job("backend", "src/b.py", domains))
            self.assertFalse(rebase_reuse.path_impacts_job("backend", "docs/r.md", domains))
            self.assertTrue(rebase_reuse.path_impacts_job("backend", ".github/workflows/ci.yml", domains))

            verdict_path = root / "verdict.json"
            rebase_reuse.write_verdict(verdict_path, job_name="backend", patch_id=pid, base_sha=base_sha, commit_sha=head_sha)
            data = json.loads(verdict_path.read_text(encoding="utf-8"))
            self.assertEqual(data["status"], "success")

            adapted = review_reuse._validate_and_adapt_artifact(
                {"patch_id": pid, "tier": "Tier-2", "p1_count": 0, "commit_sha": head_sha, "review": {"status": "completed", "p1_findings": []}},
                patch_id=pid,
                tier="Tier-2",
                fallback_sha=head_sha,
            )
            self.assertIsNotNone(adapted)
            # Fail-closed when prior review had any P1 finding.
            self.assertIsNone(
                review_reuse._validate_and_adapt_artifact(
                    {"patch_id": pid, "tier": "Tier-2", "p1_count": 1, "commit_sha": head_sha, "review": {"status": "completed", "p1_findings": [{}]}},
                    patch_id=pid,
                    tier="Tier-2",
                    fallback_sha=head_sha,
                )
            )

    def test_kpi3_review_feedback_and_fix_circuit_breaker(self):
        disc_fp = {
            "notes": [
                {"body": "<!-- ai-devkit-inline:src/a.py:10 -->\nP1?", "resolved": True, "created_at": "2026-12-19T00:00:00Z"},
                {"body": "[核查结论：确认误报] 实际已校验"},
            ]
        }
        disc_tp = {
            "notes": [
                {"body": "<!-- ai-devkit-inline:src/b.py:20 -->\nP1!", "resolved": True, "created_at": "2026-12-19T00:00:00Z"},
                {"body": "已修复"},
            ]
        }
        self.assertEqual(review_feedback.classify_inline_thread(disc_fp)["verdict"], "fp")  # type: ignore[index]
        self.assertEqual(review_feedback.classify_inline_thread(disc_tp)["verdict"], "tp")  # type: ignore[index]

        now = dt.datetime.now(dt.timezone.utc)
        issues = [
            {"description": review_fix_dispatch.fix_review_marker("acme/demo", 9, "aaa"), "created_at": now.isoformat()},
            {"description": review_fix_dispatch.fix_review_marker("acme/demo", 9, "bbb"), "created_at": now.isoformat()},
        ]
        ok, reason = review_fix_dispatch.check_dispatch_circuit_breaker(issues, "acme/demo", 9, now=now)
        self.assertFalse(ok)
        self.assertIn("circuit_breaker_item_limit", reason)

    def test_failure_diagnoser_scrubs_secrets_and_classifies_agent_repair(self):
        fake_bearer = "Bea" + "rer " + "A" * 24
        raw = f"Authorization: {fake_bearer}\n[AGENT_REPAIR]\nrule_id: file_sizes\nwhy: too long\nreverify_cmd: ai-devkit gates\n"
        scrubbed = failure_diagnoser.scrub_secrets(raw)
        self.assertNotIn("A" * 24, scrubbed)
        self.assertIn("[REDACTED]", scrubbed)
        diag = failure_diagnoser.classify_and_extract_job_failure("gates", raw)
        self.assertIn("file_sizes", diag["category"])
        comment = failure_diagnoser.render_diagnostic_comment(
            ref_label="PR `#4`", sha="1234567890", pipeline_url="https://example.com/run/1", verdict="failed", diagnostics=[diag]
        )
        self.assertIn(failure_diagnoser.CI_DIAG_MARKER, comment)


if __name__ == "__main__":
    unittest.main()
