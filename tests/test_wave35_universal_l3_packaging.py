"""Tests for Wave 3.5: universal L3 two-team delivery skill, `--l3` init preset & workflow loader parity."""
from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest
from unittest import mock

from ai_devkit import __version__
from ai_devkit.cli import main as cli_main
from ai_devkit.config import load_config
from ai_devkit.forge import github_app
from ai_devkit.gates.engine import run_gates
from ai_devkit.onboard import check_repo_ssot
from ai_devkit.scaffold import init_repository

REPO_ROOT = Path(__file__).resolve().parents[1]


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True)


class UniversalL3PackagingTests(unittest.TestCase):
    def test_init_l3_preset_bootstraps_complete_passing_github_repo(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "fresh-svc"
            root.mkdir()
            _git(root, "init", "-b", "main")
            _git(root, "config", "user.email", "t@example.org")
            _git(root, "config", "user.name", "Tester")

            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cli_main(
                    ["init", str(root), "--name", "fresh-svc", "--slug", "acme/fresh-svc", "--forge", "github", "--l3"]
                )
            self.assertEqual(rc, 0)
            res = json.loads(buf.getvalue())
            self.assertTrue(res["ok"])
            self.assertTrue(res["l3"])

            cfg_txt = (root / ".ai-devkit.yml").read_text(encoding="utf-8")
            self.assertIn("require_two_team_review: true", cfg_txt)
            self.assertIn("auto_tier2_two_team: true", cfg_txt)
            loader_path = root / "tools" / "ci" / "_devkit_loader.py"
            self.assertTrue(loader_path.is_file())
            self.assertIn(f'PINNED_DEVKIT_VERSION = "{__version__}"', loader_path.read_text(encoding="utf-8"))

            for rel in (
                ".agents/skills/two-team-delivery/SKILL.md",
                ".agents/skills/ai-autopilot/SKILL.md",
                ".agents/skills/github-pr-delivery/SKILL.md",
                ".agents/skills/verify-repo/SKILL.md",
                ".agents/skills/incident-evolution/SKILL.md",
                ".github/workflows/ci.yml",
                ".github/workflows/pr-hygiene.yml",
                ".github/workflows/pr-merge-queue-and-radar.yml",
                ".github/workflows/scheduled-flywheel.yml",
                ".github/workflows/multica-triage-relay.yml",
            ):
                self.assertTrue((root / rel).is_file(), rel)

            _git(root, "add", "-A")
            _git(root, "commit", "-m", "chore: bootstrap L3\n\nAI-Author-Model: gemini\nWork-Item: FRESH-1")

            cfg = load_config(root)
            self.assertTrue(cfg.require_two_team_review)
            self.assertTrue(cfg.auto_tier2_two_team)
            clean_env = {
                k: v for k, v in os.environ.items() if k != "CI" and not k.startswith(("GITHUB_", "GITLAB_", "CI_", "AI_DEVKIT_"))
            }
            with mock.patch.dict(os.environ, clean_env, clear=True):
                rep = run_gates(cfg)
                self.assertTrue(rep["ok"], rep)
                ssot = check_repo_ssot(cfg)
                self.assertTrue(all(item["status"] == "PASS" for item in ssot), ssot)

    def test_init_default_keeps_l3_flags_off_and_includes_skill(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "std-svc"
            init_repository(root, project_name="std-svc", forge="gitlab")
            cfg = load_config(root)
            self.assertFalse(cfg.require_two_team_review)
            self.assertFalse(cfg.auto_tier2_two_team)
            self.assertFalse((root / "tools" / "ci" / "_devkit_loader.py").exists())
            self.assertTrue((root / ".agents" / "skills" / "two-team-delivery" / "SKILL.md").is_file())

    def test_github_workflow_templates_wire_edited_and_pinned_loader(self):
        templates = (
            "ai_devkit/templates/github_ci.yml.tmpl",
            "ai_devkit/templates/github_merge_queue.yml.tmpl",
            "ai_devkit/templates/github_flywheel.yml.tmpl",
            "ai_devkit/templates/github_pr_hygiene.yml.tmpl",
        )
        for rel in templates:
            rendered = (REPO_ROOT / rel).read_text(encoding="utf-8").format(
                default_branch="main", github_runner="ubuntu-latest"
            )
            self.assertIn("tools/ci/_devkit_loader.py --ensure", rendered, rel)
            self.assertIn("AI_DEVKIT_ALLOW_DEV_VERSION", rendered, rel)
            self.assertIn("1|true|yes|on", rendered, rel)
            for run_block in re.findall(r"run:\s*\|?\n((?:[ ]{10,}.*\n)+)", rendered):
                self.assertNotIn("${{ github.event.", run_block, rel)

        mq = (REPO_ROOT / "ai_devkit/templates/github_merge_queue.yml.tmpl").read_text(encoding="utf-8").format(
            default_branch="main", github_runner="ubuntu-latest"
        )
        self.assertIn("edited", mq)
        self.assertIn("github.event.action != 'edited'", mq)
        self.assertIn("AI_DEVKIT_AUTO_TIER2_TWO_TEAM", mq)

        fly = (REPO_ROOT / "ai_devkit/templates/github_flywheel.yml.tmpl").read_text(encoding="utf-8").format(
            default_branch="main", github_runner="ubuntu-latest"
        )
        self.assertIn("LANGFUSE_OTEL_HOST", fly)

    def test_bundled_skills_agents_tmpl_and_generic_app_default(self):
        skill = (REPO_ROOT / "ai_devkit/templates/skills/two-team-delivery/SKILL.md").read_text(encoding="utf-8")
        for needle in (
            "Independent-Reviewer",
            "Review-Verdict",
            "APPROVE",
            "Tier-2",
            "Tier-3",
            "ai-devkit evolution record",
            "ai-devkit worktree-gc",
        ):
            self.assertIn(needle, skill)
        self.assertNotIn("uni-ai", skill.lower())
        self.assertNotIn("UNI_", skill)

        agents_tmpl = (REPO_ROOT / "ai_devkit/templates/AGENTS.md.tmpl").read_text(encoding="utf-8")
        self.assertLessEqual(len(agents_tmpl.splitlines()), 120)
        self.assertIn("two-team-delivery", agents_tmpl)

        self.assertEqual(github_app.build_app_manifest_guide()["name"], "ai-devkit-devops-app")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli_main(["github", "app-manifest"])
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(buf.getvalue())["name"], "ai-devkit-devops-app")


if __name__ == "__main__":
    unittest.main()
