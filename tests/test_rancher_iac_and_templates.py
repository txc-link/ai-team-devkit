"""Tests for v2.1 GitHub templates, label SSOT, and sanitized Rancher IaC manifests."""
from __future__ import annotations

from pathlib import Path
import re
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]


class RancherIaCAndTemplatesTests(unittest.TestCase):
    def test_github_labels_and_template_parity(self):
        tmpl = (REPO_ROOT / "ai_devkit" / "templates" / "github_labels.yml.tmpl").read_text(encoding="utf-8")
        repo_labels = (REPO_ROOT / ".github" / "labels.yml").read_text(encoding="utf-8")
        for lbl in ("bot:codex", "bot:pi", "bot:claude", "ai:fixing", "ai:fix-failed", "tier3:approved", "mq:ready"):
            self.assertIn(f'name: "{lbl}"', tmpl)
            self.assertIn(f'name: "{lbl}"', repo_labels)

    def test_rancher_templates_contain_zero_secrets_or_private_hosts(self):
        rancher_dir = REPO_ROOT / "deploy" / "rancher"
        files = sorted(p for p in rancher_dir.rglob("*") if p.is_file())
        self.assertGreaterEqual(len(files), 6)
        forbidden = (
            ("private_ip_10", re.compile(r"\b10\.103\.")),
            ("private_ip_192", re.compile(r"\b192\.168\.")),
            ("personal_domain", re.compile(r"sleepnow\.top", re.I)),
            ("personal_home", re.compile(r"/Users/")),
            ("secret_sk", re.compile(r"\bsk-[A-Za-z0-9]{16,}")),
            ("secret_ghp", re.compile(r"\bghp_[A-Za-z0-9]{16,}")),
            ("secret_pat", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{16,}")),
        )
        for fp in files:
            txt = fp.read_text(encoding="utf-8")
            for name, pat in forbidden:
                self.assertIsNone(pat.search(txt), f"{fp} matched forbidden pattern {name}")


    def test_workflows_and_templates_supply_chain_hardening(self):
        expected_sha = "fa0500f6b7e41d28791ebc680f5dd9899cd42b58629218a5f041efa899151a8e"
        ci_yml = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        ci_tmpl_raw = (REPO_ROOT / "ai_devkit" / "templates" / "github_ci.yml.tmpl").read_text(encoding="utf-8")
        ci_tmpl = ci_tmpl_raw.format(default_branch="main", github_runner="ubuntu-latest")
        for text in (ci_yml, ci_tmpl):
            self.assertIn(expected_sha, text)
            self.assertIn("sha256sum -c -", text)
            self.assertIn("failure|cancelled|timed_out", text)
            self.assertNotIn("--forge support pending PR #7", text)
        self.assertIn("github.event.pull_request.head.repo.full_name == github.repository", ci_tmpl)
        self.assertEqual(ci_tmpl.count("head.repo.full_name == github.repository"), 2)

        rel_yml = (REPO_ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
        self.assertIn("permissions:\n  contents: read", rel_yml)
        self.assertIn("permissions:\n      contents: write", rel_yml)
        self.assertIn("setuptools wheel", rel_yml)
        self.assertIn("devkit-release-smoke", rel_yml)
        self.assertIn("SHA256SUMS.txt", rel_yml)

        mq_yml = (REPO_ROOT / ".github" / "workflows" / "pr-merge-queue-and-radar.yml").read_text(encoding="utf-8")
        mq_tmpl_raw = (REPO_ROOT / "ai_devkit" / "templates" / "github_merge_queue.yml.tmpl").read_text(encoding="utf-8")
        mq_tmpl = mq_tmpl_raw.format(default_branch="main", github_runner="ubuntu-latest")
        for text in (mq_yml, mq_tmpl):
            self.assertIn('"ai:fix-failed"', text)
            self.assertIn("github.event.action == 'labeled'", text)
            self.assertNotIn("--help 2>&1 | grep -q -- '--no-dispatch-fixes'", text)

        dockerfile = (REPO_ROOT / "deploy" / "rancher" / "arc" / "Dockerfile.arc-runner").read_text(encoding="utf-8")
        self.assertIn("setuptools wheel build", dockerfile)
        self.assertIn("gitleaks version", dockerfile)
        self.assertIn("COPY gh /usr/local/bin/gh", dockerfile)
        self.assertIn("gh --version", dockerfile)
        self.assertIn("ai_devkit.__version__ == os.environ['AI_DEVKIT_VERSION']", dockerfile)

        build_wf = (REPO_ROOT / ".github" / "workflows" / "build-rancher-images.yml").read_text(encoding="utf-8")
        self.assertIn("permissions:\n  contents: read", build_wf)
        self.assertNotIn("sleepnow.top", build_wf)
        self.assertIsNone(re.search(r"run:.*\$\{\{\s*inputs\.", build_wf, re.S))
        for run_block in re.findall(r"run:\s*\|?\n((?:[ ]{10,}.*\n)+)", build_wf):
            self.assertNotIn("${{ inputs.", run_block)

    def test_v221_backport_templates_relay_and_pr_cadence(self):
        ci_yml = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        ci_tmpl_raw = (REPO_ROOT / "ai_devkit" / "templates" / "github_ci.yml.tmpl").read_text(encoding="utf-8")
        ci_tmpl = ci_tmpl_raw.format(default_branch="main", github_runner="ubuntu-latest")
        for text in (ci_yml, ci_tmpl):
            self.assertIn("github.event.pull_request.draft != true", text)
        self.assertIn("multica-kb-sync:", ci_tmpl)
        self.assertIn("python -m ai_devkit kb-sync sync-git", ci_tmpl)

        mq_tmpl_raw = (REPO_ROOT / "ai_devkit" / "templates" / "github_merge_queue.yml.tmpl").read_text(encoding="utf-8")
        mq_tmpl = mq_tmpl_raw.format(default_branch="main", github_runner="ubuntu-latest")
        self.assertIn("converted_to_draft", mq_tmpl)
        self.assertIn("multica-notify --forge github --pipeline-status success", mq_tmpl)

        relay_tmpl_raw = (REPO_ROOT / "ai_devkit" / "templates" / "github_multica_triage_relay.yml.tmpl").read_text(
            encoding="utf-8"
        )
        relay_rendered = relay_tmpl_raw.format(default_branch="main", github_runner="ubuntu-latest")
        relay_wf = (REPO_ROOT / ".github" / "workflows" / "multica-triage-relay.yml").read_text(encoding="utf-8")
        self.assertEqual(relay_rendered, relay_wf)
        self.assertIn("permissions:\n  contents: read", relay_wf)
        self.assertIn("MULTICA_TRIAGE_WEBHOOK_URL", relay_wf)
        self.assertIn("github.event.workflow_run.event == 'push'", relay_wf)
        self.assertIn("github.event.workflow_run.head_repository.full_name == github.repository", relay_wf)
        self.assertIn("%{http_code}", relay_wf)
        for run_block in re.findall(r"run:\s*\|?\n((?:[ ]{10,}.*\n)+)", relay_wf):
            self.assertNotIn("${{ github.event.", run_block)

        agents_tmpl = (REPO_ROOT / "ai_devkit" / "templates" / "AGENTS.md.tmpl").read_text(encoding="utf-8")
        autopilot_skill = (
            REPO_ROOT / "ai_devkit" / "templates" / "skills" / "ai-autopilot" / "SKILL.md"
        ).read_text(encoding="utf-8")
        for text in (agents_tmpl, autopilot_skill):
            self.assertIn("Tier A", text)
            self.assertIn("Tier B", text)
            self.assertIn("Tier C", text)


if __name__ == "__main__":
    unittest.main()
