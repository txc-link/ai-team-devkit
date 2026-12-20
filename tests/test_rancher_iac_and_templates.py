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


if __name__ == "__main__":
    unittest.main()
