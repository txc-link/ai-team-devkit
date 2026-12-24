"""Unit and security regression tests for GitLabClient & GitLab Bot HMAC SoD parity."""
from __future__ import annotations

import io
import json
from pathlib import Path
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

from ai_devkit.cli import main as cli_main
from ai_devkit.ci.mr_review_publish import submit_independent_bot_review
from ai_devkit.config import DevKitConfig
from ai_devkit.forge.github_app import format_review_attestation_marker, sign_review_attestation, verify_review_attestation
from ai_devkit.forge.gitlab_client import GitLabClient, is_gitlab_project_bot, normalize_gitlab_mr
from ai_devkit.gates.two_team_sod import resolve_canonical_review_repo, verify_two_team_sod_for_mr


class _FakeGitLabClient(GitLabClient):
    """In-memory stub overriding transport methods to verify GitLabClient logic without network."""

    def __init__(self, project_id: str | int = "group/sub/app", *, api_url: str = "https://gitlab.example/api/v4") -> None:
        super().__init__(project_id, "glpat-stub", api_url=api_url)
        self.calls: list[tuple[str, str, dict | None]] = []
        self.responses: dict[tuple[str, str], object] = {}
        self.paginated: dict[str, list[dict]] = {}

    def req(self, method: str, path: str, body: dict | None = None):  # type: ignore[override]
        self.calls.append((method, path, body))
        if (method, path) in self.responses:
            return self.responses[(method, path)]
        for (m, pfx), val in self.responses.items():
            if m == method and path.startswith(pfx):
                return val
        return {}

    def req_paginated(self, path: str, *, per_page: int = 100, max_pages: int = 10):  # type: ignore[override]
        self.calls.append(("PAGINATED", path, None))
        for pfx, val in self.paginated.items():
            if path.startswith(pfx):
                return list(val)
        return []


