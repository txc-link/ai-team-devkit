"""Tests for mirror-aware, lockfile-keyed incremental dependency cache."""
from __future__ import annotations

import os
from pathlib import Path
import tempfile
import unittest

from ai_devkit.ci import dep_cache


class DepCacheTests(unittest.TestCase):
    def test_resolve_cache_root_and_registry_rewrite(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env_bak = {k: os.environ.pop(k, None) for k in ("AI_DEVKIT_CI_CACHE_DIR", "RUNNER_TOOL_CACHE")}
            try:
                self.assertEqual(dep_cache.resolve_cache_root(str(root)), root.resolve())
                os.environ["RUNNER_TOOL_CACHE"] = str(root / "tools")
                self.assertEqual(dep_cache.resolve_cache_root(), (root / "tools" / "ai-devkit-ci-cache").resolve())
            finally:
                for k, v in env_bak.items():
                    if v is not None:
                        os.environ[k] = v
                    else:
                        os.environ.pop(k, None)

        lock_txt = '{"resolved": "https://registry.npmjs.org/foo/-/foo-1.0.0.tgz"}'
        rewritten = dep_cache.rewrite_lockfile_registry(lock_txt, "https://registry.npmmirror.com/")
        self.assertEqual(rewritten, '{"resolved": "https://registry.npmmirror.com/foo/-/foo-1.0.0.tgz"}')
        # Official registry leaves lockfile untouched.
        self.assertEqual(dep_cache.rewrite_lockfile_registry(lock_txt, dep_cache.DEFAULT_NPM_ORIGIN), lock_txt)

    def test_prebaked_hit_symlink_and_hardlink_modes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj = root / "proj"
            prebaked = root / "prebaked"
            for d in (proj, prebaked):
                d.mkdir()
                (d / "package.json").write_text('{"name":"demo"}\n', encoding="utf-8")
                (d / "package-lock.json").write_text('{"lockfileVersion":3}\n', encoding="utf-8")
            (prebaked / "node_modules" / "pkg").mkdir(parents=True)
            (prebaked / "node_modules" / "pkg" / "index.js").write_text("module.exports = 1;\n", encoding="utf-8")

            res_sym = dep_cache.ensure_node_deps(project_dir=proj, bucket="web", prebaked_dir=prebaked, link_mode="symlink")
            self.assertEqual(res_sym["mode"], "prebaked_hit")
            self.assertTrue((proj / "node_modules").is_symlink())

            res_hl = dep_cache.ensure_node_deps(project_dir=proj, bucket="web", prebaked_dir=prebaked, link_mode="hardlink")
            self.assertEqual(res_hl["mode"], "prebaked_hit")
            self.assertFalse((proj / "node_modules").is_symlink())
            self.assertTrue((proj / "node_modules" / "pkg" / "index.js").is_file())


if __name__ == "__main__":
    unittest.main()
