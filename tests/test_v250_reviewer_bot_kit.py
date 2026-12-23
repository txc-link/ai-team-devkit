"""Unit and integration tests for Issue #29: Independent Reviewer Bot Kit & HMAC Attestation."""
from __future__ import annotations

import io
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout

from ai_devkit.cli import main as cli_main
from ai_devkit.config import DevKitConfig
from ai_devkit.ci.mr_review_publish import submit_independent_bot_review
from ai_devkit.forge.github_app import (
    build_reviewer_app_manifest_guide,
    format_review_attestation_marker,
    resolve_reviewer_app_credentials,
    sign_review_attestation,
    verify_review_attestation,
)
from ai_devkit.gates.two_team_sod import verify_two_team_sod_for_mr

REPO_ROOT = Path(__file__).resolve().parents[1]


class _FakeReviewClient:
    def __init__(self) -> None:
        self.submitted: list[dict[str, object]] = []

    def submit_pr_review(self, number: int | str, *, event: str = "APPROVE", body: str = "", commit_id: str = "") -> dict[str, object]:
        self.submitted.append({"number": number, "event": event, "body": body, "commit_id": commit_id})
        return {"id": 901, "state": event}


class ReviewerBotKitTests(unittest.TestCase):
    def test_reviewer_app_manifest_least_privilege_and_cli(self) -> None:
        guide = build_reviewer_app_manifest_guide("demo-reviewer")
        self.assertEqual(guide["name"], "demo-reviewer")
        self.assertEqual(guide["recommended_permissions"]["contents"], "read")
        self.assertEqual(guide["recommended_permissions"]["pull_requests"], "write")
        self.assertIn("contents:write", guide["explicitly_excluded"])
        self.assertIn("workflows", guide["explicitly_excluded"])
        self.assertIn("administration", guide["explicitly_excluded"])

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli_main(["github", "reviewer-app-manifest", "--name", "cli-reviewer"])
        self.assertEqual(rc, 0)
        parsed = json.loads(buf.getvalue())
        self.assertEqual(parsed["name"], "cli-reviewer")

    def test_reviewer_app_creds_never_fall_back_to_devops_app(self) -> None:
        env = {
            "AI_DEVKIT_GITHUB_APP_ID": "111",
            "AI_DEVKIT_GITHUB_APP_INSTALLATION_ID": "222",
            "AI_DEVKIT_GITHUB_APP_PRIVATE_KEY": "-----BEGIN PRIVATE KEY-----\nABC\n-----END PRIVATE KEY-----\n",
        }
        self.assertEqual(resolve_reviewer_app_credentials("AI_DEVKIT", env), ("", "", ""))

    def test_hmac_sign_verify_roundtrip_and_tamper_rejection(self) -> None:
        secret = "test-hmac-secret-value"
        sig = sign_review_attestation(
            secret, repo="org/repo", pr_number=42, head_sha="a" * 40, verdict="APPROVE", reviewer="claude"
        )
        body = f"Independent-Reviewer: claude\nReview-Verdict: APPROVE\nReviewed-SHA: {'a' * 40}\n{format_review_attestation_marker(sig)}\n"
        ok, msg = verify_review_attestation(
            body, secret, repo="org/repo", pr_number=42, head_sha="a" * 40, verdict="APPROVE", reviewer="claude"
        )
        self.assertTrue(ok, msg)

        # Wrong SHA rejected
        ok_sha, _ = verify_review_attestation(
            body, secret, repo="org/repo", pr_number=42, head_sha="b" * 40, verdict="APPROVE", reviewer="claude"
        )
        self.assertFalse(ok_sha)
        # Wrong PR rejected
        ok_pr, _ = verify_review_attestation(
            body, secret, repo="org/repo", pr_number=99, head_sha="a" * 40, verdict="APPROVE", reviewer="claude"
        )
        self.assertFalse(ok_pr)
        # Tampered signature rejected
        bad_body = body.replace(sig[0], "0" if sig[0] != "0" else "1", 1)
        ok_tamper, _ = verify_review_attestation(
            bad_body, secret, repo="org/repo", pr_number=42, head_sha="a" * 40, verdict="APPROVE", reviewer="claude"
        )
        self.assertFalse(ok_tamper)

    def test_two_team_sod_enforces_hmac_when_secret_configured(self) -> None:
        secret = "sod-secret-123"
        head_sha = "c" * 40
        pr_body = f"Independent-Reviewer: claude\nReview-Verdict: APPROVE\nReviewed-SHA: {head_sha}\n"
        mr = {"number": 12, "sha": head_sha, "body": pr_body, "author": {"id": 1, "login": "author-bot"}}
        sig = sign_review_attestation(
            secret, repo="org/repo", pr_number=12, head_sha=head_sha, verdict="APPROVE", reviewer="claude"
        )
        valid_review = {
            "state": "APPROVED",
            "commit_id": head_sha,
            "user": {"id": 2, "login": "reviewer-app[bot]"},
            "body": f"{pr_body}{format_review_attestation_marker(sig)}\n",
        }
        unsigned_review = {
            "state": "APPROVED",
            "commit_id": head_sha,
            "user": {"id": 2, "login": "reviewer-app[bot]"},
            "body": pr_body,
        }
        ok_unsigned, msg_unsigned = verify_two_team_sod_for_mr(
            mr, commit_authors=["codex"], head_sha=head_sha, reviews=[unsigned_review],
            hmac_secret=secret, repo="org/repo", pr_number=12,
        )
        self.assertFalse(ok_unsigned)
        self.assertIn("attestation", msg_unsigned)

        ok_signed, msg_signed = verify_two_team_sod_for_mr(
            mr, commit_authors=["codex"], head_sha=head_sha, reviews=[valid_review],
            hmac_secret=secret, repo="org/repo", pr_number=12,
        )
        self.assertTrue(ok_signed, msg_signed)

    def test_submit_independent_bot_review_fail_closed_and_signed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = DevKitConfig(repo_root=root, github_repo="org/repo")
            art = root / "artifacts" / "mr-review.json"
            art.parent.mkdir(parents=True, exist_ok=True)
            head_sha = "d" * 40
            fake = _FakeReviewClient()

            # Non-completed fails closed
            art.write_text(json.dumps({"commit_sha": head_sha, "reviewer_model": "claude", "p1_count": 0, "review": {"status": "error", "omitted_files_count": 0}}), encoding="utf-8")
            r1 = submit_independent_bot_review(cfg, pr_number=7, gh_client=fake)
            self.assertFalse(r1["submitted"])
            self.assertEqual(fake.submitted, [])

            # P1 > 0 fails closed
            art.write_text(json.dumps({"commit_sha": head_sha, "reviewer_model": "claude", "p1_count": 1, "review": {"status": "completed", "omitted_files_count": 0}}), encoding="utf-8")
            r2 = submit_independent_bot_review(cfg, pr_number=7, gh_client=fake)
            self.assertFalse(r2["submitted"])

            # Omitted files > 0 fails closed
            art.write_text(json.dumps({"commit_sha": head_sha, "reviewer_model": "claude", "p1_count": 0, "review": {"status": "completed", "omitted_files_count": 2}}), encoding="utf-8")
            r3 = submit_independent_bot_review(cfg, pr_number=7, gh_client=fake)
            self.assertFalse(r3["submitted"])

            # Completed + 0 P1 + 0 omitted submits signed approval
            art.write_text(json.dumps({"commit_sha": head_sha, "reviewer_model": "claude", "p1_count": 0, "omitted_files_count": 0, "review": {"status": "completed", "omitted_files_count": 0}}), encoding="utf-8")
            r4 = submit_independent_bot_review(cfg, pr_number=7, gh_client=fake, env={"AI_DEVKIT_REVIEW_HMAC_SECRET": "sec-xyz"})
            self.assertTrue(r4["submitted"])
            self.assertTrue(r4["signed"])
            self.assertEqual(len(fake.submitted), 1)
            ok_v, _ = verify_review_attestation(
                str(fake.submitted[0]["body"]), "sec-xyz", repo="org/repo", pr_number=7, head_sha=head_sha, verdict="APPROVE", reviewer="claude"
            )
            self.assertTrue(ok_v)

    def test_two_team_review_template_security_invariants(self) -> None:
        tmpl = (REPO_ROOT / "ai_devkit" / "templates" / "github_two_team_review.yml.tmpl").read_text(encoding="utf-8")
        rendered = tmpl.format(default_branch="main", github_runner="ubuntu-latest")
        live_review = (REPO_ROOT / ".github" / "workflows" / "two-team-review.yml").read_text(encoding="utf-8")
        self.assertEqual(rendered, live_review)
        self.assertIn("pull-requests: write", rendered)
        self.assertIn("contents: read", rendered)
        self.assertNotIn("contents: write", rendered)
        self.assertIn("ref: main", rendered)
        self.assertIn("PYTHONSAFEPATH=1", rendered)
        self.assertIn("python -P -m ai_devkit ci mr-review", rendered)
        self.assertIn("python -P -m ai_devkit ci submit-bot-review", rendered)
        self.assertIn("GITHUB_WORKSPACE", rendered)
        self.assertIn("trusted-ai-devkit", rendered)
        self.assertIn("rm -rf .ai-devkit.yml .ai-devkit.yaml .ai-devkit.json", rendered)
        self.assertIn('OUT_FILE="${RUNNER_TEMP:-/tmp}/two-team-mr-review.json"', rendered)
        self.assertIn('rm -f "${OUT_FILE}"', rendered)
        self.assertGreaterEqual(rendered.count("ai_devkit.__file__"), 3)
        self.assertNotIn("artifacts/mr-review.json", rendered)
        self.assertNotIn("PYTHONPATH=${PWD}", rendered)
        self.assertIn("tools/ci/_devkit_loader.py --ensure --print-path", rendered)
        self.assertIn("AI_DEVKIT_ALLOW_DEV_VERSION", rendered)
        self.assertIn("submit-bot-review", rendered)
        # Ensure zero `${{ github.event.* }}` inside run: blocks
        for block in re.split(r"(?m)^\s*run:\s*", rendered)[1:]:
            snippet = block.split("\n      - ", 1)[0]
            self.assertNotIn("github.event.", snippet)

        mq_tmpl = (REPO_ROOT / "ai_devkit" / "templates" / "github_merge_queue.yml.tmpl").read_text(encoding="utf-8")
        mq_rendered = mq_tmpl.format(default_branch="main", github_runner="ubuntu-latest")
        mq_live = (REPO_ROOT / ".github" / "workflows" / "pr-merge-queue-and-radar.yml").read_text(encoding="utf-8")
        self.assertEqual(mq_rendered, mq_live)
        for needle in (
            "fetch-depth: 0",
            "github.event_name != 'workflow_run' || github.event.workflow_run.head_repository.full_name == github.repository",
            "_assert_outside_ws",
            "PYTHONSAFEPATH=1",
            "trusted-ai-devkit",
            "ai_devkit.__file__",
            "python -P -m ai_devkit ci merge-queue",
            "python -P -m ai_devkit ci multica-notify",
        ):
            self.assertIn(needle, mq_rendered)
        self.assertNotIn("PYTHONPATH=${PWD}", mq_rendered)
        self.assertNotIn('PYTHONPATH: "."', mq_rendered)
        for block in re.split(r"(?m)^\s*run:\s*", mq_rendered)[1:]:
            snippet = block.split("\n      - ", 1)[0]
            self.assertNotIn("github.event.", snippet)


if __name__ == "__main__":
    unittest.main()
