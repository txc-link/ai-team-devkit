from __future__ import annotations

import base64
from pathlib import Path
import subprocess
import tempfile
import unittest

from ai_devkit.acceptance import (
    HoldoutConfig,
    build_isolated_command,
    parse_holdout_config,
    run_holdout_acceptance,
    validate_holdout_config,
)
from ai_devkit.config import load_config


def _init_git_repo(path: Path, files: dict[str, str]) -> None:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", str(path)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(path), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(path), "config", "user.name", "T"], check=True)
    for rel, content in files.items():
        fp = path / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(content, encoding="utf-8")
    subprocess.run(["git", "-C", str(path), "add", "."], check=True)
    subprocess.run(["git", "-C", str(path), "commit", "-m", "init"], check=True, capture_output=True)


class TestHoldoutRunner(unittest.TestCase):
    def test_validation_and_isolated_command(self) -> None:
        self.assertEqual(parse_holdout_config(None).enabled, False)
        bad = HoldoutConfig(enabled=True, repo="https://user:secret@example.com/org/h.git", ref="-bad", mount_path="../out", runner="bad")
        errs = validate_holdout_config(bad)
        self.assertIn("invalid_mount_path", errs)
        self.assertIn("invalid_ref", errs)
        self.assertIn("repo_url_must_not_embed_credentials", errs)
        self.assertIn("invalid_runner", errs)

        cmd = build_isolated_command(Path("/tmp/h"), HoldoutConfig(enabled=True, repo="org/h", runner="python"))
        self.assertIn("-I", cmd)
        self.assertIn("--rootdir=/tmp/h", cmd)
        self.assertIn("no:cacheprovider", " ".join(cmd))

    def test_isolates_poisoned_conftest_and_detects_broken_contract(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "target"
            holdout = root / "holdout"
            _init_git_repo(
                target,
                {
                    "conftest.py": "raise RuntimeError('poisoned conftest should never load')\n",
                    "app.py": "VALUE = 1\n",
                },
            )
            _init_git_repo(
                holdout,
                {
                    "test_contract.py": (
                        "import os, pathlib, unittest\n"
                        "class ContractTest(unittest.TestCase):\n"
                        "    def test_value(self):\n"
                        "        src = (pathlib.Path(os.environ['HOLDOUT_TARGET_ROOT']) / 'app.py').read_text()\n"
                        "        self.assertIn('VALUE = 42', src)\n"
                    )
                },
            )
            cfg = HoldoutConfig(enabled=True, repo=str(holdout), ref="HEAD", mount_path=".holdout", runner="unittest")
            broken = run_holdout_acceptance(target, cfg, allow_local_repo=True)
            self.assertFalse(broken.ok)
            self.assertEqual(broken.status, "failed")
            self.assertNotIn("poisoned", broken.stderr_excerpt)

            (target / "app.py").write_text("VALUE = 42\n", encoding="utf-8")
            passed = run_holdout_acceptance(target, cfg, allow_local_repo=True)
            self.assertTrue(passed.ok)
            self.assertEqual(passed.status, "passed")

    def test_checkout_failure_fail_closed_and_scrubs_token(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "target"
            target.mkdir()
            secret = "ghp_supersecret12345"
            b64 = base64.b64encode(f"x-access-token:{secret}".encode("utf-8")).decode("ascii")
            cfg = HoldoutConfig(enabled=True, repo="file:///nonexistent/holdout.git", ref="main", runner="unittest")
            res = run_holdout_acceptance(target, cfg, token=secret, allow_local_repo=True)
            self.assertFalse(res.ok)
            self.assertNotIn(secret, res.error)
            self.assertNotIn(b64, res.error)

    def test_config_parsing_and_template_format(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / ".ai-devkit.yml").write_text(
                "project:\n  name: demo\nacceptance:\n  holdout:\n    enabled: true\n    repo: org/demo-holdout\n    ref: v1\n    runner: python\n",
                encoding="utf-8",
            )
            cfg = load_config(repo)
            self.assertTrue(cfg.acceptance_holdout.get("enabled"))
            self.assertEqual(cfg.acceptance_holdout.get("repo"), "org/demo-holdout")

        tmpl = (Path(__file__).resolve().parents[1] / "ai_devkit" / "templates" / "github_holdout_acceptance.yml.tmpl").read_text(encoding="utf-8")
        rendered = tmpl.format(default_branch="main", github_runner="ubuntu-latest")
        self.assertIn("HOLDOUT_READ_TOKEN", rendered)
        self.assertIn("permissions:\n  contents: read", rendered)


if __name__ == "__main__":
    unittest.main()
