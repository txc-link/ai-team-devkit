"""Tests for v2 dual-forge env/client helpers, tier_policy SSOT, parallel gates, and GitHub scaffolding."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from ai_devkit import tier_policy
from ai_devkit.config import DevKitConfig, load_config, parse_simple_yaml
from ai_devkit.forge.env import (
    append_github_step_summary,
    detect_forge,
    normalize_repo_slug,
    resolve_change_context,
    resolve_github_base_sha,
    resolve_github_pr_description,
)
from ai_devkit.forge.github import _aggregate_check_runs, is_github_bot, normalize_pr
from ai_devkit.gates import anti_cheat, mr_hygiene
from ai_devkit.gates.engine import run_gates
from ai_devkit.scaffold import init_repository


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True)
    return proc.stdout.strip()


class ForgeAndTierPolicyTests(unittest.TestCase):
    def test_detect_forge_and_change_context_dual_mode(self):
        self.assertEqual(detect_forge(env={"GITHUB_ACTIONS": "true"}), "github")
        self.assertEqual(detect_forge(env={"GITLAB_CI": "true"}), "gitlab")
        self.assertEqual(detect_forge(env={"MYAPP_FORGE": "github"}, env_prefix="MYAPP"), "github")
        self.assertEqual(normalize_repo_slug("https://github.com/Acme/Repo.git"), "acme/repo")
        self.assertEqual(normalize_repo_slug("git@gitlab.example.com:team/svc.git"), "team/svc")

        ctx = resolve_change_context(
            env={
                "GITHUB_EVENT_NAME": "pull_request",
                "GITHUB_PR_NUMBER": "12",
                "GITHUB_PR_TITLE": "Draft: test",
                "GITHUB_HEAD_REF": "feat/x",
                "GITHUB_BASE_REF": "main",
                "GITHUB_REPOSITORY": "acme/demo",
                "GITHUB_PR_LABELS": "tier:2,mq:ready",
            }
        )
        self.assertEqual(ctx["forge"], "github")
        self.assertTrue(ctx["is_change_request"])
        self.assertTrue(ctx["draft"])
        self.assertEqual(ctx["labels"], ["tier:2", "mq:ready"])
        self.assertEqual(ctx["web_url"], "https://github.com/acme/demo/pull/12")

    def test_github_event_helpers_and_step_summary(self):
        import json

        with tempfile.TemporaryDirectory() as tmp:
            ev_path = Path(tmp) / "event.json"
            ev_path.write_text(
                json.dumps({"pull_request": {"base": {"sha": "abc123def456"}, "body": "event body"}}),
                encoding="utf-8",
            )
            env = {"GITHUB_EVENT_PATH": str(ev_path)}
            self.assertEqual(resolve_github_base_sha(env), "abc123def456")
            self.assertEqual(resolve_github_base_sha({**env, "GITHUB_PR_BASE_SHA": "override999"}), "override999")
            self.assertEqual(resolve_github_pr_description(env), "event body")
            self.assertEqual(resolve_github_pr_description({**env, "GITHUB_PR_BODY": ""}), "")

            summary = Path(tmp) / "summary.md"
            self.assertFalse(append_github_step_summary("### ok", {}))
            self.assertTrue(append_github_step_summary("### ok", {"GITHUB_STEP_SUMMARY": str(summary)}))
            self.assertEqual(summary.read_text(encoding="utf-8"), "### ok\n\n")

    def test_normalize_pr_and_check_run_aggregation(self):
        pr = normalize_pr(
            {
                "number": 7,
                "title": "feat: add parser",
                "state": "open",
                "draft": False,
                "head": {"ref": "feat/p", "sha": "abc12345"},
                "base": {"ref": "main", "sha": "def67890"},
                "user": {"id": 1, "login": "alice", "type": "User"},
                "labels": [{"name": "mq:ready"}],
                "mergeable_state": "dirty",
                "reactions": {"+1": 2},
            }
        )
        self.assertEqual(pr["iid"], 7)
        self.assertTrue(pr["has_conflicts"])
        self.assertEqual(pr["upvotes"], 2)
        self.assertFalse(is_github_bot(pr["author"]))
        self.assertTrue(is_github_bot({"login": "dependabot[bot]", "type": "Bot"}))

        pipe = _aggregate_check_runs(
            [
                {"id": 1, "name": "gates-and-tests", "status": "completed", "conclusion": "success"},
                {"id": 2, "name": "pr-ai-review", "status": "completed", "conclusion": "failure"},
            ],
            sha="abc12345",
        )
        self.assertEqual(pipe["status"], "success")

    def test_tier_policy_prevents_template_self_poisoning(self):
        cfg = DevKitConfig(repo_root=Path("."), tier3_auth_paths=("src/core/identity.py",))
        self.assertEqual(tier_policy.classify_files_tier(["docs/a.md", "tests/test_auth.py"], cfg), "Tier-1")
        self.assertEqual(tier_policy.classify_files_tier(["src/service.py"], cfg), "Tier-2")
        self.assertEqual(tier_policy.classify_files_tier(["src/core/identity.py"], cfg), "Tier-3")
        self.assertEqual(tier_policy.classify_files_tier([".github/workflows/ci.yml"], cfg), "Tier-3")
        self.assertEqual(tier_policy.classify_files_tier([".ai-devkit.yml"], cfg), "Tier-3")
        self.assertEqual(tier_policy.classify_files_tier([".ai-devkit.yaml"], cfg), "Tier-3")
        self.assertEqual(tier_policy.classify_files_tier([".ai-devkit.json"], cfg), "Tier-3")
        self.assertEqual(tier_policy.classify_files_tier(["package-lock.json"], cfg), "Tier-3")

        # Default template placeholders and unchecked checkboxes MUST NOT self-poison into Tier-3.
        mr_tpl = {
            "labels": [],
            "description": (
                "- **Risk Tier**: `<Tier-1 | Tier-2 | Tier-3>`\n"
                "## Tier-3 必填补充\n"
                "- [ ] Tier-3（单向门）\n"
            ),
        }
        self.assertEqual(tier_policy.classify_mr_tier(mr_tpl, ["docs/guide.md"], cfg), "Tier-1")

        mr_explicit = {"labels": [], "description": "- **风险分级（Risk Tier）**: `Tier-3`\n"}
        self.assertEqual(tier_policy.classify_mr_tier(mr_explicit, ["docs/guide.md"], cfg), "Tier-3")

    def test_config_v2_fields_and_nested_yaml(self):
        sample = """
