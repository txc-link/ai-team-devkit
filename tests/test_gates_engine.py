"""Red-green behavioral tests for all 8 pluggable mechanical ratchet gates."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from ai_devkit.config import DevKitConfig, load_config
from ai_devkit.gates import (
    anti_cheat,
    evolution_sync,
    file_sizes,
    module_boundaries,
    mr_hygiene,
    py_cycles,
    py_undefined_symbols,
    repo_hygiene,
)
from ai_devkit.gates.engine import format_gate_output, run_gates
from ai_devkit.scaffold import init_repository


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True)


class MechanicalGatesTests(unittest.TestCase):
    def test_py_undefined_symbols_catches_missing_name_and_star_import_private_symbol(self):
        bad = "def f():\n    return missing_var + 1\n"
        syms = {s for _, s in py_undefined_symbols.check_source(bad)}
        self.assertIn("missing_var", syms)

        star = "from helper import *\ndef g():\n    return public_fn(), _private_fn()\n"
        star_syms = {s for _, s in py_undefined_symbols.check_source(star)}
        self.assertIn("_private_fn", star_syms)
        self.assertNotIn("public_fn", star_syms)

        walrus = "import re\ndef ok(s):\n    if m := re.match(r'\\w+', s):\n        return m.group(0)\n    return ''\n"
        self.assertEqual(py_undefined_symbols.check_source(walrus), [])

    def test_file_sizes_shrink_only_ratchet_and_agent_repair_format(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = DevKitConfig(repo_root=root, max_file_lines=20)
            src = root / "app.py"
            src.write_text("\n".join(f"x{i} = {i}" for i in range(25)) + "\n", encoding="utf-8")

            ok_init, _ = file_sizes.check(cfg, write_baseline=True)
            self.assertTrue(ok_init)
            self.assertTrue(file_sizes.check(cfg)[0])

            # Growing grandfathered file fails.
            src.write_text("\n".join(f"x{i} = {i}" for i in range(28)) + "\n", encoding="utf-8")
            ok_grew, msg = file_sizes.check(cfg)
            self.assertFalse(ok_grew)
            self.assertIn("GREW past baseline", msg)

            report = run_gates(cfg, only=["file_sizes"])
            agent_out = format_gate_output(report, fmt="agent")
            self.assertIn("[AGENT_REPAIR]", agent_out)
            self.assertIn("rule_id: file_sizes", agent_out)

    def test_py_cycles_and_module_boundaries_detect_violations(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "pkg").mkdir()
            (root / "pkg" / "a.py").write_text("import pkg.b\n", encoding="utf-8")
            (root / "pkg" / "b.py").write_text("import pkg.a\n", encoding="utf-8")
            cfg = DevKitConfig(
                repo_root=root,
                boundary_rules=[{"name": "pkg-no-web", "source_prefix": "pkg/", "forbidden_prefixes": ["web."]}],
            )
            ok_cyc, msg_cyc = py_cycles.check(cfg)
            self.assertFalse(ok_cyc)
            self.assertIn("scc_count grew", msg_cyc)

            (root / "pkg" / "a.py").write_text("import web.routes\n", encoding="utf-8")
            ok_bnd, msg_bnd = module_boundaries.check(cfg)
            self.assertFalse(ok_bnd)
            self.assertIn("pkg-no-web", msg_bnd)

    def test_repo_hygiene_flags_sqlite_and_large_blobs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "data.sqlite3").write_bytes(b"sqlite")
            (root / "huge.bin").write_bytes(b"0" * 200)
            cfg = DevKitConfig(repo_root=root, max_blob_bytes=100)
            ok, msg = repo_hygiene.check(cfg)
            self.assertFalse(ok)
            self.assertIn("data.sqlite3", msg)
            self.assertIn("huge.bin", msg)

    def test_anti_cheat_catches_baseline_inflation_and_bypass_markers(self):
        inflations = anti_cheat.compare_baseline_objects({"files": {"a.py": 850}}, {"files": {"a.py": 860, "b.py": 900}})
        self.assertTrue(any("new key" in v for v in inflations))
        self.assertTrue(any("numeric limit inflated" in v for v in inflations))

        # Shrinking baseline is allowed.
        self.assertEqual(anti_cheat.compare_baseline_objects({"files": {"a.py": 850}}, {"files": {"a.py": 810}}), [])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _git(root, "init", "-b", "main")
            _git(root, "config", "user.email", "t@example.com")
            _git(root, "config", "user.name", "T")
            init_repository(root, project_name="demo")
            _git(root, "add", "-A")
            _git(root, "commit", "-m", "init\n\nAI-Author-Model: gemini\nWork-Item: TASK-1")

            (root / "app.py").write_text("x = 1  # noqa: gate\n", encoding="utf-8")
            _git(root, "add", "app.py")
            cfg = load_config(root)
            ok, msg = anti_cheat.check(cfg, base_ref="HEAD", branch="ai/task-2")
            self.assertFalse(ok)
            self.assertIn("forbidden gate-bypass marker", msg)

    def test_mr_hygiene_trailers_and_ai_diff_budget(self):
        self.assertEqual(mr_hygiene.check_commit_trailers(["fix: ok\n\nAI-Author-Model: claude\nWork-Item: PROJ-9"]), [])
        self.assertTrue(mr_hygiene.check_commit_trailers(["fix: missing trailers"]))
        self.assertTrue(
            mr_hygiene.check_ai_diff_budget(["400\t0\tsrc/app.py"], max_files=8, max_lines=350)
        )
        # Docs and tests are excluded from business diff budget.
        self.assertEqual(
            mr_hygiene.check_ai_diff_budget(["900\t0\ttests/test_big.py", "500\t0\tdocs/guide.md"], max_files=8, max_lines=350),
            [],
        )

    def test_evolution_sync_flags_unregistered_ledger_defect(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            init_repository(root, project_name="demo")
            ledger = root / "tools" / "evolution" / "ledger.jsonl"
            with ledger.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"defect_class": "unregistered-bug", "gate_paths": [".ai-devkit.yml"]}) + "\n")
            cfg = load_config(root)
            ok, msg = evolution_sync.check(cfg)
            self.assertFalse(ok)
            self.assertIn("unregistered-bug", msg)


if __name__ == "__main__":
    unittest.main()
