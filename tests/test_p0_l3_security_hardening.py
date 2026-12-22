"""Tests for P0 L3 security & anti-spoofing hardening (pre-v2.4.0 release)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest
from unittest import mock

from ai_devkit.ci import github_merge_queue, merge_queue, mq_safety, mr_review, review_fix_dispatch
from ai_devkit.ci.review_reuse import compute_patch_id
from ai_devkit.config import DevKitConfig, load_config
from ai_devkit.gates import two_team_sod
from ai_devkit.gates.engine import run_gates
from ai_devkit.scaffold import init_repository

REPO_ROOT = Path(__file__).resolve().parents[1]


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True)
    return proc.stdout.strip()


def _clean_env(**extra: str) -> dict[str, str]:
    base = {
        k: v
        for k, v in os.environ.items()
        if k != "CI" and not k.startswith(("GITHUB_", "GITLAB_", "CI_", "AI_DEVKIT_", "AI_REVIEW_", "DEMO_"))
    }
    base.update(extra)
    return base


class _FakeHttpResp:
    def __init__(self, payload: dict):
        self._raw = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *_a):
        return False


class _FakeGLClient:
    def __init__(self, responses: dict[str, object], raw_responses: dict[str, str] | None = None):
        self.responses = responses
        self.raw_responses = raw_responses or {}
        self.calls: list[tuple[str, str, dict | None]] = []

    def req(self, method: str, path: str, body: dict | None = None):
        self.calls.append((method, path, body))
        if method == "GET":
            if path in self.responses:
                return self.responses[path]
            stripped = path.replace("&per_page=100&page=1", "").replace("?per_page=100&page=1", "")
            if stripped in self.responses:
                return self.responses[stripped]
            base = path.split("?", 1)[0]
            if base in self.responses:
                return self.responses[base]
            if "per_page=" in path and "page=1" not in path:
                return []
            return {}
        return {"id": 101}

    def req_raw(self, path: str) -> str:
        if path in self.raw_responses:
            return self.raw_responses[path]
        raise FileNotFoundError(path)


class P0ReviewedShaAndIdentityTests(unittest.TestCase):
    def test_reviewed_sha_match_stale_missing_and_patch_id_reuse(self):
        head_full = "abcdef1234567890abcdef1234567890abcdef12"
        old_sha = "1111111122222222333333334444444455555555"
        pid_ok = "9999999988888888777777776666666655555555"
        pid_other = "0000000011111111222222223333333344444444"

        body_short = (
            "AI-Author-Model: gemini\n"
            "Independent-Reviewer: claude-opus-4\n"
            "Review-Verdict: APPROVE\n"
            "Reviewed-SHA: abcdef12\n"
        )
        self.assertEqual(
            two_team_sod.check_two_team_review_metadata(
                body_short, commit_authors=("gemini",), require_verdict=True, head_sha=head_full, require_reviewed_sha=True
            ),
            [],
        )
        body_full = body_short.replace("abcdef12", head_full)
        self.assertEqual(
            two_team_sod.check_two_team_review_metadata(
                body_full, commit_authors=("gemini",), require_verdict=True, head_sha=head_full, require_reviewed_sha=True
            ),
            [],
        )
        # Stale SHA fails EVEN when require_reviewed_sha=False!
        stale_body = body_short.replace("abcdef12", old_sha[:8])
        errs_stale = two_team_sod.check_two_team_review_metadata(
            stale_body, commit_authors=("gemini",), require_verdict=True, head_sha=head_full, require_reviewed_sha=False
        )
        self.assertTrue(any("stale approval" in e for e in errs_stale), errs_stale)

        # Missing Reviewed-SHA fails when require_reviewed_sha=True.
        no_sha_body = "AI-Author-Model: gemini\nIndependent-Reviewer: claude-opus-4\nReview-Verdict: APPROVE\n"
        errs_missing = two_team_sod.check_two_team_review_metadata(
            no_sha_body, commit_authors=("gemini",), require_verdict=True, head_sha=head_full, require_reviewed_sha=True
        )
        self.assertTrue(any("Reviewed-SHA is missing" in e for e in errs_missing), errs_missing)

        # Pure rebase reuse: old SHA + matching Reviewed-Patch-ID passes; different patch-id fails!
        rebase_body = (
            "AI-Author-Model: gemini\n"
            "Independent-Reviewer: claude-opus-4\n"
            "Review-Verdict: APPROVE\n"
            f"Reviewed-SHA: {old_sha[:12]}\n"
            f"Reviewed-Patch-ID: {pid_ok}\n"
        )
        self.assertEqual(
            two_team_sod.check_two_team_review_metadata(
                rebase_body,
                commit_authors=("gemini",),
                require_verdict=True,
                head_sha=head_full,
                patch_id=pid_ok,
                require_reviewed_sha=True,
            ),
            [],
        )
        errs_pid = two_team_sod.check_two_team_review_metadata(
            rebase_body,
            commit_authors=("gemini",),
            require_verdict=True,
            head_sha=head_full,
            patch_id=pid_other,
            require_reviewed_sha=True,
        )
        self.assertTrue(any("stale approval" in e for e in errs_pid), errs_pid)

    def test_mr_hygiene_engine_enforces_reviewed_sha_and_rebase_patch_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _git(root, "init", "-b", "main")
            _git(root, "config", "user.email", "t@example.org")
            _git(root, "config", "user.name", "Tester")
            init_repository(root, project_name="demo", forge="github", l3=True)
            (root / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
            _git(root, "add", "-A")
            _git(root, "commit", "-m", "init\n\nAI-Author-Model: human\nWork-Item: DEMO-1")
            base_sha = _git(root, "rev-parse", "HEAD")

            _git(root, "checkout", "-b", "feat/x")
            (root / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
            _git(root, "add", "app.py")
            _git(root, "commit", "-m", "feat: bump\n\nAI-Author-Model: gemini\nWork-Item: DEMO-2")
            reviewed_sha = _git(root, "rev-parse", "HEAD")
            reviewed_pid = compute_patch_id(root, base_sha)
            self.assertEqual(len(reviewed_pid), 40)

            cfg = load_config(root)
            self.assertTrue(cfg.require_reviewed_sha)

            # Non-PR push main context does NOT fail on missing Reviewed-SHA.
            with mock.patch.dict(os.environ, _clean_env(GITHUB_EVENT_NAME="push", GITHUB_REF_NAME="main"), clear=True):
                rep_push = run_gates(cfg, only=["mr_hygiene"])
                self.assertTrue(rep_push["ok"], rep_push)

            # PR context without Reviewed-SHA fails.
            body_no_sha = "AI-Author-Model: gemini\nIndependent-Reviewer: claude\nReview-Verdict: APPROVE\n"
            with mock.patch.dict(
                os.environ,
                _clean_env(
                    GITHUB_EVENT_NAME="pull_request",
                    GITHUB_PR_NUMBER="5",
                    GITHUB_PR_BASE_SHA=base_sha,
                    GITHUB_PR_HEAD_SHA=reviewed_sha,
                    GITHUB_PR_BODY=body_no_sha,
                ),
                clear=True,
            ):
                rep_no_sha = run_gates(cfg, only=["mr_hygiene"])
                self.assertFalse(rep_no_sha["ok"])
                self.assertIn("Reviewed-SHA", rep_no_sha["gates"][0]["why"])

            # Pure rebase onto moved main keeps same patch-id -> passes with Reviewed-Patch-ID!
            _git(root, "checkout", "main")
            (root / "README.md").write_text("unrelated main update\n", encoding="utf-8")
            _git(root, "add", "README.md")
            _git(root, "commit", "-m", "docs: main\n\nAI-Author-Model: human\nWork-Item: DEMO-3")
            new_base = _git(root, "rev-parse", "HEAD")
            _git(root, "checkout", "feat/x")
            _git(root, "rebase", "main")
            rebased_sha = _git(root, "rev-parse", "HEAD")
            self.assertNotEqual(rebased_sha, reviewed_sha)

            body_rebased = (
                "AI-Author-Model: gemini\n"
                "Independent-Reviewer: claude\n"
                "Review-Verdict: APPROVE\n"
                f"Reviewed-SHA: {reviewed_sha[:12]}\n"
                f"Reviewed-Patch-ID: {reviewed_pid}\n"
            )
            with mock.patch.dict(
                os.environ,
                _clean_env(
                    GITHUB_EVENT_NAME="pull_request",
                    GITHUB_PR_NUMBER="5",
                    GITHUB_PR_BASE_SHA=new_base,
                    GITHUB_PR_HEAD_SHA=rebased_sha,
                    GITHUB_PR_BODY=body_rebased,
                ),
                clear=True,
            ):
                rep_rebase = run_gates(cfg, only=["mr_hygiene"])
                self.assertTrue(rep_rebase["ok"], rep_rebase)

            # Adding an unreviewed code edit invalidates both Reviewed-SHA and Reviewed-Patch-ID!
            (root / "app.py").write_text("VALUE = 999\n", encoding="utf-8")
            _git(root, "add", "app.py")
            _git(root, "commit", "-m", "feat: sneaky\n\nAI-Author-Model: gemini\nWork-Item: DEMO-4")
            sneaky_sha = _git(root, "rev-parse", "HEAD")
            with mock.patch.dict(
                os.environ,
                _clean_env(
                    GITHUB_EVENT_NAME="pull_request",
                    GITHUB_PR_NUMBER="5",
                    GITHUB_PR_BASE_SHA=new_base,
                    GITHUB_PR_HEAD_SHA=sneaky_sha,
                    GITHUB_PR_BODY=body_rebased,
                ),
                clear=True,
            ):
                rep_sneaky = run_gates(cfg, only=["mr_hygiene"])
                self.assertFalse(rep_sneaky["ok"])
                self.assertIn("stale approval", rep_sneaky["gates"][0]["why"])

    def test_strict_reviewer_identity_evidence_and_queue_wiring(self):
        head = "abcdef1234567890abcdef1234567890abcdef12"
        old = "1111111122222222333333334444444455555555"
        mr_body = (
            "AI-Author-Model: gemini\n"
            "Independent-Reviewer: claude-opus-4\n"
            "Review-Verdict: APPROVE\n"
            f"Reviewed-SHA: {head}\n"
        )
        mr = {"description": mr_body, "sha": head, "author": {"id": 10, "username": "dev-author"}}
        commits = ("feat: x\n\nAI-Author-Model: gemini",)

        # No reviews/comments -> blocked.
        ok, _ = two_team_sod.verify_two_team_sod_for_mr(
            mr, commit_authors=commits, strict_reviewer_identity=True, reviews=[], comments=[]
        )
        self.assertFalse(ok)

        # Self-approval by author -> blocked.
        ok_self, _ = two_team_sod.verify_two_team_sod_for_mr(
            mr,
            commit_authors=commits,
            strict_reviewer_identity=True,
            reviews=[{"state": "APPROVED", "commit_id": head, "user": {"id": 10, "login": "dev-author"}}],
        )
        self.assertFalse(ok_self)

        # Independent APPROVED on stale commit_id -> blocked.
        ok_old, _ = two_team_sod.verify_two_team_sod_for_mr(
            mr,
            commit_authors=commits,
            strict_reviewer_identity=True,
            reviews=[{"state": "APPROVED", "commit_id": old, "user": {"id": 20, "login": "team-a-bot"}}],
        )
        self.assertFalse(ok_old)

        # Independent APPROVED later revoked by CHANGES_REQUESTED -> blocked.
        ok_revoked, _ = two_team_sod.verify_two_team_sod_for_mr(
            mr,
            commit_authors=commits,
            strict_reviewer_identity=True,
            reviews=[
                {"state": "APPROVED", "commit_id": head, "user": {"id": 20, "login": "team-a-bot"}},
                {"state": "CHANGES_REQUESTED", "commit_id": head, "user": {"id": 20, "login": "team-a-bot"}},
            ],
        )
        self.assertFalse(ok_revoked)

        # Independent APPROVED on current HEAD -> passes.
        ok_good, _ = two_team_sod.verify_two_team_sod_for_mr(
            mr,
            commit_authors=commits,
            strict_reviewer_identity=True,
            reviews=[{"state": "APPROVED", "commit_id": head, "user": {"id": 20, "login": "team-a-bot"}}],
        )
        self.assertTrue(ok_good)

        # Structured comment with allowlist: untrusted blocked, trusted allowed.
        comment_ok = {
            "body": f"Independent-Reviewer: claude\nReview-Verdict: APPROVE\nReviewed-SHA: {head}\n",
            "user": {"id": 30, "login": "reviewer-app[bot]"},
        }
        ok_untrusted, _ = two_team_sod.verify_two_team_sod_for_mr(
            mr,
            commit_authors=commits,
            strict_reviewer_identity=True,
            comments=[comment_ok],
            trusted_review_actors=("other-bot[bot]",),
        )
        self.assertFalse(ok_untrusted)
        ok_trusted, _ = two_team_sod.verify_two_team_sod_for_mr(
            mr,
            commit_authors=commits,
            strict_reviewer_identity=True,
            comments=[comment_ok],
            trusted_review_actors=("reviewer-app[bot]",),
        )
        self.assertTrue(ok_trusted)

        # Wire check in GitHub merge queue (blocks self-attested PR when strict_reviewer_identity=True).
        cfg_strict = DevKitConfig(
            repo_root=Path("."),
            default_branch="main",
            auto_tier2_two_team=True,
            strict_reviewer_identity=True,
            trusted_review_actors=("reviewer-app[bot]",),
        )
        pr = {
            "number": 7, "title": "PR 7", "description": mr_body, "sha": head,
            "source_branch": "feat/p7", "target_branch": "main", "draft": False,
            "labels": [], "upvotes": 0, "author": {"id": 10, "username": "dev-author"},
            "has_conflicts": False, "detailed_merge_status": "mergeable",
            "blocking_discussions_resolved": True, "diverged_commits_count": 0,
            "head_pipeline": {"id": 7, "status": "success"},
        }
        gh = mock.Mock()
        gh.list_pull_requests.return_value = [{"number": 7, "labels": [], "draft": False}]
        gh.list_pr_commits.return_value = [{"parents": [{}], "commit": {"message": "feat\n\nAI-Author-Model: gemini"}}]
        gh.get_commit_check_status.return_value = {"status": "success"}
        gh.list_pr_reviews.return_value = []
        gh.list_issue_comments.return_value = []
        with (
            mock.patch.object(github_merge_queue, "_enrich_pr", return_value=(pr, ["src/a.py"], [], {}, [])),
            mock.patch.object(github_merge_queue, "_fetch_pr_ai_p1_github", return_value=0),
        ):
            res_blk = github_merge_queue.process_github_queue(cfg_strict, gh, auto_tier1=False, accept_upvotes=False, env={})
        self.assertEqual(res_blk["action"], "idle")
        gh.merge_pr.assert_not_called()

        gh.list_issue_comments.return_value = [comment_ok]
        with (
            mock.patch.object(github_merge_queue, "_enrich_pr", return_value=(pr, ["src/a.py"], [], {}, [])),
            mock.patch.object(github_merge_queue, "_fetch_pr_ai_p1_github", return_value=0),
        ):
            res_ok = github_merge_queue.process_github_queue(cfg_strict, gh, auto_tier1=False, accept_upvotes=False, env={})
        self.assertEqual(res_ok["executed"], "merged_rebase")

        # Wire check in GitLab merge queue with strict_reviewer_identity=True.
        cfg_gl = DevKitConfig(
            repo_root=Path("."), default_branch="main", gitlab_project_id="42",
            auto_tier2_two_team=True, strict_reviewer_identity=True,
        )
        gl_mr = {
            "iid": 9, "title": "MR 9", "description": mr_body, "sha": head,
            "labels": [], "upvotes": 0, "author": {"id": 10, "username": "dev-author"},
            "draft": False, "blocking_discussions_resolved": True, "has_conflicts": False,
            "diverged_commits_count": 0, "head_pipeline": {"id": 9, "status": "success", "sha": head},
        }
        gl_client = _FakeGLClient(
            {
                "projects/42": {"merge_method": "ff"},
                "projects/42/pipelines": [{"id": 1, "status": "success"}],
                "projects/42/members/all": [{"id": 20, "username": "lead", "access_level": 40}],
                "projects/42/merge_requests?state=opened&order_by=created_at&sort=asc": [gl_mr],
                "projects/42/merge_requests/9/diffs": [{"new_path": "src/a.py"}],
                "projects/42/merge_requests/9": gl_mr,
                "projects/42/merge_requests/9/commits": [{"parent_ids": ["p1"], "message": "feat\n\nAI-Author-Model: gemini"}],
                "projects/42/merge_requests/9/notes": [],
                "projects/42/pipelines/9/jobs": [{"id": 88, "name": "mr-ai-review", "status": "success"}],
            },
            raw_responses={
                "projects/42/jobs/88/artifacts/artifacts/mr-review.json": json.dumps(
                    {"commit_sha": head, "p1_count": 0, "review": {"status": "completed", "p1_findings": []}}
                )
            },
        )
        res_gl_blk = merge_queue.process_gitlab_queue(cfg_gl, client=gl_client, accept_upvotes=False, auto_tier1=False, env={})
        self.assertEqual(res_gl_blk["action"], "idle")

        gl_client.responses["projects/42/merge_requests/9/notes"] = [
            {"body": f"Review-Verdict: APPROVE\nReviewed-SHA: {head}\n", "author": {"id": 20, "username": "lead"}}
        ]
        res_gl_ok = merge_queue.process_gitlab_queue(cfg_gl, client=gl_client, accept_upvotes=False, auto_tier1=False, env={})
        self.assertEqual(res_gl_ok["executed"], "merged_fast_forward")


class P0MrReviewFailClosedTests(unittest.TestCase):
    def _call_with_content(self, content: str) -> dict:
        resp = _FakeHttpResp({"choices": [{"message": {"content": content}}]})
        with mock.patch("urllib.request.urlopen", return_value=resp):
            return mr_review.call_openai_compatible_reviewer(
                api_base="https://llm.example/v1", api_key="k", model="gpt-4.1", diff_chunk="diff", tier="Tier-2"
            )

    def test_call_reviewer_json_fence_and_fail_closed_parse_errors(self):
        fenced = '```json\n{"p1_findings": [], "summary": "clean"}\n```'
        ok = self._call_with_content(fenced)
        self.assertEqual(ok["status"], "completed")
        self.assertEqual(ok["summary"], "clean")

        for label, bad in (
            ("truncated_json", '{"p1_findings": ['),
            ("non_dict_list", "[]"),
            ("non_dict_str", '"ok"'),
            ("empty", ""),
            ("missing_keys", '{"foo": "bar"}'),
            ("bad_p1_type", '{"p1_findings": "none", "summary": "x"}'),
        ):
            res = self._call_with_content(bad)
            self.assertEqual(res["status"], "error", f"{label}: {res}")

    def test_run_mr_review_propagates_parse_error_retries_and_blocks_cockpit_zero_p1(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _git(root, "init", "-b", "main")
            _git(root, "config", "user.email", "t@example.org")
            _git(root, "config", "user.name", "Tester")
            (root / "a.py").write_text("x = 1\n", encoding="utf-8")
            _git(root, "add", "a.py")
            _git(root, "commit", "-m", "init\n\nAI-Author-Model: gemini\nWork-Item: D-1")
            base_sha = _git(root, "rev-parse", "HEAD")
            (root / "a.py").write_text("x = 2\n", encoding="utf-8")
            _git(root, "add", "a.py")
            _git(root, "commit", "-m", "change\n\nAI-Author-Model: gemini\nWork-Item: D-2")

            cfg = DevKitConfig(repo_root=root, project_name="demo", default_branch="main")
            env_prim = {
                "AI_REVIEW_API_BASE": "https://llm.example/v1",
                "AI_REVIEW_API_KEY": "k",
                "AI_REVIEW_MODEL": "gpt-4.1",
                "MR_REVIEW_DISABLE_REUSE": "1",
            }
            with mock.patch.object(
                mr_review, "call_openai_compatible_reviewer", return_value={"status": "error", "summary": "bad json"}
            ) as call_mock:
                md, meta = mr_review.run_mr_review(cfg, base_ref=base_sha, write_artifact=False, env=env_prim)
            self.assertEqual(meta["status"], "error")
            self.assertEqual(call_mock.call_count, 2)  # Retried once
            self.assertNotIn("Zero P1 blockers reported", md)
            self.assertIn("fail-closed", md)

            # With valid alt failover backend, recovers to completed!
            env_alt = {
                **env_prim,
                "AI_REVIEW_ALT_API_BASE": "https://alt.example/v1",
                "AI_REVIEW_ALT_API_KEY": "k2",
                "AI_REVIEW_ALT_MODEL": "claude-sonnet-4",
            }

            def _flaky(*, model: str, **_kw):
                if model == "gpt-4.1":
                    return {"status": "error", "summary": "bad json"}
                return {"status": "completed", "p1_findings": [], "spot_checks": [], "tier3_questions": [], "summary": "ok"}

            with mock.patch.object(mr_review, "call_openai_compatible_reviewer", side_effect=_flaky):
                md_alt, meta_alt = mr_review.run_mr_review(cfg, base_ref=base_sha, write_artifact=False, env=env_alt)
            self.assertEqual(meta_alt["status"], "completed")
            self.assertEqual(meta_alt["reviewer_model"], "claude-sonnet-4")
            self.assertIn("Zero P1 blockers reported", md_alt)

    def test_strict_cross_family_blocks_same_family_fallback_without_calling_llm(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _git(root, "init", "-b", "main")
            _git(root, "config", "user.email", "t@example.org")
            _git(root, "config", "user.name", "Tester")
            (root / "a.py").write_text("x = 1\n", encoding="utf-8")
            _git(root, "add", "a.py")
            _git(root, "commit", "-m", "init\n\nAI-Author-Model: gpt-4.1\nWork-Item: D-1")
            base_sha = _git(root, "rev-parse", "HEAD")
            (root / "a.py").write_text("x = 2\n", encoding="utf-8")
            _git(root, "add", "a.py")
            _git(root, "commit", "-m", "change\n\nAI-Author-Model: codex\nWork-Item: D-2")

            env_same = {
                "AI_REVIEW_API_BASE": "https://llm.example/v1",
                "AI_REVIEW_API_KEY": "k",
                "AI_REVIEW_MODEL": "gpt-4.1",
                "MR_REVIEW_DISABLE_REUSE": "1",
            }
            for mode_name, cfg, extra_env in (
                ("require_two_team", DevKitConfig(repo_root=root, require_two_team_review=True), {}),
                ("auto_tier2", DevKitConfig(repo_root=root, auto_tier2_two_team=True), {}),
                ("env_strict", DevKitConfig(repo_root=root), {"AI_DEVKIT_STRICT_CROSS_FAMILY_REVIEW": "1"}),
            ):
                with mock.patch.object(mr_review, "call_openai_compatible_reviewer") as llm_mock:
                    md, meta = mr_review.run_mr_review(
                        cfg, base_ref=base_sha, write_artifact=False, env={**env_same, **extra_env}
                    )
                self.assertEqual(meta["status"], "error", mode_name)
                self.assertIn("same-family blocked", meta["family_note"], mode_name)
                llm_mock.assert_not_called()
                self.assertNotIn("Zero P1 blockers reported", md, mode_name)

            # Non-strict mode preserves legacy fallback behavior.
            cfg_legacy = DevKitConfig(repo_root=root)
            with mock.patch.object(
                mr_review,
                "call_openai_compatible_reviewer",
                return_value={"status": "completed", "p1_findings": [], "spot_checks": [], "tier3_questions": [], "summary": "ok"},
            ) as llm_leg:
                _, meta_leg = mr_review.run_mr_review(cfg_legacy, base_ref=base_sha, write_artifact=False, env=env_same)
            self.assertEqual(meta_leg["status"], "completed")
            self.assertEqual(llm_leg.call_count, 1)


class P0MergeQueueSafetyTests(unittest.TestCase):
    def test_mq_pause_kill_switch_github_and_gitlab(self):
        cfg = DevKitConfig(repo_root=Path("."), env_prefix="ACME", gitlab_project_id="42", default_branch="main")
        gh = mock.Mock()
        for env_map in ({"AI_DEVKIT_MQ_PAUSE": "1"}, {"ACME_MQ_PAUSE": "true"}):
            res_gh = github_merge_queue.process_github_queue(cfg, gh, env=env_map)
            self.assertTrue(res_gh["paused"])
            self.assertEqual(res_gh["action"], "paused")
            gh.list_pull_requests.assert_not_called()

            gl = mock.Mock()
            res_gl = merge_queue.process_gitlab_queue(cfg, client=gl, env=env_map)
            self.assertTrue(res_gl["paused"])
            self.assertEqual(res_gl["action"], "paused")
            gl.req.assert_not_called()

    def test_main_red_freeze_and_hotfix_bypass_github_and_gitlab(self):
        cfg = DevKitConfig(repo_root=Path("."), default_branch="main", gitlab_project_id="42")
        pr_norm = {
            "number": 1, "title": "normal", "description": "", "sha": "aaa00001",
            "source_branch": "feat/1", "target_branch": "main", "draft": False,
            "labels": ["mq:ready"], "upvotes": 0, "author": {"id": 1},
            "has_conflicts": False, "detailed_merge_status": "mergeable",
            "blocking_discussions_resolved": True, "diverged_commits_count": 0,
            "head_pipeline": {"id": 1, "status": "success"},
        }
        gh = mock.Mock()
        gh.get_commit_check_status.return_value = {"status": "failed", "failed_jobs": [{"name": "unit-tests"}]}
        gh.list_pull_requests.return_value = [{"number": 1, "labels": [{"name": "mq:ready"}], "draft": False}]
        res_frozen = github_merge_queue.process_github_queue(cfg, gh, env={})
        self.assertEqual(res_frozen["action"], "frozen_main_red")
        self.assertTrue(res_frozen["main_ci_red"])
        gh.merge_pr.assert_not_called()

        # ci:hotfix bypasses main-red freeze!
        pr_hotfix = {**pr_norm, "number": 2, "labels": ["mq:ready", "ci:hotfix"], "sha": "aaa00002"}
        gh.list_pull_requests.return_value = [
            {"number": 1, "labels": [{"name": "mq:ready"}], "draft": False},
            {"number": 2, "labels": [{"name": "mq:ready"}, {"name": "ci:hotfix"}], "draft": False},
        ]
        with (
            mock.patch.object(github_merge_queue, "_enrich_pr", return_value=(pr_hotfix, ["docs/fix.md"], [], {}, [])),
            mock.patch.object(github_merge_queue, "_fetch_pr_ai_p1_github", return_value=0),
        ):
            res_hot = github_merge_queue.process_github_queue(cfg, gh, env={})
        self.assertEqual(res_hot["head_pr_number"], 2)
        self.assertEqual(res_hot["executed"], "merged_rebase")

        # GitLab main-red freeze + revert bypass
        gl_mr = {
            "iid": 3, "title": "normal", "description": "", "sha": "bbb00003",
            "labels": ["mq:ready"], "upvotes": 0, "author": {"id": 1}, "draft": False,
            "blocking_discussions_resolved": True, "has_conflicts": False, "diverged_commits_count": 0,
            "head_pipeline": {"id": 3, "status": "success", "sha": "bbb00003"},
        }
        gl_client = _FakeGLClient(
            {
                "projects/42": {"merge_method": "ff"},
                "projects/42/pipelines": [{"id": 99, "status": "failed"}],
                "projects/42/members/all": [],
                "projects/42/merge_requests?state=opened&order_by=created_at&sort=asc": [gl_mr],
                "projects/42/merge_requests/3/diffs": [{"new_path": "docs/a.md"}],
                "projects/42/merge_requests/3": gl_mr,
            }
        )
        res_gl_frozen = merge_queue.process_gitlab_queue(cfg, client=gl_client, auto_tier1=True, env={})
        self.assertEqual(res_gl_frozen["action"], "frozen_main_red")

        gl_rev = {**gl_mr, "iid": 4, "labels": ["mq:ready", "revert"], "sha": "bbb00004"}
        gl_client.responses["projects/42/merge_requests?state=opened&order_by=created_at&sort=asc"] = [gl_mr, gl_rev]
        gl_client.responses["projects/42/merge_requests/4/diffs"] = [{"new_path": "docs/rev.md"}]
        gl_client.responses["projects/42/merge_requests/4"] = gl_rev
        res_gl_rev = merge_queue.process_gitlab_queue(cfg, client=gl_client, auto_tier1=True, env={})
        self.assertEqual(res_gl_rev["head_mr_iid"], 4)
        self.assertEqual(res_gl_rev["executed"], "merged_fast_forward")

    def test_create_revert_pr_github_dry_run_and_real_git_repo(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            remote = root / "remote.git"
            repo = root / "repo"
            _git(root, "init", "--bare", str(remote))
            _git(root, "init", "-b", "main", str(repo))
            _git(repo, "config", "user.email", "t@example.org")
            _git(repo, "config", "user.name", "Tester")
            (repo / "f.py").write_text("OK = True\n", encoding="utf-8")
            _git(repo, "add", "f.py")
            _git(repo, "commit", "-m", "init\n\nAI-Author-Model: human\nWork-Item: D-1")
            _git(repo, "remote", "add", "origin", str(remote))
            _git(repo, "push", "-u", "origin", "main")
            (repo / "f.py").write_text("OK = False\n", encoding="utf-8")
            _git(repo, "add", "f.py")
            _git(repo, "commit", "-m", "bad\n\nAI-Author-Model: gemini\nWork-Item: D-2")
            bad_sha = _git(repo, "rev-parse", "HEAD")
            _git(repo, "push", "origin", "main")

            cfg = DevKitConfig(repo_root=repo, default_branch="main")
            gh = mock.Mock()
            gh.create_or_update_pr.return_value = {"number": 55, "web_url": "https://gh/55", "action": "created"}

            dry = mq_safety.create_revert_pr_github(cfg, gh, merge_commit_sha=bad_sha, original_pr_number=12, dry_run=True)
            self.assertTrue(dry["ok"])
            self.assertEqual(dry["action"], "dry_run")
            self.assertTrue(dry["draft"])
            gh.create_or_update_pr.assert_not_called()

            real = mq_safety.create_revert_pr_github(
                cfg, gh, merge_commit_sha=bad_sha, original_pr_number=12, reason="unit-tests failed", dry_run=False
            )
            self.assertTrue(real["ok"], real)
            self.assertTrue(real["draft"])
            self.assertEqual(real["pr_number"], 55)
            rev_branch = f"ai/revert-{bad_sha[:8]}"
            self.assertIn(rev_branch, _git(repo, "ls-remote", "--heads", "origin"))
            self.assertTrue(gh.create_or_update_pr.call_args.kwargs["draft"])
            gh.set_pr_labels.assert_not_called()
            # Temporary worktree was cleaned up.
            wt_list = _git(repo, "worktree", "list")
            self.assertEqual(len(wt_list.splitlines()), 1, wt_list)


class P0LeakHygieneAndGenericDefaultsTests(unittest.TestCase):
    def test_generic_bot_defaults_and_zero_case_insensitive_uni_leaks(self):
        self.assertEqual(review_fix_dispatch.DEFAULT_BOT_ROUTING["bot:pi"], "ai-pi-bot")
        self.assertEqual(review_fix_dispatch.DEFAULT_BOT_ROUTING["bot:claude"], "ai-claude-bot")
        self.assertEqual(review_fix_dispatch.DEFAULT_BOT_ROUTING["bot:codex"], "ai-codex-worker")
        self.assertEqual(
            review_fix_dispatch.DEFAULT_BOT_ESCALATION_ORDER,
            ("ai-codex-worker", "ai-claude-bot", "ai-pi-bot"),
        )
        leak_re = re.compile(r"uni_|uni-ai-", re.I)
        hits: list[str] = []
        for base in (REPO_ROOT / "ai_devkit", REPO_ROOT / "deploy"):
            if not base.is_dir():
                continue
            for fp in base.rglob("*"):
                if not fp.is_file() or "__pycache__" in fp.parts:
                    continue
                if leak_re.search(fp.read_text(encoding="utf-8", errors="ignore")):
                    hits.append(str(fp.relative_to(REPO_ROOT)))
        self.assertEqual(hits, [], hits)


if __name__ == "__main__":
    unittest.main()
