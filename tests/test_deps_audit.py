"""Tests for Issue #65 PR 2: read-only multi-stack dependency drift & unpinned audit."""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest

from ai_devkit import cli, deps_audit


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _snapshot(root: Path) -> dict[str, tuple[str, int]]:
    snap: dict[str, tuple[str, int]] = {}
    for p in sorted(root.rglob("*")):
        if p.is_file() and not p.is_symlink():
            rel = p.relative_to(root).as_posix()
            snap[rel] = (hashlib.sha256(p.read_bytes()).hexdigest(), p.stat().st_mtime_ns)
    return snap


class DepsAuditTests(unittest.TestCase):
    def test_multistack_conflicts_drift_unpinned_and_readonly_guarantee(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # Node packages + skipped node_modules + lockfile
            _write(root / "packages/web/package.json", json.dumps({
                "dependencies": {"react": "^18.2.0", "lodash": "^4.17.21", "@acme/shared": "workspace:*", "local-pkg": "file:../shared"},
            }))
            _write(root / "packages/admin/package.json", json.dumps({
                "dependencies": {"react": "^19.0.0", "lodash": "4.17.21", "dayjs": "latest"},
            }))
            _write(root / "node_modules/evil/package.json", json.dumps({"dependencies": {"react": "16.0.0"}}))
            _write(root / "package-lock.json", '{"lockfileVersion": 3}\n')

            # Python PEP 621 + PEP 735 + Poetry
            _write(root / "services/api/pyproject.toml", """
[project]
name = "api"
dependencies = ["typing_extensions==4.11.0", "httpx>=0.27,<1.0", "requests"]
[dependency-groups]
dev = [{include-group = "test"}, "pytest>=7.0"]
""".lstrip())
            _write(root / "services/worker/pyproject.toml", """
[project]
name = "worker"
dependencies = ["typing-extensions==4.12.0", "httpx<1.0, >=0.27"]
[tool.poetry.dependencies]
python = "^3.11"
shared = { path = "../shared" }
""".lstrip())
            _write(root / "poetry.lock", "# lock\n")

            # Go modules (single-line, block, comments, replace ignored)
            _write(root / "cmd/svc-a/go.mod", """
module example.com/svc-a
require example.com/pkg v1.2.0 // inline comment
require (
  example.com/lib v1.2.3
)
replace (
  example.com/lib => ../local-lib
)
""".lstrip())
            _write(root / "cmd/svc-b/go.mod", """
module example.com/svc-b
require (
  example.com/pkg v1.3.0
  example.com/lib v1.2.3
)
""".lstrip())
            _write(root / "go.sum", "h1:abc\n")

            # Rust crates (workspace inheritance, rename, -/_ norm, exact vs range/wildcard)
            _write(root / "Cargo.toml", """
[workspace.dependencies]
serde_json = "=1.0.120"
""".lstrip())
            _write(root / "crates/core/Cargo.toml", """
[dependencies]
serde-json = { package = "serde_json", version = "=1.0.120" }
ws-dep = { workspace = true }
rand = "*"
""".lstrip())
            _write(root / "crates/cli/Cargo.toml", """
[dependencies]
serde_json = "^1.0"
""".lstrip())
            _write(root / "Cargo.lock", "version = 3\n")

            before = _snapshot(root)
            report = deps_audit.audit_repository_dependencies(root)
            after = _snapshot(root)
            self.assertEqual(before, after)
            self.assertTrue(report["read_only"])
            self.assertFalse(report["ok"])
            self.assertEqual(report["ecosystems"], ["go", "node", "python", "rust"])

            by_key = {(c["ecosystem"], c["package"]): c for c in report["conflicts"]}
            self.assertEqual(by_key[("node", "react")]["kind"], "version_conflict")
            self.assertEqual(by_key[("node", "lodash")]["kind"], "version_drift")
            self.assertEqual(by_key[("python", "typing-extensions")]["kind"], "version_conflict")
            self.assertNotIn(("python", "httpx"), by_key)
            self.assertEqual(by_key[("go", "example.com/pkg")]["kind"], "version_conflict")
            self.assertNotIn(("go", "example.com/lib"), by_key)
            self.assertEqual(by_key[("rust", "serde-json")]["kind"], "version_drift")

            unp = {(u["ecosystem"], u["package"]): u["reason"] for u in report["unpinned"]}
            self.assertEqual(unp[("node", "dayjs")], "wildcard_or_tag")
            self.assertEqual(unp[("python", "requests")], "wildcard_or_tag")
            self.assertEqual(unp[("python", "pytest")], "range_spec")
            self.assertEqual(unp[("rust", "rand")], "wildcard_or_tag")
            self.assertNotIn(("node", "@acme/shared"), unp)
            self.assertNotIn(("python", "shared"), unp)
            self.assertNotIn(("rust", "ws-dep"), unp)

            # CLI json / md / exit codes preserve read-only guarantee
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc_json = cli.main(["--repo", str(root), "deps-audit", "--format", "json"])
            self.assertEqual(rc_json, 0)
            self.assertEqual(json.loads(buf.getvalue())["summary"]["conflicts"], 5)
            self.assertEqual(before, _snapshot(root))

            buf_md = io.StringIO()
            with contextlib.redirect_stdout(buf_md):
                rc_fail = cli.main(["--repo", str(root), "deps-audit", "--format", "md", "--fail-on-conflict"])
            self.assertEqual(rc_fail, 1)
            self.assertIn("跨子包依赖版本漂移 / 冲突", buf_md.getvalue())

    def test_malformed_manifest_symlink_escape_and_markdown_sanitization(self) -> None:
        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as ext:
            root = Path(td)
            outside = Path(ext) / "package.json"
            _write(outside, json.dumps({"dependencies": {"secret": "1.0.0"}}))
            _write(root / "bad/package.json", "{not valid json")
            _write(root / "ok/package.json", json.dumps({"dependencies": {"unpin": "https://example.test/pkg.tgz"}}))
            os.symlink(outside, root / "escape-package.json")
            os.symlink(outside, root / "package.json")

            report = deps_audit.audit_repository_dependencies(root)
            self.assertFalse(report["ok"])
            self.assertEqual(report["summary"]["parse_errors"], 1)
            self.assertEqual(report["manifests_scanned"], 1)
            self.assertEqual(report["unpinned"][0]["reason"], "unpinned_ref")

            # Markdown table cell sanitization against |, backticks, newlines
            evil_report = {
                "read_only": True,
                "ecosystems": ["node"],
                "summary": {"manifests": 1, "dependencies": 1, "conflicts": 1, "unpinned": 0, "parse_errors": 0},
                "conflicts": [{"ecosystem": "node", "package": "pkg`|x\n## bad", "kind": "version_conflict", "specs": ["1.0|2.0"], "locations": [{"manifest": "a/b.json"}]}],
                "unpinned": [],
                "parse_errors": [],
            }
            md = deps_audit.render_deps_audit_markdown(evil_report)
            self.assertNotIn("\n## bad", md)
            row = next(ln for ln in md.splitlines() if "pkg_" in ln)
            self.assertEqual(row.count("|"), 6)

            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(cli.main(["--repo", str(root), "deps-audit", "--fail-on-unpinned"]), 1)

    def test_round1_regressions_aliases_go_nospace_pep508_ranges_and_deep_toml(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # 1. npm: aliases group under target package (incl. scoped) + =1.2.3 pinned + overlapping vs conflict ranges
            _write(root / "a/package.json", json.dumps({"dependencies": {
                "lodash-alias": "npm:lodash@4.17.20",
                "ui-alias": "npm:@scope/ui@1.0.0",
                "same-alias": "npm:same-pkg@4.17.20",
                "scope-same-alias": "npm:@scope/same@^1.0.0",
                "compat": "^1.0.0",
                "union": ">=1.0.0 || >=2.0.0",
                "exact-eq": "=1.2.3",
                "exact-v": "v1.2.3",
            }}))
            _write(root / "b/package.json", json.dumps({"dependencies": {
                "lodash": "4.17.21",
                "@scope/ui": "2.0.0",
                "same-pkg": "4.17.20",
                "@scope/same": "^1.0.0",
                "compat": "<2.0.0",
                "union": ">=2.0.0",
                "exact-eq": "1.2.3",
                "exact-v": "1.2.3",
            }}))
            # 2. Go require( without space + PEP 508 whitespace before extras + parens + overlapping vs conflict Python ranges
            _write(root / "go/go.mod", "module example.com/m\nrequire(\n  example.com/a v1.2.3\n)\n")
            _write(root / "py1/pyproject.toml", '[project]\nname = "p1"\ndependencies = ["requests [security] == 2.31.0", "foo (==1.0.0)", "ovl>=1.0", "maj>=1.0,<2.0", "poetry-eq==2.31.0", "poetry-eqv==8.1.7", "poetry-eqop==0.27.0", "poetry-conf==1.0.0"]\n')
            _write(root / "py2/pyproject.toml", '[project]\nname = "p2"\ndependencies = ["requests[security]==2.31.0", "foo==1.0.0", "ovl<2.0", "maj>=2.0"]\n[tool.poetry.dependencies]\npython = "^3.11"\npoetry-eq = "2.31.0"\npoetry-eqv = "v8.1.7"\npoetry-eqop = "=0.27.0"\npoetry-conf = "2.0.0"\npoetry-wild = "1.2.*"\n')
            # 3. Deeply nested TOML triggers RecursionError -> recorded in parse_errors, no crash
            depth = min(sys.getrecursionlimit() + 200, 100_000)
            _write(root / "deep/pyproject.toml", "x = " + "[" * depth + "]" * depth)

            rep = deps_audit.audit_repository_dependencies(root)
            self.assertEqual(rep["summary"]["parse_errors"], 1)
            self.assertEqual(sum(m["dependencies"] for m in rep["manifests"]), rep["summary"]["dependencies"])
            by_k = {(c["ecosystem"], c["package"]): c["kind"] for c in rep["conflicts"]}
            self.assertEqual(by_k[("node", "lodash")], "version_conflict")
            self.assertEqual(by_k[("node", "@scope/ui")], "version_conflict")
            self.assertNotIn(("node", "same-pkg"), by_k)
            self.assertNotIn(("node", "@scope/same"), by_k)
            self.assertNotIn(("node", "exact-eq"), by_k)
            self.assertNotIn(("node", "exact-v"), by_k)
            self.assertEqual(by_k[("node", "compat")], "version_drift")
            self.assertEqual(by_k[("node", "union")], "version_drift")
            self.assertNotIn(("python", "requests"), by_k)
            self.assertNotIn(("python", "foo"), by_k)
            self.assertNotIn(("python", "poetry-eq"), by_k)
            self.assertNotIn(("python", "poetry-eqv"), by_k)
            self.assertNotIn(("python", "poetry-eqop"), by_k)
            self.assertEqual(by_k[("python", "poetry-conf")], "version_conflict")
            self.assertEqual(by_k[("python", "ovl")], "version_drift")
            self.assertEqual(by_k[("python", "maj")], "version_conflict")
            unp = {(u["ecosystem"], u["package"]) for u in rep["unpinned"]}
            self.assertNotIn(("node", "exact-eq"), unp)
            self.assertNotIn(("python", "requests"), unp)
            self.assertNotIn(("python", "foo"), unp)
            self.assertNotIn(("python", "poetry-eq"), unp)
            self.assertNotIn(("python", "poetry-eqv"), unp)
            self.assertNotIn(("python", "poetry-eqop"), unp)
            self.assertIn(("python", "poetry-wild"), unp)
            self.assertNotIn(("go", "example.com/a"), unp)
            self.assertTrue(any(m["ecosystem"] == "go" and m["dependencies"] == 1 for m in rep["manifests"]))


if __name__ == "__main__":
    unittest.main()
