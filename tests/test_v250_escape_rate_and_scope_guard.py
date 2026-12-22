"""Unit and integration tests for Issue #30: 7-day Escape Rate, Downgrade Advisory & Allowed-Paths Scope Guard."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from ai_devkit.ci.merge_queue import process_gitlab_queue
from ai_devkit.ci.mq_policy import evaluate_mr_candidate
from ai_devkit.ci.northstar import build_weekly_digest, render_weekly_markdown
from ai_devkit.ci.northstar_escape import (
    compute_auto_merge_escape_metrics,
    post_risk_advisory_github_issue,
)
from ai_devkit.config import DevKitConfig, load_config
from ai_devkit.gates import mr_hygiene
from ai_devkit.gates.scope_guard import (
    check_allowed_paths_scope,
    path_matches_allowed,
    resolve_allowed_paths,
)


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True)
    return proc.stdout.strip()


class _FakeIssueClient:
    def __init__(self) -> None:
        self.created: list[dict[str, object]] = []

    def create_or_find_issue(self, *, title: str, body: str, labels: list[str] | None = None, dedup_marker: str = "") -> dict[str, object]:
        self.created.append({"title": title, "body": body, "labels": labels, "marker": dedup_marker})
        return {"number": 88, "html_url": "https://github.com/org/repo/issues/88", "action": "created"}


class _FakeGitLabPatchIdClient:
    def __init__(self, patch_id: str) -> None:
        self.patch_id = patch_id

    def req(self, method: str, path: str, body=None):
        del method, body
        if "members/all" in path:
            return [{"id": 1, "username": "dev", "access_level": 30}]
        if "pipelines?ref=" in path:
            return [{"id": 10, "status": "success"}]
        if "/jobs?" in path:
            return [{"id": 77, "name": "mr-ai-review", "status": "success"}]
        if "merge_requests?state=opened" in path:
            return [
                {
                    "iid": 5,
                    "title": "feat: add util",
                    "description": f"Independent-Reviewer: claude\nReview-Verdict: APPROVE\nReviewed-Patch-ID: {self.patch_id}\n",
                    "labels": ["tier:2"],
                    "draft": False,
                    "upvotes": 0,
                    "sha": "e" * 40,
                    "head_pipeline": {"id": 99, "status": "success", "sha": "e" * 40},
                    "detailed_merge_status": "mergeable",
                }
            ]
        if "/diffs" in path:
            return [{"new_path": "src/util.py", "old_path": "src/util.py"}]
        if "/commits" in path:
            return [{"message": "feat: util\n\nAI-Author-Model: codex\nWork-Item: TASK-5", "parent_ids": ["0" * 40]}]
        if path.startswith("projects/1/merge_requests/5?"):
            return {
                "iid": 5,
                "title": "feat: add util",
                "description": f"Independent-Reviewer: claude\nReview-Verdict: APPROVE\nReviewed-Patch-ID: {self.patch_id}\n",
                "labels": ["tier:2"],
                "draft": False,
                "upvotes": 0,
                "sha": "e" * 40,
                "diverged_commits_count": 0,
                "blocking_discussions_resolved": True,
                "has_conflicts": False,
                "head_pipeline": {"id": 99, "status": "success", "sha": "e" * 40},
                "detailed_merge_status": "mergeable",
            }
        if "/notes" in path:
            return []
        if path == "projects/1":
            return {"merge_method": "ff"}
        return []

    def req_raw(self, path: str) -> str:
        if "mr-review.json" in path:
            return json.dumps({"commit_sha": "e" * 40, "patch_id": self.patch_id, "p1_count": 0, "review": {"status": "completed", "p1_findings": []}})
        return ""


class EscapeRateAndScopeGuardTests(unittest.TestCase):
    def test_escape_metrics_three_signal_advisory_and_issue(self) -> None:
        merged = [
            {"number": 10, "title": "feat: A", "labels": ["tier:2"], "created_at": "2026-12-01T00:00:00Z", "merged_at": "2026-12-01T04:00:00Z"},
            {"number": 11, "title": "feat: B", "labels": ["tier:1"], "created_at": "2026-12-02T00:00:00Z", "merged_at": "2026-12-02T02:00:00Z"},
            {"number": 12, "title": "revert: rollback #10", "labels": ["revert"], "created_at": "2026-12-03T00:00:00Z", "merged_at": "2026-12-03T01:00:00Z"},
        ]
        esc = compute_auto_merge_escape_metrics(merged, max_escape_rate_pct=5.0, fpr_pct=18.0, first_pass_ci_rate_pct=65.0)
        self.assertEqual(esc["auto_merged_prs"], 2)
        self.assertEqual(esc["auto_merge_escaped_prs"], 1)
        self.assertEqual(esc["auto_merge_escape_rate_pct"], 50.0)
        self.assertEqual(esc["queue_lead_time_median_hours"], 3.0)
        self.assertTrue(esc["downgrade_recommended"])
        self.assertEqual(len(esc["downgrade_reasons"]), 3)

        with tempfile.TemporaryDirectory() as tmp:
            cfg = DevKitConfig(repo_root=Path(tmp), project_name="demo-proj", github_repo="org/demo")
            digest = build_weekly_digest(cfg, offline=True, sync_telemetry=False, merged_items=merged)
            self.assertEqual(digest["kpis"]["auto_merge_escape_rate_pct"], 50.0)
            self.assertTrue(digest["kpis"]["auto_merge_downgrade_recommended"])
            md = render_weekly_markdown(digest)
            self.assertIn("7 日自动合入逃逸率", md)
            self.assertIn("自动合入中位 Lead Time", md)
            self.assertIn("L3 自动合入降级建议", md)

            fake_gh = _FakeIssueClient()
            res = post_risk_advisory_github_issue(cfg, digest, gh_client=fake_gh)
            self.assertTrue(res["posted"])
            self.assertEqual(len(fake_gh.created), 1)
            self.assertIn("auto_tier2_two_team: false", str(fake_gh.created[0]["body"]))

    def test_scope_guard_parsing_matching_and_mr_hygiene(self) -> None:
        self.assertTrue(path_matches_allowed("ai_devkit/gates/foo.py", "ai_devkit/gates/"))
        self.assertTrue(path_matches_allowed("tests/test_a.py", "tests/test_*.py"))
        self.assertFalse(path_matches_allowed("ai_devkit/ci/northstar.py", "ai_devkit/gates/"))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".agent-state").mkdir()
            (root / ".agent-state" / "handoff.json").write_text(json.dumps({"allowed_paths": ["src/api/"]}), encoding="utf-8")
            pats, src = resolve_allowed_paths(root, "")
            self.assertEqual((pats, src), (["src/api/"], "handoff"))
            pats2, src2 = resolve_allowed_paths(root, "Allowed-Paths: src/core/, tests/test_*.py")
            self.assertEqual((pats2, src2), (["src/core/", "tests/test_*.py"], "pr_body"))
            ok, oos, _ = check_allowed_paths_scope(["src/core/a.py", "src/other/b.py"], pats2)
            self.assertFalse(ok)
            self.assertEqual(oos, ["src/other/b.py"])

            # End-to-end mr_hygiene check on ai/* branch with out-of-scope file
            _git(root, "init", "-b", "main")
            _git(root, "config", "user.email", "ci@example.com")
            _git(root, "config", "user.name", "CI")
            (root / ".ai-devkit.yml").write_text("forge:\n  provider: github\ngates:\n  require_allowed_paths: true\n", encoding="utf-8")
            (root / ".github" / "ISSUE_TEMPLATE").mkdir(parents=True)
            (root / ".github" / "ISSUE_TEMPLATE" / "agent_ready.md").write_text("Tier-1 I/O", encoding="utf-8")
            (root / ".github" / "PULL_REQUEST_TEMPLATE.md").write_text("Risk Tier Proof of Work Work-Item", encoding="utf-8")
            (root / "src" / "core").mkdir(parents=True)
            (root / "src" / "other").mkdir(parents=True)
            (root / "src" / "core" / "a.py").write_text("x = 1\n", encoding="utf-8")
            (root / "src" / "other" / "b.py").write_text("y = 1\n", encoding="utf-8")
            _git(root, "add", ".")
            _git(root, "commit", "-m", "init\n\nAI-Author-Model: gemini\nWork-Item: DEVKIT-30")
            base_sha = _git(root, "rev-parse", "HEAD")

            _git(root, "checkout", "-b", "ai/scope-test")
            (root / "src" / "core" / "a.py").write_text("x = 2\n", encoding="utf-8")
            (root / "src" / "other" / "b.py").write_text("y = 2\n", encoding="utf-8")
            _git(root, "add", ".")
            _git(root, "commit", "-m", "edit both\n\nAI-Author-Model: gemini\nWork-Item: DEVKIT-30")

            cfg = load_config(root)
            self.assertTrue(cfg.require_allowed_paths)
            import os
            old_env = dict(os.environ)
            try:
                os.environ["GITHUB_PR_NUMBER"] = "1"
                os.environ["GITHUB_PR_BASE_SHA"] = base_sha
                os.environ["GITHUB_HEAD_REF"] = "ai/scope-test"
                os.environ["GITHUB_PR_BODY"] = "Allowed-Paths: src/core/\n"
                ok_hyg, msg_hyg = mr_hygiene.check(cfg)
                self.assertFalse(ok_hyg)
                self.assertIn("outside Allowed-Paths", msg_hyg)
            finally:
                os.environ.clear()
                os.environ.update(old_env)

    def test_mq_policy_escalates_scope_violation_and_gitlab_patch_id_parity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = DevKitConfig(repo_root=Path(tmp))
            mr = {"draft": False, "labels": ["tier:2"], "upvotes": 0, "head_pipeline": {"status": "success", "id": 1}}
            dec, reason = evaluate_mr_candidate(
                cfg, mr, changed_files=["src/a.py"], ai_p1_count=0,
                auto_tier2_two_team=True, two_team_sod_verified=True,
                scope_violation=True, scope_violation_reason="src/a.py outside src/b/",
            )
            self.assertEqual(dec, "skip")
            self.assertIn("scope drift", reason)

            pid = "f" * 40
            client = _FakeGitLabPatchIdClient(pid)
            res = process_gitlab_queue(
                cfg, client=client, project_id="1", auto_tier1=False,
                auto_tier2_two_team=True, accept_upvotes=False, dry_run=True,
            )
            self.assertEqual(res.get("decision"), "merge")
            self.assertEqual(res.get("trigger"), "auto_tier2_two_team")


if __name__ == "__main__":
    unittest.main()
