from __future__ import annotations

from pathlib import Path
import sys
import tempfile
import unittest

from ai_devkit.ci.diff_mutation import (
    HARD_MAX_MUTANTS,
    discover_diff_mutants,
    parse_diff_changed_lines,
    run_diff_mutation_check,
)


class TestDiffMutation(unittest.TestCase):
    def test_parse_diff_changed_lines_filters_tests(self) -> None:
        diff = "\n".join(
            [
                "+++ b/src/calc.py",
                "@@ -1,2 +2,4 @@",
                "+a = 1",
                "+++ b/tests/test_calc.py",
                "@@ -1,1 +1,2 @@",
                "+assert True",
                "+++ b/pkg/tests/helper.py",
                "@@ -1,1 +1,1 @@",
                "+x = 2",
                "+++ b/src/ok.py",
                "@@ -10,0 +11 @@",
                "+y = 3",
            ]
        )
        self.assertEqual(parse_diff_changed_lines(diff), {"src/calc.py": {2, 3, 4, 5}, "src/ok.py": {11}})

    def test_discover_hits_all_operators_and_caps_at_12(self) -> None:
        sample = "\n".join(
            [
                "def check(a, b, flag):",
                "    if a == b and flag:",
                "        return a + b",
                "    if a != b or (not flag):",
                "        raise ValueError('bad')",
                "    return False",
                "def noisy(x):",
                *[f"    x = x + {i}" for i in range(20)],
                "    return x",
            ]
        ) + "\n"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "src" / "ops.py"
            target.parent.mkdir(parents=True)
            target.write_text(sample, encoding="utf-8")

            mutants_all = discover_diff_mutants(root, {"src/ops.py": {2}}, max_mutants=12)
            ops = {m.operator for m in mutants_all}
            self.assertEqual(ops, {"eq_neq", "and_or", "add_sub", "bool_flip", "drop_return_or_raise"})

            capped = discover_diff_mutants(root, {"src/ops.py": {2, 8}}, max_mutants=99)
            self.assertEqual(len(capped), HARD_MAX_MUTANTS)

    def test_run_strong_weak_timeout_and_restore(self) -> None:
        src = "def add(a, b):\n    return a + b\n"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mod = root / "calc.py"
            mod.write_text(src, encoding="utf-8")
            mutants = discover_diff_mutants(root, {"calc.py": {2}}, max_mutants=12)
            self.assertGreaterEqual(len(mutants), 2)

            strong = run_diff_mutation_check(
                root,
                mutants,
                [sys.executable, "-c", "import calc; assert calc.add(2, 3) == 5"],
            )
            self.assertTrue(strong.ok)
            self.assertEqual(strong.kill_rate_pct, 100.0)
            self.assertEqual(mod.read_text(encoding="utf-8"), src)

            weak = run_diff_mutation_check(
                root,
                mutants,
                [sys.executable, "-c", "import calc; calc.add(2, 3)"],
            )
            self.assertFalse(weak.ok)
            self.assertEqual(weak.kill_rate_pct, 0.0)
            self.assertIn("[AGENT_REPAIR]", weak.repair_hint)
            self.assertIn("calc.py:", weak.repair_hint)
            self.assertEqual(mod.read_text(encoding="utf-8"), src)

            # Timeout on mutant run records timeout and restores file cleanly
            slow_cmd = [
                sys.executable,
                "-c",
                "import time, calc; time.sleep(0.3 if calc.add(2, 3) != 5 else 0.0)",
            ]
            timed = run_diff_mutation_check(
                root,
                mutants[:1],
                slow_cmd,
                total_timeout_seconds=1.0,
                per_mutant_timeout_seconds=0.1,
            )
            self.assertFalse(timed.ok)
            self.assertEqual(timed.timed_out, 1)
            self.assertEqual(mod.read_text(encoding="utf-8"), src)


if __name__ == "__main__":
    unittest.main()
