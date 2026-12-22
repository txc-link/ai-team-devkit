"""Regression tests for v2.5.1 L3-Full autonomous hardening."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from ai_devkit.ci.github_merge_queue import process_github_queue
from ai_devkit.ci.mr_review_publish import submit_independent_bot_review
from ai_devkit.config import DevKitConfig, load_config
from ai_devkit.forge.github_app import (
    APP_PERMISSION_SCOPES,
    build_reviewer_app_manifest_guide,
    format_review_attestation_marker,
    format_review_patch_attestation_marker,
    sign_review_attestation,
)
from ai_devkit.gates.engine import run_gates
from ai_devkit.gates.two_team_sod import (
    has_patch_id_marker,
    has_pr_body_two_team_entries,
    verify_two_team_sod_for_mr,
)
from ai_devkit.scaffold import init_repository


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True)
    return proc.stdout.strip()


def _clean_env(**extra: str) -> dict[str, str]:
    base = {
        k: v
        for k, v in os.environ.items()
        if k != "CI" and not k.startswith(("GITHUB_", "GITLAB_", "CI_", "AI_DEVKIT_", "DEMO_", "UNI_"))
    }
    base.update(extra)
    return base


class _FakeAutonomousQueueClient:
    def __init__(
        self,
        *,
        pr_body: str,
        head_sha: str,
        reviews: list[dict[str, object]],
        patch_id: str = "",
        commit_author: str = "codex",
    ) -> None:
        self.repo = "org/repo"
        self.pr_body = pr_body
        self.head_sha = head_sha
        self.reviews = reviews
        self.patch_id = patch_id
        self.commit_author = commit_author
        self.artifact_fetched = False

    def list_pull_requests(self, **kwargs):
        return [
            {
                "number": 77,
                "title": "feat: autonomous l3-full change",
                "body": self.pr_body,
                "draft": False,
                "labels": [{"name": "tier:2"}],
                "user": {"id": 10, "login": "coding-bot[bot]"},
                "head": {"sha": self.head_sha, "ref": "ai/feat-77"},
                "base": {"ref": "main"},
            }
        ]

    def get_pull_request(self, number):
        return self.list_pull_requests()[0]

    def list_pr_files(self, number):
        return ["src/service.py"]

    def list_review_threads(self, number):
        return []

    def get_commit_check_status(self, ref, html_url=""):
        return {"id": 1, "status": "success"}

    def list_issue_events(self, number):
        return []

    def list_pr_reviews(self, number):
        return list(self.reviews)

    def list_pr_reactions(self, number):
        return []

    def list_issue_comments(self, number):
        return []

    def list_pr_commits(self, number):
        return [
            {
                "commit": {"message": f"feat: change\n\nAI-Author-Model: {self.commit_author}\nWork-Item: DEV-77"},
                "parents": [{}],
            }
        ]

    def compare_commits(self, target, head):
        return {"behind_by": 0}

    def get_collaborator_role(self, login, user=None):
        return {"username": login, "permission": "write", "access_level": 30, "bot": True}

    def list_workflow_runs(self, *, branch: str = "", event: str = "", per_page: int = 10):
        return [{"id": 999, "head_sha": self.head_sha, "status": "completed", "conclusion": "success"}]

    def download_artifact_json(self, run_id: int, artifact_name: str, member: str = "mr-review.json"):
        self.artifact_fetched = True
        return {"commit_sha": self.head_sha, "patch_id": self.patch_id} if self.patch_id else None


class V251L3FullAutonomousTests(unittest.TestCase):
    def test_reviewer_app_scope_matches_manifest_and_submit_uses_reviewer_scope(self) -> None:
        guide = build_reviewer_app_manifest_guide("demo-reviewer")
        self.assertEqual(APP_PERMISSION_SCOPES["reviewer"], guide["recommended_permissions"])
        self.assertNotIn("issues", APP_PERMISSION_SCOPES["reviewer"] or {})
        self.assertIn("issues", APP_PERMISSION_SCOPES["review"] or {})

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = DevKitConfig(repo_root=root, github_repo="org/repo")
            art = root / "artifacts" / "mr-review.json"
            art.parent.mkdir(parents=True, exist_ok=True)
            art.write_text(
                json.dumps(
                    {
                        "commit_sha": "a" * 40,
                        "reviewer_model": "claude-sonnet-4-5",
                        "p1_count": 0,
                        "review": {"status": "completed", "omitted_files_count": 0},
                    }
                ),
                encoding="utf-8",
            )
            env = {
                "AI_DEVKIT_REVIEWER_APP_ID": "12345",
                "AI_DEVKIT_REVIEWER_APP_INSTALLATION_ID": "67890",
                "AI_DEVKIT_REVIEWER_APP_PRIVATE_KEY": "-----BEGIN PRIVATE KEY-----\nDUMMY\n-----END PRIVATE KEY-----\n",
            }
            with (
                mock.patch(
                    "ai_devkit.ci.mr_review_publish.mint_installation_token",
                    return_value={"token": "tok-reviewer"},
                ) as m_mint,
                mock.patch(
                    "ai_devkit.ci.mr_review_publish.GitHubClient.submit_pr_review",
                    return_value={"id": 42, "state": "APPROVED"},
                ) as m_submit,
            ):
                res = submit_independent_bot_review(cfg, pr_number=19, env=env)
            self.assertTrue(res["submitted"])
            m_mint.assert_called_once()
            self.assertEqual(m_mint.call_args.kwargs["scope"], "reviewer")
            self.assertEqual(m_mint.call_args.kwargs["repositories"], ["org/repo"])
            m_submit.assert_called_once()

    def test_hmac_verifies_exact_review_body_model_against_short_pr_body_family(self) -> None:
        secret = "hmac-model-granularity-secret"
        head_sha = "b" * 40
        pr_body = (
            "AI-Author-Model: codex\n"
            "Independent-Reviewer: claude\n"
            "Review-Verdict: APPROVE\n"
            f"Reviewed-SHA: {head_sha}\n"
        )
        mr = {"number": 88, "sha": head_sha, "body": pr_body, "author": {"id": 10, "login": "coding-bot[bot]"}}

        sig_exact = sign_review_attestation(
            secret,
            repo="org/repo",
            pr_number=88,
            head_sha=head_sha,
            verdict="APPROVE",
            reviewer="claude-sonnet-4-5",
        )
        good_review = {
            "state": "APPROVED",
            "commit_id": head_sha,
            "user": {"id": 99, "login": "reviewer-app[bot]"},
            "body": (
                "### Independent Two-Team Review Attestation\n"
                "- Independent-Reviewer: claude-sonnet-4-5\n"
                "- Review-Verdict: APPROVE\n"
                f"- Reviewed-SHA: {head_sha}\n"
                f"{format_review_attestation_marker(sig_exact)}\n"
            ),
        }
        ok, msg = verify_two_team_sod_for_mr(
            mr,
            commit_authors=["codex"],
            head_sha=head_sha,
            strict_reviewer_identity=True,
            reviews=[good_review],
            hmac_secret=secret,
            repo="org/repo",
            pr_number=88,
        )
        self.assertTrue(ok, msg)

        # Conflicting model family between PR body (`claude`) and review body (`gemini-2.5-pro`) fails.
        sig_conflict = sign_review_attestation(
            secret,
            repo="org/repo",
            pr_number=88,
            head_sha=head_sha,
            verdict="APPROVE",
            reviewer="gemini-2.5-pro",
        )
        conflict_review = {
            **good_review,
            "body": (
                "- Independent-Reviewer: gemini-2.5-pro\n"
                "- Review-Verdict: APPROVE\n"
                f"- Reviewed-SHA: {head_sha}\n"
                f"{format_review_attestation_marker(sig_conflict)}\n"
            ),
        }
        ok_conf, msg_conf = verify_two_team_sod_for_mr(
            mr,
            commit_authors=["codex"],
            head_sha=head_sha,
            strict_reviewer_identity=True,
            reviews=[conflict_review],
            hmac_secret=secret,
            repo="org/repo",
            pr_number=88,
        )
        self.assertFalse(ok_conf)
        self.assertIn("conflicts with PR body", msg_conf)

        # Same-vendor family between commit author and review body fails with SoD violation.
        ok_same, msg_same = verify_two_team_sod_for_mr(
            mr,
            commit_authors=["anthropic/claude"],
            head_sha=head_sha,
            strict_reviewer_identity=True,
            reviews=[good_review],
            hmac_secret=secret,
            repo="org/repo",
            pr_number=88,
        )
        self.assertFalse(ok_same)
        self.assertIn("SoD", msg_same)

    def test_autonomous_l3_full_mr_hygiene_and_merge_queue_end_to_end(self) -> None:
        self.assertFalse(has_pr_body_two_team_entries("Independent-Reviewer: <TBD>\nReview-Verdict: PENDING\n"))
        self.assertTrue(has_pr_body_two_team_entries("Independent-Reviewer: claude\n"))
        self.assertTrue(has_patch_id_marker("plain body", [{"body": f"Reviewed-Patch-ID: {'c' * 40}"}], []))
        self.assertFalse(has_patch_id_marker("plain body", [{"body": "no marker"}], []))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _git(root, "init", "-b", "main")
            _git(root, "config", "user.email", "t@example.org")
            _git(root, "config", "user.name", "Tester")
            init_repository(root, project_name="demo", work_item_prefix="DEMO", forge="github", with_loader=True)
            _git(root, "add", "-A")
            _git(root, "commit", "-m", "chore: init\n\nAI-Author-Model: codex\nWork-Item: DEMO-0")
            base_sha = _git(root, "rev-parse", "HEAD")
            _git(root, "checkout", "-b", "feat/auto-l3")
            (root / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
            _git(root, "add", "app.py")
            _git(root, "commit", "-m", "feat: update\n\nAI-Author-Model: codex\nWork-Item: DEMO-1")

            cfg = load_config(root)
            cfg.require_two_team_review = True
            cfg.require_reviewed_sha = True
            cfg.strict_reviewer_identity = True
            cfg.auto_tier2_two_team = True
            cfg.github_repo = "org/repo"

            unfilled_body = (root / ".github" / "PULL_REQUEST_TEMPLATE.md").read_text(encoding="utf-8")
            base_pr_env = _clean_env(
                GITHUB_EVENT_NAME="pull_request",
                GITHUB_PR_NUMBER="77",
                GITHUB_PR_BASE_SHA=base_sha,
            )

            # L3-Full defers unfilled template to independent Reviewer Bot attestation.
            with mock.patch.dict(os.environ, {**base_pr_env, "GITHUB_PR_BODY": unfilled_body}, clear=True):
                rep_ok = run_gates(cfg, only=["mr_hygiene"])
            self.assertTrue(rep_ok["ok"], rep_ok)

            # Spoofed same-vendor or non-APPROVE PR body still fails immediately in mr_hygiene.
            for bad_body, needle in (
                ("AI-Author-Model: codex\nIndependent-Reviewer: gpt-4o\nReview-Verdict: APPROVE\n", "SoD"),
                ("AI-Author-Model: codex\nIndependent-Reviewer: claude\nReview-Verdict: MINOR_REVISION\n", "APPROVE"),
            ):
                with mock.patch.dict(os.environ, {**base_pr_env, "GITHUB_PR_BODY": bad_body}, clear=True):
                    rep_bad = run_gates(cfg, only=["mr_hygiene"])
                self.assertFalse(rep_bad["ok"], rep_bad)
                self.assertIn(needle, rep_bad["gates"][0]["why"])

            # L3-Lite (strict_reviewer_identity=False) still requires PR body metadata.
            cfg.strict_reviewer_identity = False
            with mock.patch.dict(os.environ, {**base_pr_env, "GITHUB_PR_BODY": unfilled_body}, clear=True):
                rep_lite = run_gates(cfg, only=["mr_hygiene"])
            self.assertFalse(rep_lite["ok"], rep_lite)
            self.assertIn("Independent-Reviewer", rep_lite["gates"][0]["why"])

            # Restore L3-Full for Merge Queue end-to-end checks.
            cfg.strict_reviewer_identity = True
            secret = "mq-autonomous-secret"
            head_sha = "d" * 40
            rebased_sha = "e" * 40
            patch_id = "f" * 40

            def _run_mq(reviews: list[dict[str, object]], *, sha: str = head_sha, pid: str = "", author: str = "codex"):
                gh = _FakeAutonomousQueueClient(
                    pr_body=unfilled_body, head_sha=sha, reviews=reviews, patch_id=pid, commit_author=author
                )
                res = process_github_queue(
                    cfg,
                    gh,
                    accept_upvotes=False,
                    auto_tier1=False,
                    auto_tier2_two_team=True,
                    dry_run=True,
                    env={"AI_DEVKIT_REVIEW_HMAC_SECRET": secret},
                )
                return res, gh

            # No bot review -> blocked.
            r_none, _ = _run_mq([])
            self.assertEqual(r_none.get("action"), "idle")

            # Unsigned bot review -> blocked.
            r_unsigned, _ = _run_mq(
                [
                    {
                        "state": "APPROVED",
                        "commit_id": head_sha,
                        "user": {"id": 99, "login": "reviewer-app[bot]"},
                        "body": f"- Independent-Reviewer: claude-sonnet-4-5\n- Review-Verdict: APPROVE\n- Reviewed-SHA: {head_sha}\n",
                    }
                ]
            )
            self.assertEqual(r_unsigned.get("action"), "idle")

            # Signed bot review missing Independent-Reviewer -> blocked.
            sig_no_rev = sign_review_attestation(
                secret, repo="org/repo", pr_number=77, head_sha=head_sha, verdict="APPROVE", reviewer="claude-sonnet-4-5"
            )
            r_missing_rev, _ = _run_mq(
                [
                    {
                        "state": "APPROVED",
                        "commit_id": head_sha,
                        "user": {"id": 99, "login": "reviewer-app[bot]"},
                        "body": f"- Review-Verdict: APPROVE\n- Reviewed-SHA: {head_sha}\n{format_review_attestation_marker(sig_no_rev)}\n",
                    }
                ]
            )
            self.assertEqual(r_missing_rev.get("action"), "idle")

            # Signed same-vendor bot review -> blocked.
            sig_same = sign_review_attestation(
                secret, repo="org/repo", pr_number=77, head_sha=head_sha, verdict="APPROVE", reviewer="gpt-5.4"
            )
            r_same, _ = _run_mq(
                [
                    {
                        "state": "APPROVED",
                        "commit_id": head_sha,
                        "user": {"id": 99, "login": "reviewer-app[bot]"},
                        "body": (
                            "- Independent-Reviewer: gpt-5.4\n- Review-Verdict: APPROVE\n"
                            f"- Reviewed-SHA: {head_sha}\n{format_review_attestation_marker(sig_same)}\n"
                        ),
                    }
                ],
                author="codex",
            )
            self.assertEqual(r_same.get("action"), "idle")

            # Valid HMAC-signed independent Reviewer Bot APPROVED review on HEAD SHA -> admitted.
            sig_good = sign_review_attestation(
                secret, repo="org/repo", pr_number=77, head_sha=head_sha, verdict="APPROVE", reviewer="claude-sonnet-4-5"
            )
            r_good, _ = _run_mq(
                [
                    {
                        "state": "APPROVED",
                        "commit_id": head_sha,
                        "user": {"id": 99, "login": "reviewer-app[bot]"},
                        "body": (
                            "- Independent-Reviewer: claude-sonnet-4-5\n- Review-Verdict: APPROVE\n"
                            f"- Reviewed-SHA: {head_sha}\n{format_review_attestation_marker(sig_good)}\n"
                        ),
                    }
                ]
            )
            self.assertIn(r_good.get("decision"), ("wait_ci", "merge"), r_good)

            # Rebase-safe patch-id marker ONLY inside review body (PR body unfilled) -> fetches artifact & admitted.
            sig_patch = sign_review_attestation(
                secret, repo="org/repo", pr_number=77, head_sha="", verdict="APPROVE", reviewer="claude-sonnet-4-5", patch_id=patch_id
            )
            r_rebased, gh_rebased = _run_mq(
                [
                    {
                        "state": "APPROVED",
                        "commit_id": head_sha,
                        "user": {"id": 99, "login": "reviewer-app[bot]"},
                        "body": (
                            "- Independent-Reviewer: claude-sonnet-4-5\n- Review-Verdict: APPROVE\n"
                            f"- Reviewed-SHA: {head_sha}\n- Reviewed-Patch-ID: {patch_id}\n"
                            f"{format_review_attestation_marker(sig_good)}\n"
                            f"{format_review_patch_attestation_marker(sig_patch)}\n"
                        ),
                    }
                ],
                sha=rebased_sha,
                pid=patch_id,
            )
            self.assertTrue(gh_rebased.artifact_fetched)
            self.assertIn(r_rebased.get("decision"), ("wait_ci", "merge"), r_rebased)


if __name__ == "__main__":
    unittest.main()
