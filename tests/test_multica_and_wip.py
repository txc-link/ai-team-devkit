"""Tests for Mode A/B routing, cross-project isolation, T3 Code WIP mirroring & Git hooks."""
from __future__ import annotations

from pathlib import Path
import subprocess
import tempfile
import unittest

from unittest import mock

from ai_devkit.ci import multica_notify
from ai_devkit.config import DevKitConfig
from ai_devkit.multica import (
    HOOK_BLOCK_START,
    LOCAL_WORKTREE_MARKER,
    branch_marker,
    build_local_wip_card_payload,
    classify_execution_mode,
    find_existing_branch_card,
    format_agent_ready_description,
    install_wip_git_hooks,
    normalize_repo_slug,
    verify_repo_project_identity,
)


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True)


class MulticaAndWipTests(unittest.TestCase):
    def setUp(self):
        self.cfg = DevKitConfig(
            repo_root=Path("."),
            project_name="demo",
            project_slug="acme/demo",
            gitlab_project_id="42",
            work_item_prefix="DEMO",
        )

    def test_mode_a_vs_mode_b_deterministic_routing(self):
        # Tier-3 keyword forces Mode A even when background requested.
        t3 = classify_execution_mode(
            self.cfg,
            title="Add Alembic migration for tokens",
            tier="Tier-2",
            background_requested=True,
            multica_configured=True,
        )
        self.assertEqual((t3["mode"], t3["tier"]), ("mode_a", "Tier-3"))

        # Exceeding diff cap forces Mode A.
        big = classify_execution_mode(
            self.cfg,
            title="Large refactor",
            tier="Tier-2",
            estimated_files=12,
            background_requested=True,
            multica_configured=True,
        )
        self.assertEqual(big["mode"], "mode_a")

        # Clean bounded background Tier-1/2 routes to Mode B when token configured.
        mb = classify_execution_mode(
            self.cfg,
            title="Add unit tests for parser",
            tier="Tier-1",
            scope="tests/",
            estimated_files=2,
            estimated_lines=90,
            background_requested=True,
            multica_configured=True,
        )
        self.assertEqual(mb["mode"], "mode_b")

        # Without token falls back gracefully to Mode A.
        no_tok = classify_execution_mode(
            self.cfg,
            title="Add unit tests",
            tier="Tier-1",
            background_requested=True,
            multica_configured=False,
        )
        self.assertEqual(no_tok["mode"], "mode_a")

    def test_project_isolation_guard_rejects_foreign_repo(self):
        self.assertEqual(normalize_repo_slug("git@gitlab.example.com:Acme/Demo.git"), "acme/demo")
        self.assertEqual(normalize_repo_slug("https://github.com/acme/demo.git"), "acme/demo")

        ok, slug = verify_repo_project_identity(self.cfg, remote_url_override="git@gitlab.example.com:acme/demo.git")
        self.assertTrue(ok)
        self.assertEqual(slug, "acme/demo")

        bad, msg = verify_repo_project_identity(self.cfg, remote_url_override="git@gitlab.example.com:other/repo.git")
        self.assertFalse(bad)
        self.assertIn("Project isolation violation", msg)

        dual_cfg = DevKitConfig(
            repo_root=Path("."),
            project_slug="acme/demo",
            github_repo="acme-gh/demo",
            allowed_slugs=("mirror/demo",),
            tier3_patterns=("migrations/",),
            tier3_text_keywords=("alembic", "oidc"),
        )
        self.assertTrue(verify_repo_project_identity(dual_cfg, remote_url_override="https://github.com/acme-gh/demo.git")[0])
        self.assertTrue(verify_repo_project_identity(dual_cfg, remote_url_override="https://gitlab.example.com/mirror/demo.git")[0])
        self.assertFalse(verify_repo_project_identity(dual_cfg, remote_url_override="https://github.com/other/repo.git")[0])
        kw_res = classify_execution_mode(
            dual_cfg, title="Update OIDC callback", tier="Tier-2", background_requested=True, multica_configured=True
        )
        self.assertEqual((kw_res["mode"], kw_res["tier"]), ("mode_a", "Tier-3"))

    def test_wip_card_payload_and_branch_lookup_plus_mr_promotion_detection(self):
        payload = build_local_wip_card_payload(
            self.cfg,
            branch="feat/new-parser",
            worktree_name="t3-1234",
            head_sha="abcdef123456",
            subject="feat: parse yaml arrays",
            ahead=2,
            dirty=1,
            harness="t3-code",
        )
        self.assertEqual(payload["status"], "in_progress")
        self.assertNotIn("assignee_id", payload)
        self.assertIn(branch_marker("feat/new-parser", "42"), payload["description"])
        self.assertIn(LOCAL_WORKTREE_MARKER, payload["description"])
        self.assertIn("[WIP] feat/new-parser", payload["title"])

        issues = [
            {"id": "1", "identifier": "DEMO-10", "description": payload["description"], "status": "in_progress"},
            {
                "id": "2",
                "identifier": "DEMO-11",
                "description": f"<!-- gitlab-mr-mirror:42:99 -->\n{branch_marker('feat/promoted', '42')}",
                "status": "in_review",
            },
        ]
        found_wip, is_mr_1 = find_existing_branch_card(issues, "feat/new-parser", project_id="42")
        self.assertEqual(found_wip["id"], "1")
        self.assertFalse(is_mr_1)

        found_mr, is_mr_2 = find_existing_branch_card(issues, "feat/promoted", project_id="42")
        self.assertEqual(found_mr["id"], "2")
        self.assertTrue(is_mr_2)

        desc = format_agent_ready_description(
            self.cfg, scope="src/parser.py", io_contract="Parse YAML", assertions=["pytest -q"], tier="Tier-1"
        )
        self.assertIn("ai-devkit gates --format agent", desc)
        self.assertIn("Tier-1", desc)

    def test_git_wip_hooks_install_idempotently_and_uninstall_cleanly(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _git(root, "init", "-b", "main")
            installed = install_wip_git_hooks(root)
            self.assertEqual(installed, ["installed:post-checkout", "installed:post-commit"])
            hook_path = root / ".git" / "hooks" / "post-commit"
            content1 = hook_path.read_text(encoding="utf-8")
            self.assertEqual(content1.count(HOOK_BLOCK_START), 1)

            # Second install stays idempotent.
            install_wip_git_hooks(root)
            self.assertEqual(hook_path.read_text(encoding="utf-8").count(HOOK_BLOCK_START), 1)

            # Uninstall cleans up completely.
            removed = install_wip_git_hooks(root, uninstall=True)
            self.assertEqual(removed, ["removed:post-checkout", "removed:post-commit"])
            self.assertFalse(hook_path.exists())

    def test_v21_multica_notify_github_unassigned_mirror_and_merge_done(self):
        cfg = DevKitConfig(
            repo_root=Path("."),
            project_name="demo",
            github_repo="acme/demo",
            forge_provider="github",
            work_item_prefix="DEMO",
        )
        calls: list[tuple[str, str, dict]] = []

        def _fake_mc(url, tok, ws, method, path, body=None):
            calls.append((method, path, body or {}))
            if method == "POST":
                return {"identifier": "DEMO-99"}
            return {}

        with (
            mock.patch.object(multica_notify, "fetch_all_issues", return_value=[]),
            mock.patch.object(multica_notify, "multica_request", side_effect=_fake_mc),
        ):
            res = multica_notify.sync_ci_event_to_multica(
                cfg,
                forge="github",
                pr_number=14,
                mr_title="feat: mirror github pr",
                mr_url="https://github.com/acme/demo/pull/14",
                source_branch="feat/gh",
                pipeline_status="success",
                env={
                    "GITHUB_REPOSITORY": "acme/demo",
                    "AI_DEVKIT_MULTICA_URL": "https://mc.example",
                    "AI_DEVKIT_MULTICA_WORKSPACE_ID": "ws-1",
                    "AI_DEVKIT_MULTICA_TOKEN": "tok",
                },
            )
        self.assertEqual(res["action"], "created")
        self.assertEqual(res["status"], "in_review")
        self.assertNotIn("assignee_id", calls[0][2])
        self.assertNotIn("assignee_type", calls[0][2])
        self.assertTrue(calls[0][2]["title"].startswith("[PR #14]"))
        self.assertIn("<!-- github-pr-mirror:acme/demo:14 -->", calls[0][2]["description"])

        # Default branch merge success transitions existing card to `done`.
        existing = [
            {
                "id": "id-14",
                "identifier": "DEMO-99",
                "title": "[PR #14] feat: mirror github pr",
                "description": calls[0][2]["description"],
                "status": "in_review",
            }
        ]
        calls.clear()
        with (
            mock.patch.object(multica_notify, "fetch_all_issues", return_value=existing),
            mock.patch.object(multica_notify, "multica_request", side_effect=_fake_mc),
        ):
            res_done = multica_notify.sync_ci_event_to_multica(
                cfg,
                forge="github",
                pr_number=14,
                source_branch="main",
                pipeline_status="success",
                is_default_branch_merge=True,
                env={
                    "GITHUB_REPOSITORY": "acme/demo",
                    "AI_DEVKIT_MULTICA_URL": "https://mc.example",
                    "AI_DEVKIT_MULTICA_WORKSPACE_ID": "ws-1",
                    "AI_DEVKIT_MULTICA_TOKEN": "tok",
                },
            )
        self.assertEqual(res_done["action"], "updated")
        self.assertEqual(res_done["status"], "done")
        self.assertEqual(calls[0][0], "PUT")
        self.assertEqual(calls[0][2]["status"], "done")

    def test_v221_merge_commit_pr_resolution_closed_cancel_and_fix_cascade(self):
        cfg = DevKitConfig(
            repo_root=Path("."), project_name="demo", github_repo="acme/demo",
            forge_provider="github", work_item_prefix="DEMO",
        )
        mc_env = {
            "GITHUB_REPOSITORY": "acme/demo",
            "AI_DEVKIT_MULTICA_URL": "https://mc.example",
            "AI_DEVKIT_MULTICA_WORKSPACE_ID": "ws-1",
            "AI_DEVKIT_MULTICA_TOKEN": "tok",
        }
        existing = [
            {
                "id": "pr-14", "identifier": "DEMO-14", "title": "[PR #14] feat: demo",
                "description": "<!-- github-pr-mirror:acme/demo:14 -->\nbody", "status": "in_review",
            },
            {
                "id": "fix-14", "identifier": "DEMO-15", "title": "[Fix-review] PR #14",
                "description": "<!-- ai-devkit-fix-review:acme/demo:14:abc12345 -->\nfix", "status": "in_review",
            },
        ]
        calls: list[tuple[str, str, dict]] = []

        def _fake_mc(url, tok, ws, method, path, body=None):
            calls.append((method, path, body or {}))
            return {}

        with (
            mock.patch.object(multica_notify, "fetch_all_issues", return_value=existing),
            mock.patch.object(multica_notify, "multica_request", side_effect=_fake_mc),
        ):
            res = multica_notify.sync_ci_event_to_multica(
                cfg, forge="github", source_branch="main",
                commit_message="Merge pull request #14 from acme/feat-demo",
                pipeline_status="success", is_default_branch_merge=True, env=mc_env,
            )
        self.assertEqual(res["identifier"], "DEMO-14")
        self.assertEqual(res["status"], "done")
        self.assertEqual(res["cascaded_fix_cards"], ["DEMO-15"])
        self.assertEqual([c[1] for c in calls], ["/api/issues/pr-14", "/api/issues/fix-14"])
        self.assertTrue(all(c[2]["status"] == "done" for c in calls))

        # Closed unmerged PR event transitions both PR mirror and fix sub-card to cancelled.
        self.assertEqual(
            multica_notify.compute_board_status(
                is_default_branch_merge=False, is_draft=False, pipeline_status="success",
                pr_state="closed", is_merged=False,
            ),
            "cancelled",
        )
        # Reconciler moves stale merged PR + fix card to done and draft open PR to in_progress.
        rec_issues = existing + [
            {
                "id": "pr-16", "identifier": "DEMO-16", "title": "[PR #16] draft",
                "description": "<!-- github-pr-mirror:acme/demo:16 -->", "status": "in_review",
            }
        ]
        fake_gh = mock.Mock(repo="acme/demo")
        fake_gh.get_pull_request.side_effect = lambda n: (
            {"state": "closed", "merged_at": "2026-12-20T00:00:00Z", "draft": False}
            if n == 14 else {"state": "open", "merged_at": None, "draft": True}
        )
        calls.clear()
        with (
            mock.patch.object(multica_notify, "fetch_all_issues", return_value=rec_issues),
            mock.patch.object(multica_notify, "multica_request", side_effect=_fake_mc),
        ):
            rec = multica_notify.reconcile_multica_board(cfg, fake_gh, env=mc_env)
        self.assertEqual(rec["checked"], 3)
        self.assertEqual(len(rec["updated"]), 3)
        self.assertEqual(
            {u["identifier"]: u["to"] for u in rec["updated"]},
            {"DEMO-14": "done", "DEMO-15": "done", "DEMO-16": "in_progress"},
        )


if __name__ == "__main__":
    unittest.main()
