"""Tests for YAML/env config loading and end-to-end `ai-devkit init` repository bootstrap."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from ai_devkit.cli import main as cli_main
from ai_devkit.config import load_config, parse_simple_yaml
from ai_devkit.gates.engine import run_gates
from ai_devkit.onboard import check_repo_ssot
from ai_devkit.scaffold import init_repository


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True)


class ConfigAndScaffoldTests(unittest.TestCase):
    def test_parse_simple_yaml_handles_nested_dicts_lists_and_inline_arrays(self):
        sample = """
# comment line
project:
  name: "demo-app"
  slug: "acme/demo-app"
  work_item_prefix: "DEMO"
gates:
  max_file_lines: 600
  enabled: ["file_sizes", "repo_hygiene"]
  boundary_rules:
    - name: "core-no-web"
      source_prefix: "packages/core/"
      forbidden_prefixes: ["web.", "ui."]
"""
        parsed = parse_simple_yaml(sample)
        self.assertEqual(parsed["project"]["name"], "demo-app")
        self.assertEqual(parsed["gates"]["max_file_lines"], 600)
        self.assertEqual(parsed["gates"]["enabled"], ["file_sizes", "repo_hygiene"])
        self.assertEqual(parsed["gates"]["boundary_rules"][0]["name"], "core-no-web")
        self.assertEqual(parsed["gates"]["boundary_rules"][0]["forbidden_prefixes"], ["web.", "ui."])

    def test_parse_simple_yaml_handles_quoted_colon_keys(self):
        sample = """
review:
  author_family_overrides:
    codex: "deepseek"
    pi: "deepseek"
  bot_routing:
    "bot:codex": "uni-ai-codex-worker"
    'bot:pi': "uni-ai-pi-bot"
"""
        parsed = parse_simple_yaml(sample)
        self.assertEqual(parsed["review"]["bot_routing"]["bot:codex"], "uni-ai-codex-worker")
        self.assertEqual(parsed["review"]["bot_routing"]["bot:pi"], "uni-ai-pi-bot")
        self.assertEqual(parsed["review"]["author_family_overrides"]["codex"], "deepseek")

    def test_env_prefix_takes_priority_over_generic_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            init_repository(root, project_name="alpha-svc", project_slug="acme/alpha-svc", multica_url="http://default:18300")
            cfg = load_config(root)
            url, ws, tok = cfg.resolve_multica_auth(
                env={
                    "MULTICA_URL": "http://generic:18300",
                    "ALPHA_SVC_MULTICA_URL": "http://scoped:18300",
                    "MULTICA_WORKSPACE_ID": "ws-generic",
                    "ALPHA_SVC_MULTICA_WORKSPACE_ID": "ws-scoped",
                    "MULTICA_TOKEN": "tok-generic",
                    "ALPHA_SVC_MULTICA_TOKEN": "tok-scoped",
                }
            )
            self.assertEqual((url, ws, tok), ("http://scoped:18300", "ws-scoped", "tok-scoped"))

    def test_init_repository_bootstraps_clean_git_repo_and_passes_all_gates_and_onboard(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _git(root, "init", "-b", "main")
            _git(root, "config", "user.email", "dev@example.com")
            _git(root, "config", "user.name", "Dev")

            res = init_repository(
                root,
                project_name="demo-platform",
                project_slug="acme/demo-platform",
                work_item_prefix="DEMO",
                gitlab_host="gitlab.example.com",
                gitlab_project_id="77",
                multica_url="http://multica.example.local:18300",
                metamcp_url="http://metamcp.example.local:18315",
            )
            self.assertTrue(res["ok"])
            self.assertTrue((root / ".ai-devkit.yml").is_file())
            self.assertTrue((root / "AGENTS.md").is_file())
            self.assertTrue((root / ".gitlab-ci.yml").is_file())
            self.assertTrue((root / ".agents" / "skills" / "ai-autopilot" / "SKILL.md").is_file())
            self.assertTrue((root / "tools" / "evolution" / "ledger.jsonl").is_file())

            _git(root, "add", "-A")
            _git(root, "commit", "-m", "chore: init devkit\n\nAI-Author-Model: gemini\nWork-Item: DEMO-1")

            cfg = load_config(root)
            clean_env = {
                k: v for k, v in os.environ.items() if not k.startswith(("GITHUB_", "GITLAB_", "CI_", "AI_DEVKIT_"))
            }
            with mock.patch.dict(os.environ, clean_env, clear=True):
                report = run_gates(cfg)
                self.assertTrue(report["ok"], report)
                ssot = check_repo_ssot(cfg)
                self.assertTrue(all(item["status"] == "PASS" for item in ssot), ssot)

                # CLI entrypoint works end-to-end on the bootstrapped repository.
                self.assertEqual(cli_main(["--repo", str(root), "gates", "--format", "agent"]), 0)
                self.assertEqual(cli_main(["--repo", str(root), "onboard"]), 0)

    def test_init_repository_github_scaffolds_relay_and_passes_gates(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _git(root, "init", "-b", "main")
            _git(root, "config", "user.email", "dev@example.com")
            _git(root, "config", "user.name", "Dev")

            res = init_repository(
                root,
                project_name="gh-demo",
                project_slug="acme/gh-demo",
                work_item_prefix="GHD",
                forge="github",
                github_repo="acme/gh-demo",
            )
            self.assertTrue(res["ok"])
            self.assertTrue((root / ".github" / "workflows" / "multica-triage-relay.yml").is_file())
            self.assertTrue((root / ".github" / "workflows" / "pr-hygiene.yml").is_file())
            pr_tpl = (root / ".github" / "PULL_REQUEST_TEMPLATE.md").read_text(encoding="utf-8")
            self.assertIn("Independent-Reviewer", pr_tpl)
            self.assertIn("Review-Verdict", pr_tpl)
            agents_lines = (root / "AGENTS.md").read_text(encoding="utf-8").splitlines()
            self.assertLessEqual(len(agents_lines), 120)

            _git(root, "add", "-A")
            _git(root, "commit", "-m", "chore: init github devkit\n\nAI-Author-Model: gemini\nWork-Item: GHD-1")

            cfg = load_config(root)
            clean_env = {
                k: v for k, v in os.environ.items() if not k.startswith(("GITHUB_", "GITLAB_", "CI_", "AI_DEVKIT_"))
            }
            with mock.patch.dict(os.environ, clean_env, clear=True):
                report = run_gates(cfg)
                self.assertTrue(report["ok"], report)
                ssot = check_repo_ssot(cfg)
                self.assertTrue(all(item["status"] == "PASS" for item in ssot), ssot)


if __name__ == "__main__":
    unittest.main()
