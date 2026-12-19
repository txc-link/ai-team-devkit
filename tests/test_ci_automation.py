"""Tests for GitLab CI automation: heterogeneous MR review, Multica notify, Merge Queue, Autofix, GC, Northstar & Blueprint."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from ai_devkit.blueprint import load_handoff, run_blueprint, slugify_branch
from ai_devkit.ci import autofix, entropy_gc, merge_queue, mr_review, multica_notify, northstar
from ai_devkit.config import DevKitConfig, load_config
from ai_devkit.scaffold import init_repository


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True)


class CiAutomationTests(unittest.TestCase):
    def setUp(self):
        self.cfg = DevKitConfig(
            repo_root=Path("."),
            project_name="demo",
            gitlab_project_id="88",
            work_item_prefix="DEMO",
        )

    def test_heterogeneous_reviewer_never_matches_author_family(self):
        self.assertEqual(
            mr_review.select_heterogeneous_model("codex", primary_model="gpt-4.1", secondary_model="claude-sonnet-4"),
            "claude-sonnet-4",
        )
        self.assertEqual(
            mr_review.select_heterogeneous_model("claude", primary_model="claude-sonnet-4", secondary_model="gpt-4.1"),
            "gpt-4.1",
        )
        self.assertEqual(
            mr_review.select_heterogeneous_model("gemini", primary_model="gpt-4.1", secondary_model="claude-sonnet-4"),
            "gpt-4.1",
        )

    def test_mr_review_tier_classification_chunking_and_cockpit_markdown(self):
        self.assertEqual(mr_review.classify_tier(self.cfg, ["docs/guide.md", "tests/test_a.py"]), "Tier-1")
        self.assertEqual(mr_review.classify_tier(self.cfg, ["src/service.py"]), "Tier-2")
        self.assertEqual(mr_review.classify_tier(self.cfg, ["migrations/0001.py"]), "Tier-3")

        md = mr_review.render_review_cockpit(
            self.cfg,
            tier="Tier-3",
            work_item="DEMO-5",
            author_model="gemini",
            reviewer_model="gpt-4.1",
            logic=[{"path": "migrations/0001.py", "added": 40, "deleted": 0}],
            mechanical=[],
            area_counts={"migrations": 1},
            p1_findings=[],
            tier3_questions=["Is downgrade tested?"],
        )
        self.assertIn(self.cfg.review_marker, md)
        self.assertIn("**P1 Blockers** | **0**", md)
        self.assertIn("Is downgrade tested?", md)

        # Merge queue P1 parser reads the cockpit cleanly.
        self.assertEqual(merge_queue.parse_ai_review_p1_count(self.cfg, [{"body": md}]), 0)

    def test_tiered_merge_queue_safety_boundaries(self):
        base_mr = {
            "draft": False,
            "labels": [],
            "upvotes": 0,
            "blocking_discussions_resolved": True,
            "has_conflicts": False,
            "rebase_in_progress": False,
            "diverged_commits_count": 0,
            "head_pipeline": {"id": 10, "status": "success"},
            "description": "",
        }
        # Tier-1 auto-enqueues and merges when CI green & AI P1 == 0.
        dec1, _ = merge_queue.evaluate_mr_candidate(
            self.cfg, base_mr, changed_files=["docs/README.md"], ai_p1_count=0, auto_tier1=True
        )
        self.assertEqual(dec1, "merge")

        # Tier-2 skips without upvote or mq:ready, merges with upvote.
        dec2_skip, _ = merge_queue.evaluate_mr_candidate(
            self.cfg, base_mr, changed_files=["src/app.py"], ai_p1_count=0, auto_tier1=True
        )
        self.assertEqual(dec2_skip, "skip")
        dec2_ok, _ = merge_queue.evaluate_mr_candidate(
            self.cfg, {**base_mr, "upvotes": 1}, changed_files=["src/app.py"], ai_p1_count=0, auto_tier1=True
        )
        self.assertEqual(dec2_ok, "merge")

        # Tier-3 NEVER merges without explicit tier3:approved even with mq:ready + upvotes.
        dec3_block, _ = merge_queue.evaluate_mr_candidate(
            self.cfg,
            {**base_mr, "labels": ["mq:ready"], "upvotes": 2},
            changed_files=["migrations/0002.py"],
            ai_p1_count=0,
            auto_tier1=True,
        )
        self.assertEqual(dec3_block, "dequeue")

        dec3_ok, _ = merge_queue.evaluate_mr_candidate(
            self.cfg,
            {**base_mr, "labels": ["mq:ready", "tier3:approved"]},
            changed_files=["migrations/0002.py"],
            ai_p1_count=0,
            auto_tier1=True,
        )
        self.assertEqual(dec3_ok, "merge")

    def test_multica_notify_status_transitions_and_work_item_extraction(self):
        self.assertEqual(
            multica_notify.extract_work_item(["fix: x\n\nWork-Item: DEMO-12"], prefix="DEMO", ignore={"DEMO-1"}),
            "DEMO-12",
        )
        self.assertIsNone(
            multica_notify.extract_work_item(["fix: x\n\nWork-Item: DEMO-1"], prefix="DEMO", ignore={"DEMO-1"})
        )
        self.assertEqual(multica_notify.compute_board_status(is_default_branch_merge=False, is_draft=True, pipeline_status="success"), "in_progress")
        self.assertEqual(multica_notify.compute_board_status(is_default_branch_merge=False, is_draft=False, pipeline_status="success"), "in_review")
        self.assertEqual(multica_notify.compute_board_status(is_default_branch_merge=True, is_draft=False, pipeline_status="success"), "done")

        updated = multica_notify.upsert_ci_sync_block("Hello", "Status: green")
        updated2 = multica_notify.upsert_ci_sync_block(updated, "Status: merged")
        self.assertEqual(updated2.count(multica_notify.CI_SYNC_START), 1)
        self.assertIn("Status: merged", updated2)

    def test_autofix_forbids_write_token_and_extracts_diff(self):
        diff_text = "Here:\n```diff\ndiff --git a/x.py b/x.py\n--- a/x.py\n+++ b/x.py\n@@ -1 +1 @@\n-a\n+b\n```\n"
        self.assertTrue(autofix.extract_unified_diff(diff_text).startswith("diff --git a/x.py b/x.py"))
        with self.assertRaises(RuntimeError):
            autofix.generate_patch(
                self.cfg,
                patch_out=Path("fix.patch"),
                report_out=Path("rep.json"),
                env={"GITLAB_WRITE_TOKEN": "secret"},
            )

    def test_entropy_gc_northstar_and_blueprint_handoff_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _git(root, "init", "-b", "main")
            _git(root, "config", "user.email", "t@example.com")
            _git(root, "config", "user.name", "T")
            init_repository(root, project_name="demo")
            _git(root, "add", "-A")
            _git(root, "commit", "-m", "init\n\nAI-Author-Model: gemini\nWork-Item: DEMO-1")

            # Seed one baseline debt item to verify Entropy GC prioritization.
            (root / "tools" / "gates" / "baselines" / "py-undefined-symbols-baseline.json").write_text(
                json.dumps({"files": {"legacy.py": ["old_sym"]}}),
                encoding="utf-8",
            )
            cfg = load_config(root)
            plan = entropy_gc.plan_next_gc_item(cfg)
            self.assertTrue(plan["has_debt"])
            self.assertEqual(plan["selected"]["debt_class"], "py-undefined-symbols")

            digest = northstar.build_weekly_digest(cfg, days=7, env={})
            self.assertEqual(digest["kpis"]["remaining_debt_classes"], 1)
            self.assertIn("AI 工程效能北极星周报", northstar.render_weekly_markdown(digest))

            # Restore clean baseline & run blueprint end-to-end.
            _git(root, "checkout", "--", "tools/gates/baselines/py-undefined-symbols-baseline.json")
            self.assertEqual(slugify_branch("bugfix", "DEMO-9", "Fix Parser Bug"), "ai/demo-9-fix-parser-bug")
            clean_env = {
                k: v for k, v in os.environ.items() if not k.startswith(("GITHUB_", "GITLAB_", "CI_", "AI_DEVKIT_"))
            }
            with mock.patch.dict(os.environ, clean_env, clear=True):
                rc, state = run_blueprint(cfg, blueprint="bugfix", work_item="DEMO-9", goal="verify pipeline")
            self.assertEqual(rc, 0, state)
            self.assertEqual(state["status"], "verified")
            self.assertEqual(load_handoff(root)["work_item"], "DEMO-9")
            self.assertTrue(Path(state["pow_path"]).is_file())


if __name__ == "__main__":
    unittest.main()
