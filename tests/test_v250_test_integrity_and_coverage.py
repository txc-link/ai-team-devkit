"""Unit and integration tests for Issue #28: Test-Integrity Ratchet & Diff-Scoped Coverage."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from ai_devkit.config import DevKitConfig, load_config
from ai_devkit.gates import anti_cheat
from ai_devkit.gates.test_integrity import (
    check_test_diff_integrity,
    count_non_test_deleted_lines,
    evaluate_diff_coverage,
    extract_added_lines_by_file,
    is_test_file,
    parse_coverage_report,
)


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True)
    return proc.stdout.strip()


class TestIntegrityAndCoverageTests(unittest.TestCase):
    def test_is_test_file_multi_stack(self) -> None:
        self.assertTrue(is_test_file("tests/test_app.py"))
        self.assertTrue(is_test_file("pkg/foo_test.go"))
        self.assertTrue(is_test_file("src/utils.test.ts"))
        self.assertTrue(is_test_file("src/views/Login.spec.tsx"))
        self.assertTrue(is_test_file("src/main/AppTest.java"))
        self.assertTrue(is_test_file("src/main/AppTest.kt"))
        self.assertFalse(is_test_file("ai_devkit/gates/anti_cheat.py"))
        self.assertFalse(is_test_file("src/service.ts"))

    def test_unreasoned_skip_blocked_and_ticketed_skip_allowed(self) -> None:
        bad_diff = "\n".join(
            [
                "diff --git a/tests/test_auth.py b/tests/test_auth.py",
                "--- a/tests/test_auth.py",
                "+++ b/tests/test_auth.py",
                "@@ -1,2 +1,4 @@",
                " import unittest",
                "+@unittest.skip('flaky')",
                " class AuthTest(unittest.TestCase):",
                "     pass",
            ]
        )
        errs = check_test_diff_integrity(bad_diff)
        self.assertEqual(len(errs), 1)
        self.assertIn("@unittest.skip", errs[0])

        good_diff = "\n".join(
            [
                "diff --git a/tests/test_auth.py b/tests/test_auth.py",
                "--- a/tests/test_auth.py",
                "+++ b/tests/test_auth.py",
                "@@ -1,2 +1,4 @@",
                " import unittest",
                "+@unittest.skip(reason='blocked by upstream bug DEVKIT-28')",
                " class AuthTest(unittest.TestCase):",
                "     pass",
            ]
        )
        self.assertEqual(check_test_diff_integrity(good_diff), [])

        js_good_diff = "\n".join(
            [
                "diff --git a/web/login.test.ts b/web/login.test.ts",
                "--- a/web/login.test.ts",
                "+++ b/web/login.test.ts",
                "@@ -1,2 +1,4 @@",
                "+// temporarily skipped for #42",
                "+it.skip('renders captcha', () => {})",
            ]
        )
        self.assertEqual(check_test_diff_integrity(js_good_diff), [])

    def test_net_assertion_drop_ratchet(self) -> None:
        diff = "\n".join(
            [
                "diff --git a/tests/test_calc.py b/tests/test_calc.py",
                "--- a/tests/test_calc.py",
                "+++ b/tests/test_calc.py",
                "@@ -1,5 +1,2 @@",
                " def test_math(self):",
                "-    self.assertEqual(add(1, 2), 3)",
                "-    self.assertEqual(add(2, 3), 5)",
                "+    pass",
            ]
        )
        errs = check_test_diff_integrity(diff, non_test_deleted_lines=0)
        self.assertTrue(any("net assertion drop of 2" in e for e in errs))
        # Allowed when corresponding source code was deleted
        self.assertEqual(check_test_diff_integrity(diff, non_test_deleted_lines=3), [])

    def test_coverage_parsers_python_lcov_go(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "app.py").write_text("a = 1\nb = 2\nc = 3\n", encoding="utf-8")
            (root / "web.ts").write_text("export const x = 1;\nexport const y = 2;\n", encoding="utf-8")
            (root / "pkg").mkdir()
            (root / "pkg" / "svc.go").write_text("package pkg\nfunc F() {}\n", encoding="utf-8")

            py_cov = root / "coverage.json"
            py_cov.write_text(
                json.dumps({"files": {"app.py": {"executed_lines": [1, 2], "missing_lines": [3]}}}),
                encoding="utf-8",
            )
            py_map = parse_coverage_report(py_cov, root)
            ok, msg, stats = evaluate_diff_coverage({"app.py": {1, 2, 3}}, py_map, min_pct=60.0)
            self.assertTrue(ok, msg)
            self.assertEqual(stats["covered"], 2)
            self.assertEqual(stats["measurable"], 3)
            ok_fail, msg_fail, _ = evaluate_diff_coverage({"app.py": {1, 2, 3}}, py_map, min_pct=80.0)
            self.assertFalse(ok_fail)
            self.assertIn("66.7%", msg_fail)

            lcov_cov = root / "lcov.info"
            lcov_cov.write_text(f"SF:{root / 'web.ts'}\nDA:1,3\nDA:2,0\nend_of_record\n", encoding="utf-8")
            lcov_map = parse_coverage_report(lcov_cov, root)
            ok_lcov, _, stats_lcov = evaluate_diff_coverage({"web.ts": {1, 2}}, lcov_map, min_pct=50.0)
            self.assertTrue(ok_lcov)
            self.assertEqual(stats_lcov["pct"], 50.0)

            go_cov = root / "cover.out"
            go_cov.write_text("mode: set\nexample.com/mod/pkg/svc.go:1.1,2.2 1 1\nexample.com/mod/pkg/svc.go:3.1,3.5 1 0\n", encoding="utf-8")
            go_map = parse_coverage_report(go_cov, root)
            ok_go, _, stats_go = evaluate_diff_coverage({"pkg/svc.go": {1, 2, 3}}, go_map, min_pct=60.0)
            self.assertTrue(ok_go)
            self.assertEqual(stats_go["covered"], 2)
            self.assertEqual(stats_go["measurable"], 3)

    def test_extract_added_lines_and_anti_cheat_integration(self) -> None:
        u0 = "\n".join(
            [
                "diff --git a/src/mod.py b/src/mod.py",
                "@@ -1 +1,2 @@",
                "+def f():",
                "+    return 1",
            ]
        )
        self.assertEqual(extract_added_lines_by_file(u0), {"src/mod.py": {1, 2}})
        self.assertEqual(count_non_test_deleted_lines(u0), 0)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _git(root, "init", "-b", "main")
            _git(root, "config", "user.email", "ci@example.com")
            _git(root, "config", "user.name", "CI")
            (root / ".ai-devkit.yml").write_text(
                "\n".join(
                    [
                        "gates:",
                        "  require_test_integrity: true",
                        "  min_diff_coverage_pct: 80",
                        '  coverage_report_path: "coverage.json"',
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            (root / "src").mkdir()
            (root / "src" / "app.py").write_text("def run():\n    return 1\n", encoding="utf-8")
            (root / "tests").mkdir()
            (root / "tests" / "test_app.py").write_text("import unittest\n", encoding="utf-8")
            _git(root, "add", ".")
            _git(root, "commit", "-m", "init")
            base_sha = _git(root, "rev-parse", "HEAD")

            _git(root, "checkout", "-b", "ai/agent-change")
            (root / "tests" / "test_app.py").write_text(
                "import unittest\n@unittest.skip('later')\ndef test_x():\n    pass\n",
                encoding="utf-8",
            )
            (root / "src" / "app.py").write_text("def run():\n    return 1\n\ndef extra():\n    return 2\n", encoding="utf-8")
            _git(root, "add", ".")
            _git(root, "commit", "-m", "ai change")

            cfg = load_config(root)
            self.assertTrue(cfg.require_test_integrity)
            self.assertEqual(cfg.min_diff_coverage_pct, 80.0)
            self.assertEqual(cfg.coverage_report_path, "coverage.json")

            # Fail-closed: both unreasoned skip AND missing coverage report caught.
            ok, msg = anti_cheat.check(cfg, base_ref=base_sha, branch="ai/agent-change")
            self.assertFalse(ok)
            self.assertIn("test integrity", msg)
            self.assertIn("coverage report missing", msg)

            # Fix skip with ticket ref and supply coverage JSON below threshold.
            (root / "tests" / "test_app.py").write_text(
                "import unittest\n@unittest.skip(reason='waiting #99')\ndef test_x():\n    pass\n",
                encoding="utf-8",
            )
            (root / "coverage.json").write_text(
                json.dumps({"files": {"src/app.py": {"executed_lines": [1, 2], "missing_lines": [4, 5]}}}),
                encoding="utf-8",
            )
            _git(root, "add", "tests/test_app.py")
            _git(root, "commit", "-m", "add ticket ref")
            ok2, msg2 = anti_cheat.check(cfg, base_ref=base_sha, branch="ai/agent-change")
            self.assertFalse(ok2)
            self.assertNotIn("test integrity", msg2)
            self.assertIn("below minimum 80.0%", msg2)

            # Supply >= 80% coverage -> pass.
            (root / "coverage.json").write_text(
                json.dumps({"files": {"src/app.py": {"executed_lines": [1, 2, 4, 5], "missing_lines": []}}}),
                encoding="utf-8",
            )
            ok3, msg3 = anti_cheat.check(cfg, base_ref=base_sha, branch="ai/agent-change")
            self.assertTrue(ok3, msg3)


if __name__ == "__main__":
    unittest.main()
