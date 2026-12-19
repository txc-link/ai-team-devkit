"""Tests for Mode A/B routing, cross-project isolation, T3 Code WIP mirroring & Git hooks."""
from __future__ import annotations

from pathlib import Path
import subprocess
import tempfile
import unittest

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


if __name__ == "__main__":
    unittest.main()
