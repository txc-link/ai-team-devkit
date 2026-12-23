"""Tests for Issue #31: multi-stack CI rendering & generic web_smoke_qa."""
from __future__ import annotations

import io
from contextlib import redirect_stdout
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from ai_devkit.ci import frontend_smoke_qa
from ai_devkit.cli import main as cli_main
from ai_devkit.config import load_config
from ai_devkit.scaffold import init_repository


class MultiStackAndWebSmokeTests(unittest.TestCase):
    def test_init_non_python_stacks_render_ci_and_starter_gates(self) -> None:
        cases = (
            ("node", "npm test", "tsc-typecheck", "setup-node@v4"),
            ("go", "go test ./...", "go-vet", "setup-go@v5"),
            ("rust", "cargo test", "cargo-clippy", "cargo clippy --all-targets"),
        )
        for stack, test_cmd, gate_name, expected_ci in cases:
            with self.subTest(stack=stack), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                res = init_repository(root, project_name=f"demo-{stack}", forge="github", stacks=[stack], profile="l3-lite")
                self.assertTrue(res["ok"])
                cfg = load_config(root)
                self.assertEqual(cfg.project_stacks, (stack,))
                self.assertEqual(cfg.ci_test_command, test_cmd)
                self.assertEqual([g["name"] for g in cfg.custom_gates], [gate_name])
                ci_yml = (root / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
                self.assertIn(expected_ci, ci_yml)
                self.assertNotIn("python -m unittest discover", ci_yml)

    def test_run_web_smoke_qa_supports_custom_start_cmd_and_health_url(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / ".ai-devkit.yml").write_text(
                "\n".join([
                    "project:",
                    '  name: "web-demo"',
                    "forge:",
                    '  provider: "github"',
                    "ci:",
                    "  web_smoke:",
                    '    dir: "."',
                    '    routes: ["/", "/health"]',
                    '    start_cmd: "node server.js --port {port}"',
                    '    health_url: "http://127.0.0.1:{port}/health"',
                ]) + "\n",
                encoding="utf-8",
            )
            cfg = load_config(root)
            fake_proc = mock.MagicMock()
            fake_results = [{"route": "/", "status": 200, "durationMs": 50, "consoleErrors": [], "pageErrors": [], "screenshot": "home.png", "ok": True}]
            with (
                mock.patch.object(frontend_smoke_qa, "start_next_server", return_value=fake_proc) as p_start,
                mock.patch.object(frontend_smoke_qa, "wait_http_ready", return_value=True) as p_wait,
                mock.patch.object(frontend_smoke_qa, "run_playwright_routes", return_value=fake_results),
                redirect_stdout(io.StringIO()),
            ):
                rc = frontend_smoke_qa.run_web_smoke_qa(cfg, port=4123, output_dir=str(root / "out"), post_comment=False)
            self.assertEqual(rc, 0)
            self.assertEqual(p_start.call_args.kwargs["start_cmd"], ["node", "server.js", "--port", "4123"])
            self.assertEqual(p_wait.call_args.args[0], "http://127.0.0.1:4123/health")
            fake_proc.terminate.assert_called_once()

    def test_cli_web_smoke_qa_alias_dry_run(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli_main([
                "ci", "web-smoke-qa",
                "--start-cmd", "node app.js {port}",
                "--health-url", "http://127.0.0.1:{port}/ready",
                "--routes", "/,/about",
                "--dry-run",
            ])
        self.assertEqual(rc, 0)
        out = buf.getvalue()
        self.assertIn("/about", out)
        self.assertIn("ai-devkit-qa-smoke", out)


if __name__ == "__main__":
    unittest.main()
