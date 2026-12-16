"""Tests for Skill mirroring, env-var-only MetaMCP sync, and zero-internal-leak hygiene."""
from __future__ import annotations

import json
from pathlib import Path
import re
import tempfile
import unittest

from ai_devkit.config import load_config
from ai_devkit.onboard import sync_client_skills, sync_local_mcp_clients
from ai_devkit.scaffold import init_repository

PROJECT_ROOT = Path(__file__).resolve().parents[1]


class OnboardAndHygieneTests(unittest.TestCase):
    def test_skill_mirror_and_zero_plaintext_secret_mcp_sync(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            init_repository(
                root,
                project_name="demo",
                metamcp_url="http://metamcp.example.local:18315",
            )
            cfg = load_config(root)

            res = sync_client_skills(cfg)
            self.assertTrue(all(r["status"] == "PASS" for r in res), res)
            self.assertTrue((root / ".claude" / "skills" / "ai-autopilot" / "SKILL.md").is_file())
            self.assertTrue((root / ".cursor" / "skills" / "ai-autopilot" / "SKILL.md").is_file())

            fake_codex = root / "home" / ".codex" / "config.toml"
            mcp_res = sync_local_mcp_clients(cfg, codex_config_path=fake_codex)
            self.assertTrue(all(r["status"] == "PASS" for r in mcp_res), mcp_res)

            cursor_cfg = json.loads((root / ".cursor" / "mcp.json").read_text(encoding="utf-8"))
            srv = cursor_cfg["mcpServers"]["demo-mcp"]
            self.assertEqual(srv["url"], "http://metamcp.example.local:18315/mcp/demo-readonly")
            self.assertEqual(srv["headers"]["Authorization"], "Bearer ${env:METAMCP_API_KEY}")

            codex_txt = fake_codex.read_text(encoding="utf-8")
            self.assertIn("[mcp_servers.demo_mcp]", codex_txt)
            self.assertIn('bearer_token_env_var = "METAMCP_API_KEY"', codex_txt)
            # Never creates or mutates any T3 settings.json.
            self.assertEqual(list(root.rglob("settings.json")), [])

    def test_devkit_repo_contains_zero_hardcoded_internal_ips_or_company_slugs(self):
        forbidden = (
            re.compile(r"10\.103\.\d+\.\d+"),
            re.compile(r"192\.168\.\d+\.\d+"),
            re.compile(r"2e84f149-553b-408d-9a80-42b5b355a5e0"),
            re.compile(r"\bunistip\b", re.I),
            re.compile(r"\bgep-stack-poc\b", re.I),
        )
        leaks: list[str] = []
        for fp in PROJECT_ROOT.rglob("*"):
            if not fp.is_file() or ".git" in fp.parts or "__pycache__" in fp.parts:
                continue
            if fp.name == Path(__file__).name:
                continue
            txt = fp.read_text(encoding="utf-8", errors="ignore")
            for pat in forbidden:
                if pat.search(txt):
                    leaks.append(f"{fp.relative_to(PROJECT_ROOT)} matched {pat.pattern}")
        self.assertEqual(leaks, [], f"Found hardcoded internal references: {leaks}")


if __name__ == "__main__":
    unittest.main()
