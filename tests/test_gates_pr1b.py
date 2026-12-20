"""Unit tests for PR 1B upgraded mechanical gates, custom_gates CLI, and entropy GC compatibility."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from ai_devkit.ci import entropy_gc
from ai_devkit.cli import main as cli_main
from ai_devkit.config import DevKitConfig, load_config
from ai_devkit.gates import (
    anti_cheat,
    evolution_sync,
    file_sizes,
    filenames,
    module_boundaries,
    mr_hygiene,
    py_cycles,
    py_undefined_symbols,
    repo_hygiene,
)
from ai_devkit.gates.engine import run_gates
from ai_devkit.scaffold import init_repository


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True)


class GatesPr1bTests(unittest.TestCase):
    def test_filenames_gate_catches_all_four_categories_and_respects_baseline(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "src").mkdir()
            (root / "src" / "helper_v2r1.py").write_text("x = 1\n", encoding="utf-8")
            (root / "src" / "script_20261101.py").write_text("x = 1\n", encoding="utf-8")
            (root / "before-fix").mkdir()
            (root / "before-fix" / "old.txt").write_text("old\n", encoding="utf-8")
            mac_home = "/" + "Users" + "/alice/project"
            (root / "src" / "paths.py").write_text(f"ROOT = '{mac_home}'\n", encoding="utf-8")

            cfg = DevKitConfig(repo_root=root, gate_options={"filenames": {"extra_path_patterns": [r"/custom-home/"]}})
            findings = filenames.collect_findings(cfg)
            self.assertEqual(findings["versioned_py_files"], ["src/helper_v2r1.py"])
            self.assertEqual(findings["dated_code_files"], ["src/script_20261101.py"])
            self.assertEqual(findings["backup_artifact_files"], ["before-fix/old.txt"])
            self.assertEqual(findings["hardcoded_local_paths"], ["src/paths.py"])

            ok, msg = filenames.check(cfg)
            self.assertFalse(ok)
            self.assertIn("versioned_py_files", msg)

            self.assertTrue(filenames.check(cfg, write_baseline=True)[0])
            self.assertTrue(filenames.check(cfg)[0])

            # Adding an extra_path_patterns match fails even with existing baseline.
            (root / "src" / "extra.py").write_text("P = '/custom-home/foo'\n", encoding="utf-8")
            ok2, msg2 = filenames.check(cfg)
            self.assertFalse(ok2)
            self.assertIn("hardcoded_local_paths", msg2)

    def test_repo_hygiene_top_level_dirs_broken_links_and_legacy_baseline_compat(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "docs").mkdir()
            (root / "docs" / "guide.md").write_text("[broken](missing-file.md)\n[ext](https://example.com)\n", encoding="utf-8")
            (root / "vendor-new").mkdir()
            (root / "vendor-new" / "lib.py").write_text("x = 1\n", encoding="utf-8")
            cfg = DevKitConfig(
                repo_root=root,
                max_blob_bytes=500,
                gate_options={"repo_hygiene": {"allowed_top_dirs": ["docs"], "doc_prefixes": ["docs/"]}},
            )
            ok, msg = repo_hygiene.check(cfg)
            self.assertFalse(ok)
            self.assertIn("top_level_dirs", msg)
            self.assertIn("broken_doc_links", msg)

            # Legacy baseline schema (large_files_gt_1mb / nested_forbidden) is read and preserved.
            bpath = root / cfg.baselines_dir / "repo-hygiene-baseline.json"
            bpath.parent.mkdir(parents=True, exist_ok=True)
            (root / "big.bin").write_bytes(b"a" * 600)
            bpath.write_text(
                json.dumps(
                    {
                        "top_level_dirs": ["docs", "tools", "vendor-new"],
                        "nested_forbidden": [],
                        "large_files_gt_1mb": ["big.bin"],
                        "broken_doc_links": ["docs/guide.md -> missing-file.md"],
                    }
                ),
                encoding="utf-8",
            )
            ok_legacy, msg_legacy = repo_hygiene.check(cfg)
            self.assertTrue(ok_legacy, msg_legacy)
            self.assertTrue(repo_hygiene.check(cfg, write_baseline=True)[0])
            saved = json.loads(bpath.read_text(encoding="utf-8"))
            self.assertIn("large_files_gt_1mb", saved)
            self.assertIn("nested_forbidden", saved)

    def test_file_sizes_exclude_tests_tsconfig_and_legacy_oversized_files_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "frontend").mkdir()
            (root / "frontend" / "tsconfig.json").write_text("{}\n", encoding="utf-8")
            (root / "tests").mkdir()
            (root / "tests" / "test_long.py").write_text("\n".join("x = 1" for _ in range(30)) + "\n", encoding="utf-8")
            (root / "app.py").write_text("\n".join(f"v{i} = {i}" for i in range(25)) + "\n", encoding="utf-8")
            cfg = DevKitConfig(
                repo_root=root,
                max_file_lines=20,
                gate_options={"file_sizes": {"exclude_tests": True, "tsconfig_prefix": "frontend/"}},
            )
            self.assertTrue(file_sizes.is_test_path("tests/test_long.py"))
            self.assertTrue(file_sizes.is_test_path("web/foo.spec.tsx"))
            self.assertFalse(file_sizes.is_test_path("src/service.py"))

            ok_w, _ = file_sizes.check(cfg, write_baseline=True)
            self.assertTrue(ok_w)
            bpath = root / cfg.baselines_dir / "file-sizes-baseline.json"
            data = json.loads(bpath.read_text(encoding="utf-8"))
            self.assertEqual(data["oversized_files"], {"app.py": 25})
            self.assertEqual(data["frontend_tsconfigs"], ["frontend/tsconfig.json"])

            # Adding a new frontend tsconfig fails ratchet.
            (root / "frontend" / "tsconfig.extra.json").write_text("{}\n", encoding="utf-8")
            ok_ts, msg_ts = file_sizes.check(cfg)
            self.assertFalse(ok_ts)
            self.assertIn("tsconfig", msg_ts)

    def test_py_cycles_root_only_reachability_and_newly_cyclic_module(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pkg = root / "app"
            pkg.mkdir()
            (pkg / "entry.py").write_text("import importlib\nimport a\nm = importlib.import_module('dyn')\n", encoding="utf-8")
            (pkg / "a.py").write_text("import b\n", encoding="utf-8")
            (pkg / "b.py").write_text("import a\n", encoding="utf-8")
            (pkg / "dyn.py").write_text("X = 1\n", encoding="utf-8")
            (pkg / "dead.py").write_text("Y = 2\n", encoding="utf-8")
            cfg = DevKitConfig(
                repo_root=root,
                gate_options={
                    "py_cycles": {
                        "scan_roots": ["app"],
                        "root_only": True,
                        "entrypoints": ["entry"],
                    }
                },
            )
            self.assertTrue(py_cycles.check(cfg, write_baseline=True)[0])
            reach = json.loads((root / cfg.baselines_dir / "reachability-baseline.json").read_text(encoding="utf-8"))
            self.assertEqual(reach["dynamic_only_reachable"], ["dyn"])
            self.assertEqual(reach["unreachable"], ["dead"])

            # Swapping a cycle to involve a new module fails even when counts match!
            (pkg / "a.py").write_text("import dead\n", encoding="utf-8")
            (pkg / "b.py").write_text("X = 1\n", encoding="utf-8")
            (pkg / "dead.py").write_text("import a\n", encoding="utf-8")
            ok_swap, msg_swap = py_cycles.check(cfg)
            self.assertFalse(ok_swap)
            self.assertIn("newly cyclic", msg_swap)

    def test_module_boundaries_forbidden_modules_tokens_and_hint(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "core" / "db").mkdir(parents=True)
            (root / "core" / "db" / "repo.py").write_text("from . import helper\nimport sqlite3\nSQL = 'PRAGMA wal'\n", encoding="utf-8")
            (root / "core" / "db" / "helper.py").write_text("X = 1\n", encoding="utf-8")
            cfg = DevKitConfig(
                repo_root=root,
                boundary_rules=[
                    {
                        "name": "zero-sqlite",
                        "source_prefixes": ["core/"],
                        "forbidden_modules": ["sqlite3"],
                        "target_files": ["core/db/repo.py"],
                        "forbidden_tokens": ["PRAGMA"],
                        "hint": "use PG16",
                    }
                ],
            )
            ok, msg = module_boundaries.check(cfg)
            self.assertFalse(ok)
            self.assertIn("sqlite3", msg)
            self.assertIn("PRAGMA", msg)
            self.assertIn("use PG16", msg)

    def test_py_undefined_symbols_class_scope_annotations_local_star_and_match(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "helper.py").write_text("__all__ = ['pub']\npub = 1\n_priv = 2\nother = 3\n", encoding="utf-8")
            consumer = root / "consumer.py"
            consumer.write_text(
                "from helper import *\n"
                "def ok():\n"
                "    return pub\n"
                "def bad():\n"
                "    return _priv, other\n",
                encoding="utf-8",
            )
            syms = {s for _, s in py_undefined_symbols.check_source(consumer.read_text(encoding="utf-8"), consumer, search_roots=(root,))}
            self.assertNotIn("pub", syms)
            self.assertIn("_priv", syms)
            self.assertIn("other", syms)

            # Method does NOT inherit class-body attribute name as bare local.
            cls_src = "class C:\n    attr = 1\n    def m(self):\n        return attr\n"
            cls_syms = {s for _, s in py_undefined_symbols.check_source(cls_src)}
            self.assertIn("attr", cls_syms)

            # Non-deferred annotation catches missing type name; deferred skips it.
            ann_src = "def f(x: MissingType) -> int:\n    return 1\n"
            self.assertIn("MissingType", {s for _, s in py_undefined_symbols.check_source(ann_src)})
            self.assertEqual(
                py_undefined_symbols.check_source("from __future__ import annotations\n" + ann_src),
                [],
            )

            # Match patterns bind names; TYPE_CHECKING guard is skipped.
            ok_src = (
                "from typing import TYPE_CHECKING\n"
                "if TYPE_CHECKING:\n"
                "    import nonexistent_mod\n"
                "def handle(v):\n"
                "    match v:\n"
                "        case {'k': val, **rest}:\n"
                "            return val, rest\n"
            )
            self.assertEqual(py_undefined_symbols.check_source(ok_src), [])

            # Check `check_files` helper.
            file_map = py_undefined_symbols.check_files([consumer], search_roots=(root,))
            self.assertEqual(len(file_map), 1)

    def test_evolution_sync_required_gitignore_and_non_empty_ledger(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            init_repository(root, project_name="demo")
            (root / "tools" / "evolution" / "ledger.jsonl").write_text("\n", encoding="utf-8")
            (root / ".gitignore").write_text("", encoding="utf-8")
            cfg = load_config(root)
            cfg.gate_options["evolution_sync"] = {
                "required_gitignore": ["/.claude/skills/"],
                "require_non_empty_ledger": True,
            }
            ok, msg = evolution_sync.check(cfg)
            self.assertFalse(ok)
            self.assertIn("required entry", msg)
            self.assertIn("0 entries", msg)

            # Even when >8 skills are missing, critical ledger errors are still prioritized and never truncated out.
            cfg.required_skills = tuple(f".agents/skills/missing-{i}/SKILL.md" for i in range(12))
            ok_many, msg_many = evolution_sync.check(cfg)
            self.assertFalse(ok_many)
            self.assertIn("0 entries", msg_many)

    def test_anti_cheat_ci_lock_and_workflow_bypass_guard(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _git(root, "init", "-b", "main")
            _git(root, "config", "user.email", "t@example.com")
            _git(root, "config", "user.name", "T")
            init_repository(root, project_name="demo")
            _git(root, "add", "-A")
            _git(root, "commit", "-m", "init\n\nAI-Author-Model: gemini\nWork-Item: D-1")
            (root / ".gitlab-ci.yml").write_text("variables:\n  AI_DEVKIT_ALLOW_DEV_VERSION: '1'\n", encoding="utf-8")
            _git(root, "add", ".gitlab-ci.yml")
            cfg = load_config(root)
            ok, msg = anti_cheat.check(cfg, base_ref="HEAD", branch="feat/x")
            self.assertFalse(ok)
            self.assertIn("AI_DEVKIT_ALLOW_DEV_VERSION", msg)

            with mock.patch.dict(os.environ, {"CI": "true", "AI_DEVKIT_ALLOW_DEV_VERSION": "1"}, clear=False):
                ok_ci, msg_ci = anti_cheat.check(cfg, base_ref="HEAD", branch="feat/x")
                self.assertFalse(ok_ci)
                self.assertIn("forbidden inside CI", msg_ci)

    def test_anti_cheat_skips_self_match_for_extra_bypass_markers_in_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _git(root, "init", "-b", "main")
            _git(root, "config", "user.email", "t@example.com")
            _git(root, "config", "user.name", "T")
            init_repository(root, project_name="demo")
            _git(root, "add", "-A")
            _git(root, "commit", "-m", "init\n\nAI-Author-Model: gemini\nWork-Item: D-1")
            cfg_file = root / ".ai-devkit.yml"
            cfg_file.write_text(
                cfg_file.read_text(encoding="utf-8") + '  extra_bypass_markers: ["CUSTOM_SKIP_GATES=1"]\n',
                encoding="utf-8",
            )
            _git(root, "add", ".ai-devkit.yml")
            cfg = load_config(root)
            ok_cfg, msg_cfg = anti_cheat.check(cfg, base_ref="HEAD", branch="feat/x")
            self.assertTrue(ok_cfg, msg_cfg)

            bad_py = root / "app.py"
            bad_py.write_text("FLAG = 'CUSTOM_SKIP_GATES=1'\n", encoding="utf-8")
            _git(root, "add", "app.py")
            ok_py, msg_py = anti_cheat.check(cfg, base_ref="HEAD", branch="feat/x")
            self.assertFalse(ok_py)
            self.assertIn("CUSTOM_SKIP_GATES=1", msg_py)
            self.assertIn("app.py", msg_py)

    def test_mr_hygiene_extra_templates_and_custom_non_business_prefix(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            init_repository(root, project_name="demo")
            cfg = load_config(root)
            cfg.gate_options["mr_hygiene"] = {
                "required_templates": {
                    "custom/tpl.md": ["MARKER"],
                    ".github/extra.md": ["GH_ONLY"],
                }
            }
            clean_env = {
                k: v
                for k, v in os.environ.items()
                if k != "CI" and not k.startswith(("GITHUB_", "GITLAB_", "CI_", "AI_DEVKIT_"))
            }
            with mock.patch.dict(os.environ, clean_env, clear=True):
                ok, msg = mr_hygiene.check(cfg)
            self.assertFalse(ok)
            self.assertIn("custom/tpl.md", msg)
            self.assertNotIn(".github/extra.md", msg)

            with mock.patch.dict(os.environ, {**clean_env, "GITHUB_EVENT_NAME": "pull_request"}, clear=True):
                ok_gh_env, msg_gh_env = mr_hygiene.check(cfg)
            self.assertFalse(ok_gh_env)
            self.assertIn("custom/tpl.md", msg_gh_env)
            self.assertNotIn(".github/extra.md", msg_gh_env)

            (root / ".github").mkdir()
            with mock.patch.dict(os.environ, clean_env, clear=True):
                ok_with_gh, msg_with_gh = mr_hygiene.check(cfg)
            self.assertFalse(ok_with_gh)
            self.assertIn(".github/extra.md", msg_with_gh)
            self.assertEqual(
                mr_hygiene.check_ai_diff_budget(
                    ["500\t0\tgenerated/out.py"],
                    max_files=1,
                    max_lines=100,
                    extra_prefixes=("generated/",),
                ),
                [],
            )
            self.assertTrue(mr_hygiene.check_ai_diff_budget(["400\t0\tsrc/a.py"]))

    def test_custom_gates_cli_only_workers_write_baselines_and_entropy_gc(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _git(root, "init", "-b", "main")
            _git(root, "config", "user.email", "t@example.com")
            _git(root, "config", "user.name", "T")
            init_repository(root, project_name="demo")
            cfg_file = root / ".ai-devkit.yml"
            cfg_text = cfg_file.read_text(encoding="utf-8").replace(
                "custom_gates: []",
                "\n".join(
                    [
                        "custom_gates:",
                        '    - name: "my_custom"',
                        '      command: ["{python}", "-c", "import sys; print(sys.argv[1:])", "ok"]',
                        "      supports_write_baseline: true",
                        '    - name: "disabled_custom"',
                        '      command: ["{python}", "-c", "raise SystemExit(1)"]',
                        "      enabled: false",
                    ]
                ),
            )
            cfg_file.write_text(cfg_text, encoding="utf-8")
            cfg = load_config(root)

            # CLI `--only my_custom` and `--workers 2` work without choices restriction!
            self.assertEqual(cli_main(["--repo", str(root), "gates", "--only", "my_custom", "--workers", "2"]), 0)
            self.assertEqual(cli_main(["--repo", str(root), "gates", "--only", "filenames", "--workers", "1"]), 0)
            wb = run_gates(cfg, only=["my_custom"], write_baselines=True)
            self.assertTrue(wb["ok"])
            self.assertIn("--write-baseline", wb["gates"][0]["why"])
            # Disabled custom gate is skipped during full run.
            full = run_gates(cfg, workers=2)
            rule_ids = [g["rule_id"] for g in full["gates"]]
            self.assertIn("my_custom", rule_ids)
            self.assertNotIn("disabled_custom", rule_ids)

            # entropy_gc understands legacy `oversized_files` and `filenames-baseline.json`.
            bdir = root / cfg.baselines_dir
            (bdir / "file-sizes-baseline.json").write_text(json.dumps({"oversized_files": {"big.py": 900}}), encoding="utf-8")
            (bdir / "filenames-baseline.json").write_text(json.dumps({"versioned_py_files": ["old_v1.py"]}), encoding="utf-8")
            inv = entropy_gc.summarize_debt_inventory(cfg)
            classes = [item["debt_class"] for item in inv]
            self.assertIn("file-sizes", classes)
            self.assertIn("filenames:versioned_py_files", classes)


if __name__ == "__main__":
    unittest.main()
