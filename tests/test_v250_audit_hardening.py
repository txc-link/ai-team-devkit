"""Regression tests for v2.5.0 post-merge audit hardening & CI concurrency optimization."""
from __future__ import annotations

import io
import json
from contextlib import redirect_stdout
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from ai_devkit.ci.github_merge_queue import process_github_queue
from ai_devkit.ci.mr_review_publish import submit_independent_bot_review
from ai_devkit.cli import main as cli_main
from ai_devkit.config import DevKitConfig
from ai_devkit.forge.github_app import (
    sign_review_attestation,
    verify_review_attestation,
)
from ai_devkit.gates.scope_guard import (
    check_allowed_paths_scope,
    evaluate_pr_scope_for_mq,
    is_overly_broad_pattern,
)
from ai_devkit.gates.test_integrity import (
    check_test_diff_integrity,
    count_non_test_net_code_deletions,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


class _FakeHmacReviewClient:
    def __init__(self) -> None:
        self.submitted: list[dict[str, object]] = []

    def submit_pr_review(self, number: int | str, *, event: str = "APPROVE", body: str = "", commit_id: str = "") -> dict[str, object]:
        self.submitted.append({"number": number, "event": event, "body": body, "commit_id": commit_id})
        return {"id": 123, "state": event}


class _FakeGhQueueClient:
    def __init__(self, pr_body: str, head_sha: str, reviews: list[dict[str, object]], files: list[str] | None = None) -> None:
        self.repo = "org/repo"
        self.pr_body = pr_body
        self.head_sha = head_sha
        self.reviews = reviews
        self.files = files or ["src/app.py"]
        self.reviews_fetched = False

    def list_pull_requests(self, **kwargs):
        return [
            {
                "number": 55,
                "title": "feat: change",
                "body": self.pr_body,
                "draft": False,
                "labels": [{"name": "tier:2"}],
                "user": {"id": 10, "login": "author-bot"},
                "head": {"sha": self.head_sha, "ref": "ai/feat-55"},
                "base": {"ref": "main"},
            }
        ]

    def get_pull_request(self, number):
        return self.list_pull_requests()[0]

    def list_pr_files(self, number):
        return list(self.files)

    def list_review_threads(self, number):
        return []

    def get_commit_check_status(self, ref, html_url=""):
        return {"id": 1, "status": "success"}

    def list_issue_events(self, number):
        return []

    def list_pr_reviews(self, number):
        self.reviews_fetched = True
        return list(self.reviews)

    def list_pr_reactions(self, number):
        return []

    def list_issue_comments(self, number):
        return []

    def list_pr_commits(self, number):
        return [{"commit": {"message": "feat: change\n\nAI-Author-Model: codex\nWork-Item: DEV-55"}, "parents": [{}]}]

    def compare_commits(self, target, head):
        return {"behind_by": 0}

    def get_collaborator_role(self, login, user=None):
        return {"username": login, "permission": "write", "access_level": 30, "bot": True}


class V250AuditHardeningTests(unittest.TestCase):
    def test_net_code_deletions_and_strict_skip_reason(self) -> None:
        edit_diff = "\n".join(
            [
                "diff --git a/src/svc.py b/src/svc.py",
                "--- a/src/svc.py",
                "+++ b/src/svc.py",
                "@@ -1,2 +1,2 @@",
                "-return 1",
                "+return 2",
                "diff --git a/tests/test_svc.py b/tests/test_svc.py",
                "--- a/tests/test_svc.py",
                "+++ b/tests/test_svc.py",
                "@@ -1,4 +1,1 @@",
                "-    self.assertEqual(f(), 1)",
                "-    self.assertEqual(g(), 2)",
                "+    pass",
            ]
        )
        self.assertEqual(count_non_test_net_code_deletions(edit_diff), 0)
        errs = check_test_diff_integrity(edit_diff, non_test_deleted_lines=count_non_test_net_code_deletions(edit_diff))
        self.assertTrue(any("net assertion drop of 2" in e for e in errs))

        # Bare ticket ref without explanatory reason must fail.
        bare_skip = "\n".join(
            [
                "diff --git a/tests/test_a.py b/tests/test_a.py",
                "--- a/tests/test_a.py",
                "+++ b/tests/test_a.py",
                "@@ -1,2 +1,3 @@",
                " # old context ref #42",
                "+@unittest.skip('#1')",
                " def test_x(): pass",
            ]
        )
        self.assertEqual(len(check_test_diff_integrity(bare_skip)), 1)

        # Context-only ticket ref must not excuse newly added skip.
        ctx_skip = "\n".join(
            [
                "diff --git a/tests/test_a.py b/tests/test_a.py",
                "--- a/tests/test_a.py",
                "+++ b/tests/test_a.py",
                "@@ -1,2 +1,3 @@",
                " # unrelated old bug #99 with explanation text",
                "+@unittest.skip('flaky')",
                " def test_x(): pass",
            ]
        )
        self.assertEqual(len(check_test_diff_integrity(ctx_skip)), 1)

    def test_hmac_patch_id_survives_rebase_and_mq_fetches_reviews(self) -> None:
        secret = "hmac-rebase-secret"
        old_sha = "a" * 40
        new_sha = "b" * 40
        patch_id = "c" * 40
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = DevKitConfig(repo_root=root, github_repo="org/repo", auto_tier2_two_team=True)
            art = root / "artifacts" / "mr-review.json"
            art.parent.mkdir(parents=True)
            art.write_text(
                json.dumps(
                    {
                        "commit_sha": old_sha,
                        "patch_id": patch_id,
                        "reviewer_model": "claude",
                        "p1_count": 0,
                        "review": {"status": "completed", "omitted_files_count": 0},
                    }
                ),
                encoding="utf-8",
            )
            fake_sub = _FakeHmacReviewClient()
            res = submit_independent_bot_review(
                cfg, pr_number=55, gh_client=fake_sub, env={"AI_DEVKIT_REVIEW_HMAC_SECRET": secret}
            )
            self.assertTrue(res["submitted"])
            body = str(fake_sub.submitted[0]["body"])
            self.assertIn("ai-devkit-review-sig:v1:", body)
            self.assertIn("ai-devkit-review-patch-sig:v1:", body)
            ok_rebased, msg = verify_review_attestation(
                body, secret, repo="org/repo", pr_number=55, head_sha=new_sha,
                verdict="APPROVE", reviewer="claude", patch_id=patch_id,
            )
            self.assertTrue(ok_rebased, msg)

            # MQ fetches reviews even when strict_reviewer_identity=False if HMAC secret is set.
            pr_body = f"Independent-Reviewer: claude\nReview-Verdict: APPROVE\nReviewed-SHA: {new_sha}\n"
            gh = _FakeGhQueueClient(pr_body, new_sha, reviews=[])
            mq_res = process_github_queue(
                cfg, gh, accept_upvotes=False, auto_tier1=False, auto_tier2_two_team=True,
                dry_run=True, env={"AI_DEVKIT_REVIEW_HMAC_SECRET": secret},
            )
            self.assertTrue(gh.reviews_fetched)
            self.assertEqual(mq_res.get("action"), "idle")

            # Valid signed review allows dry-run merge decision.
            good_sig = sign_review_attestation(
                secret, repo="org/repo", pr_number=55, head_sha=new_sha, verdict="APPROVE", reviewer="claude"
            )
            gh2 = _FakeGhQueueClient(
                pr_body,
                new_sha,
                reviews=[
                    {
                        "state": "APPROVED",
                        "commit_id": new_sha,
                        "user": {"id": 99, "login": "reviewer-app[bot]"},
                        "body": f"{pr_body}<!-- ai-devkit-review-sig:v1:{good_sig} -->\n",
                    }
                ],
            )
            mq_res2 = process_github_queue(
                cfg, gh2, accept_upvotes=False, auto_tier1=False, auto_tier2_two_team=True,
                dry_run=True, env={"AI_DEVKIT_REVIEW_HMAC_SECRET": secret},
            )
            self.assertTrue(gh2.reviews_fetched)
            self.assertEqual(mq_res2.get("decision"), "wait_ci")

    def test_scope_guard_rejects_broad_wildcards_and_missing_required_scope(self) -> None:
        for pat in ("*", "**", "**/*", "*/*", "./", "/"):
            self.assertTrue(is_overly_broad_pattern(pat), pat)
            ok, _, msg = check_allowed_paths_scope(["src/a.py"], [pat])
            self.assertFalse(ok)
            self.assertIn("overly broad", msg)

        with tempfile.TemporaryDirectory() as tmp:
            cfg = DevKitConfig(repo_root=Path(tmp), require_allowed_paths=True)
            viol, reason = evaluate_pr_scope_for_mq(cfg, "no scope header", ["src/a.py"])
            self.assertTrue(viol)
            self.assertIn("missing", reason)

            viol2, reason2 = evaluate_pr_scope_for_mq(cfg, "Allowed-Paths: **/*", ["src/a.py"])
            self.assertTrue(viol2)
            self.assertIn("overly broad", reason2)

            viol3, _ = evaluate_pr_scope_for_mq(cfg, "Allowed-Paths: src/", ["src/a.py"])
            self.assertFalse(viol3)

    def test_northstar_cli_posts_risk_advisory_when_downgrade_recommended(self) -> None:
        digest = {
            "forge": "github",
            "generated_at": "2026-12-22T00:00:00Z",
            "kpis": {},
            "auto_merge_escape": {"downgrade_recommended": True, "downgrade_reasons": ["escape rate high"]},
        }
        with (
            mock.patch("ai_devkit.ci.northstar.build_weekly_digest", return_value=digest),
            mock.patch("ai_devkit.ci.northstar.post_northstar_github_issue", return_value={"posted": True}) as p_ns,
            mock.patch("ai_devkit.ci.northstar.post_risk_advisory_github_issue", return_value={"posted": True}) as p_adv,
            redirect_stdout(io.StringIO()),
        ):
            rc = cli_main(["ci", "northstar", "--forge", "github", "--post-issue", "--json"])
        self.assertEqual(rc, 0)
        p_ns.assert_called_once()
        p_adv.assert_called_once()

    def test_workflow_hardening_and_cancelled_optimization(self) -> None:
        ci_live = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        ci_tmpl = (REPO_ROOT / "ai_devkit" / "templates" / "github_ci.yml.tmpl").read_text(encoding="utf-8")
        rev_tmpl = (REPO_ROOT / "ai_devkit" / "templates" / "github_two_team_review.yml.tmpl").read_text(encoding="utf-8")
        mq_live = (REPO_ROOT / ".github" / "workflows" / "pr-merge-queue-and-radar.yml").read_text(encoding="utf-8")
        mq_tmpl = (REPO_ROOT / "ai_devkit" / "templates" / "github_merge_queue.yml.tmpl").read_text(encoding="utf-8")

        for text in (ci_live, ci_tmpl):
            self.assertIn("if: (!cancelled()) &&", text)
            self.assertNotIn("if: always() && (github.event_name != 'pull_request'", text)
        self.assertIn("GITHUB_PR_HEAD_SHA:", ci_live)
        self.assertIn("AI_DEVKIT_REQUIRE_TWO_TEAM_REVIEW:", ci_live)
        self.assertIn("AI_DEVKIT_REQUIRE_REVIEWED_SHA:", ci_live)
        self.assertIn("issues: write", rev_tmpl)
        self.assertNotIn("contents: write", rev_tmpl)
        self.assertIn("AI_DEVKIT_REVIEW_HMAC_SECRET", mq_live)
        self.assertIn("AI_DEVKIT_REVIEW_HMAC_SECRET", mq_tmpl)


if __name__ == "__main__":
    unittest.main()