forge:
  provider: "github"
github:
  repo: "acme/demo"
  runner: "self-hosted"
ci:
  reuse_domains:
    backend: ["src/", "tests/"]
  npm_registry: "https://registry.npmmirror.com"
gates:
  workers: 2
  custom_gates:
    - name: "custom-ok"
      command: "python3 -c 'print(1)'"
review:
  domain_contracts:
    - name: "sql-guard"
      path_prefixes: ["migrations/"]
      prompt: "Check reversible downgrade."
"""
        parsed = parse_simple_yaml(sample)
        self.assertEqual(parsed["ci"]["reuse_domains"]["backend"], ["src/", "tests/"])
        self.assertEqual(parsed["gates"]["custom_gates"][0]["name"], "custom-ok")
        self.assertEqual(parsed["review"]["domain_contracts"][0]["name"], "sql-guard")

    def test_github_scaffold_and_parallel_custom_gate_engine(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _git(root, "init", "-b", "main")
            _git(root, "config", "user.email", "t@example.com")
            _git(root, "config", "user.name", "T")

            res = init_repository(root, project_name="gh-demo", forge="github", github_repo="acme/gh-demo")
            self.assertEqual(res["forge"], "github")
            self.assertTrue((root / ".github" / "workflows" / "ci.yml").is_file())
            self.assertTrue((root / ".github" / "labels.yml").is_file())
            self.assertTrue((root / ".agents" / "skills" / "github-pr-delivery" / "SKILL.md").is_file())
            self.assertFalse((root / ".gitlab-ci.yml").exists())
            ci_yml = (root / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
            self.assertIn("${{ vars.AI_DEVKIT_CI_RUNNER || 'ubuntu-latest' }}", ci_yml)

            _git(root, "add", "-A")
            _git(root, "commit", "-m", "init\n\nAI-Author-Model: gemini\nWork-Item: TASK-1")
            cfg = load_config(root)
            cfg.custom_gates = [{"name": "echo-ok", "command": ["python3", "-c", "print('ok')"]}]
            clean_env = {
                k: v for k, v in os.environ.items() if not k.startswith(("GITHUB_", "GITLAB_", "CI_", "AI_DEVKIT_"))
            }
            with mock.patch.dict(os.environ, clean_env, clear=True):
                report = run_gates(cfg, workers=2)
            self.assertTrue(report["ok"], report)
            self.assertEqual(report["workers"], 2)
            self.assertTrue(any(g["rule_id"] == "echo-ok" and g["ok"] for g in report["gates"]))

    def test_anti_cheat_and_mr_hygiene_fail_closed_in_shallow_pr(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _git(root, "init", "-b", "main")
            _git(root, "config", "user.email", "t@example.com")
            _git(root, "config", "user.name", "T")
            init_repository(root, project_name="demo", forge="github")
            _git(root, "add", "-A")
            _git(root, "commit", "-m", "init\n\nAI-Author-Model: gemini\nWork-Item: TASK-1")
            cfg = load_config(root)

            env_backup = {k: os.environ.pop(k, None) for k in ("GITHUB_PR_NUMBER", "GITHUB_PR_BASE_SHA", "CI_MERGE_REQUEST_IID")}
            try:
                os.environ["GITHUB_PR_NUMBER"] = "5"
                os.environ["GITHUB_PR_BASE_SHA"] = "deadbeefdeadbeefdeadbeefdeadbeefdeadbeef"
                ok_ac, msg_ac = anti_cheat.check(cfg)
                self.assertFalse(ok_ac)
                self.assertIn("fail-closed", msg_ac)
                ok_mh, msg_mh = mr_hygiene.check(cfg)
                self.assertFalse(ok_mh)
                self.assertIn("fail-closed", msg_mh)
            finally:
                for k, v in env_backup.items():
                    if v is not None:
                        os.environ[k] = v
                    else:
                        os.environ.pop(k, None)


if __name__ == "__main__":
    unittest.main()