class GitLabClientAndBotSodTests(unittest.TestCase):
    def test_project_path_encoding_and_mr_normalization(self) -> None:
        gl = _FakeGitLabClient("org/team/service")
        self.assertEqual(gl.encoded_project_id, "org%2Fteam%2Fservice")
        self.assertTrue(is_gitlab_project_bot("project_42_bot_a1b2c3"))
        self.assertTrue(is_gitlab_project_bot("group_7_bot"))
        self.assertFalse(is_gitlab_project_bot("alice"))

        mr = normalize_gitlab_mr({
            "iid": 19,
            "sha": "a" * 40,
            "title": "Draft: feat(api): add handler",
            "description": "body text",
            "source_branch": "feat/api",
            "target_branch": "main",
            "author": {"id": 11, "username": "project_42_bot_abc"},
            "web_url": "https://gitlab.example/org/service/-/merge_requests/19",
        })
        self.assertEqual(mr["number"], 19)
        self.assertTrue(mr["draft"])
        self.assertEqual(mr["head"], {"sha": "a" * 40, "ref": "feat/api"})
        self.assertEqual(mr["base"], {"ref": "main"})
        self.assertEqual(mr["user"]["type"], "Bot")

    def test_client_files_commits_threads_reviews_and_pipeline_status(self) -> None:
        gl = _FakeGitLabClient("42")
        gl.paginated["projects/42/merge_requests/5/diffs"] = [
            {"new_path": "a.py", "old_path": "a.py"},
            {"new_path": "a.py", "old_path": "a.py"},
            {"new_path": "", "old_path": "removed.py"},
        ]
        self.assertEqual(gl.list_pr_files(5), ["a.py", "removed.py"])

        gl.paginated["projects/42/merge_requests/5/commits"] = [
            {"id": "1" * 40, "message": "feat: x\n\nAI-Author-Model: codex", "parent_ids": ["0" * 40]},
            {"id": "2" * 40, "message": "Merge main", "parent_ids": ["1" * 40, "3" * 40]},
        ]
        commits = gl.list_pr_commits(5)
        self.assertEqual(len(commits[0]["parents"]), 1)
        self.assertEqual(len(commits[1]["parents"]), 2)

        gl.paginated["projects/42/merge_requests/5/discussions"] = [
            {"id": "d1", "notes": [{"system": False, "resolvable": True, "resolved": False}]},
            {"id": "d2", "notes": [{"system": False, "resolvable": True, "resolved": True}]},
            {"id": "d3", "notes": [{"system": False, "resolvable": False, "resolved": False}]},
        ]
        threads = gl.list_review_threads(5)
        self.assertEqual(len(threads), 2)
        self.assertFalse(threads[0]["isResolved"])
        self.assertTrue(threads[1]["isResolved"])

        sha = "b" * 40
        gl.paginated["projects/42/merge_requests/5/notes"] = [
            {"id": 10, "system": True, "body": "Review-Verdict: APPROVE"},
            {
                "id": 11,
                "system": False,
                "updated_at": "2026-12-24T01:00:00Z",
                "author": {"id": 99, "username": "project_42_bot_rev"},
                "body": f"- Independent-Reviewer: claude\n- Review-Verdict: APPROVE\n- Reviewed-SHA: {sha}\n",
            },
        ]
        revs = gl.list_pr_reviews(5)
        self.assertEqual(len(revs), 1)
        self.assertEqual(revs[0]["state"], "APPROVED")
        self.assertEqual(revs[0]["commit_id"], sha)
        self.assertEqual(revs[0]["user"]["type"], "Bot")

        gl.responses[("GET", "projects/42/pipelines?ref=main")] = [{"id": 77, "status": "failed", "sha": sha, "web_url": "https://gitlab.example/p/77"}]
        gl.paginated["projects/42/pipelines/77/jobs"] = [
            {"id": 1, "name": "unit-tests", "status": "failed", "allow_failure": False},
            {"id": 2, "name": "advisory", "status": "failed", "allow_failure": True},
        ]
        st = gl.get_commit_check_status("main")
        self.assertEqual(st["status"], "failed")
        self.assertEqual(len(st["failed_jobs"]), 1)
        self.assertEqual(st["failed_jobs"][0]["name"], "unit-tests")

    def test_client_pr_issue_labels_and_review_submission(self) -> None:
        gl = _FakeGitLabClient("42")
        gl.responses[("GET", "projects/42/merge_requests?state=opened&source_branch=ai%2Frevert-deadbeef")] = []
        gl.responses[("POST", "projects/42/merge_requests")] = {"iid": 88, "web_url": "https://gitlab.example/mr/88"}
        created = gl.create_or_update_pr(source_branch="ai/revert-deadbeef", target_branch="main", title="revert: rollback deadbeef", body="details", draft=True)
        self.assertEqual(created["iid"], 88)
        self.assertEqual(created["action"], "created")
        post_call = [c for c in gl.calls if c[0] == "POST" and c[1] == "projects/42/merge_requests"][0]
        self.assertTrue(str(post_call[2]["title"]).startswith("Draft: "))

        self.assertTrue(gl.set_pr_labels(88, current_labels=["Tier-2"], add="revert"))
        gl.paginated["projects/42/issues?state=opened"] = [{"iid": 3, "description": "<!-- marker-1 -->", "web_url": "https://gitlab.example/i/3"}]
        existing = gl.create_or_find_issue(title="Advisory", body="<!-- marker-1 -->", dedup_marker="<!-- marker-1 -->")
        self.assertEqual(existing["action"], "existing")
        self.assertEqual(existing["iid"], 3)

        gl.responses[("POST", "projects/42/merge_requests/88/notes")] = {"id": 501}
        sub = gl.submit_pr_review(88, event="APPROVE", body="ok", commit_id="c" * 40, approve_mr=True)
        self.assertEqual(sub["id"], 501)
        self.assertTrue(sub["approved"])

    def test_gitlab_submit_bot_review_and_sod_hmac_roundtrip_and_security(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = DevKitConfig(
                repo_root=root,
                forge_provider="gitlab",
                project_slug="org/app",
                gitlab_project_id="42",
                gitlab_api_url="https://gitlab.example/api/v4",
                strict_reviewer_identity=True,
                trusted_review_actors=("project_42_bot_rev",),
            )
            self.assertEqual(resolve_canonical_review_repo(cfg), "org/app")

            art = root / "artifacts" / "mr-review.json"
            art.parent.mkdir(parents=True, exist_ok=True)
            head_sha = "e" * 40
            patch_id = "f" * 40
            art.write_text(
                json.dumps({
                    "commit_sha": head_sha,
                    "patch_id": patch_id,
                    "reviewer_model": "claude",
                    "p1_count": 0,
                    "review": {"status": "completed", "omitted_files_count": 0},
                }),
                encoding="utf-8",
            )

            # Fail-closed: MUST NEVER fall back to general GITLAB_TOKEN or CI_JOB_TOKEN
            no_rev_tok = submit_independent_bot_review(
                cfg,
                pr_number=19,
                forge="gitlab",
                env={"GITLAB_TOKEN": "general-tok", "CI_JOB_TOKEN": "job-tok", "AI_DEVKIT_REVIEW_HMAC_SECRET": "sec-gl"},
            )
            self.assertFalse(no_rev_tok["submitted"])
            self.assertIn("reviewer bot token", no_rev_tok["reason"].lower())

            # Signed submission via GitLabClient
            fake_gl = _FakeGitLabClient("42")
            fake_gl.responses[("POST", "projects/42/merge_requests/19/notes")] = {"id": 777}
            res = submit_independent_bot_review(
                cfg,
                pr_number=19,
                forge="gitlab",
                gitlab_client=fake_gl,
                env={"AI_DEVKIT_REVIEW_HMAC_SECRET": "sec-gl"},
            )
            self.assertTrue(res["submitted"])
            self.assertEqual(res["forge"], "gitlab")
            self.assertTrue(res["signed"])
            note_calls = [c for c in fake_gl.calls if c[0] == "POST" and c[1].endswith("/merge_requests/19/notes")]
            self.assertEqual(len(note_calls), 1)
            posted_body = str(note_calls[0][2]["body"])

            # Verify signed MR note passes two_team_sod on GitLab-only config (github_repo="")
            mr = {"iid": 19, "sha": head_sha, "description": "no manual trailers", "author": {"id": 1, "username": "codex-author"}}
            note_comment = {"author": {"id": 2, "username": "project_42_bot_rev"}, "body": posted_body}
            ok, msg = verify_two_team_sod_for_mr(
                mr,
                commit_authors=["codex"],
                cfg=cfg,
                head_sha=head_sha,
                comments=[note_comment],
                env={"AI_DEVKIT_REVIEW_HMAC_SECRET": "sec-gl"},
            )
            self.assertTrue(ok, msg)

            # Rebase-safe patch_id verification succeeds on new head SHA
            ok_rebased, msg_rebased = verify_two_team_sod_for_mr(
                {**mr, "sha": "9" * 40},
                commit_authors=["codex"],
                cfg=cfg,
                head_sha="9" * 40,
                patch_id=patch_id,
                comments=[note_comment],
                env={"AI_DEVKIT_REVIEW_HMAC_SECRET": "sec-gl"},
            )
            self.assertTrue(ok_rebased, msg_rebased)

            # Cross-repo replay rejected
            ok_replay, _ = verify_two_team_sod_for_mr(
                mr,
                commit_authors=["codex"],
                cfg=cfg,
                head_sha=head_sha,
                comments=[note_comment],
                repo="org/other",
                env={"AI_DEVKIT_REVIEW_HMAC_SECRET": "sec-gl"},
            )
            self.assertFalse(ok_replay)

            # Untrusted actor rejected
            ok_untrusted, _ = verify_two_team_sod_for_mr(
                mr,
                commit_authors=["codex"],
                cfg=cfg,
                head_sha=head_sha,
                comments=[{"author": {"id": 3, "username": "random-user"}, "body": posted_body}],
                env={"AI_DEVKIT_REVIEW_HMAC_SECRET": "sec-gl"},
            )
            self.assertFalse(ok_untrusted)

            # CLI --forge gitlab --mr dry-run roundtrip
            buf = io.StringIO()
            with patch.dict("os.environ", {"AI_DEVKIT_REVIEW_HMAC_SECRET": "sec-gl"}, clear=False):
                with redirect_stdout(buf):
                    rc = cli_main([
                        "--repo", str(root), "ci", "submit-bot-review",
                        "--forge", "gitlab", "--mr", "19", "--project-id", "42",
                        "--repo-slug", "org/app", "--artifact", str(art), "--dry-run",
                    ])
            self.assertEqual(rc, 0)
            parsed = json.loads(buf.getvalue())
            self.assertTrue(parsed["dry_run"])
            self.assertEqual(parsed["forge"], "gitlab")
            self.assertTrue(parsed["signed"])
            ok_cli_sig, _ = verify_review_attestation(
                parsed["body"], "sec-gl", repo="org/app", pr_number=19, head_sha=head_sha, verdict="APPROVE", reviewer="claude"
            )
            self.assertTrue(ok_cli_sig)


if __name__ == "__main__":
    unittest.main()
