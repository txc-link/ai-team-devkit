"""Tests for read-only Release Train check and v3.0.0 migration pre-flight (`release_train.py`)."""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest

from ai_devkit import __version__
from ai_devkit.cli import main
from ai_devkit.release_train import (
    check_release_train,
    check_v3_migration,
    parse_semver,
    render_release_check_markdown,
    render_v3_migration_markdown,
)


def _tree_digest(root: Path) -> dict[str, tuple[int, str]]:
    return {
        str(p.relative_to(root)): (p.stat().st_mtime_ns, hashlib.sha256(p.read_bytes()).hexdigest())
        for p in sorted(root.rglob("*")) if p.is_file()
    }


class TestReleaseTrain(unittest.TestCase):
    def test_semver_and_release_train_monotonicity(self) -> None:
        self.assertEqual(parse_semver("v2.7.0"), ((2, 7, 0), "2.7.0"))
        for bad in ("", "latest", "main", "master", "edge", "02.1.0", "2.7"):
            with self.assertRaises(ValueError):
                parse_semver(bad)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            go_dir = root / "gitops"
            go_dir.mkdir()
            (go_dir / "values.yaml").write_text("image: example.invalid/ci/arc-runner:2.339.1-devkit2.6.0\n", encoding="utf-8")
            (go_dir / "Dockerfile.agent").write_text("ARG AI_DEVKIT_VERSION=2.6.0\n", encoding="utf-8")

            cons = root / "consumer"
            (cons / "tools" / "ci").mkdir(parents=True)
            (cons / "tools" / "ci" / "_devkit_loader.py").write_text('PINNED_DEVKIT_VERSION = "2.5.2"\nPINNED_DEVKIT_REF = "v2.5.2"\n', encoding="utf-8")
            (cons / ".github" / "workflows").mkdir(parents=True)
            (cons / ".github" / "workflows" / "ci.yml").write_text("uses: actions/checkout@v4\n", encoding="utf-8")

            ok_rep = check_release_train("2.7.0", gitops_paths=[go_dir], consumer_root=cons)
            self.assertTrue(ok_rep["ok"], ok_rep)
            self.assertEqual(ok_rep["gitops_versions"], ["2.6.0"])
            self.assertEqual(ok_rep["consumer_versions"], ["2.5.2"])
            self.assertIn("PASS", render_release_check_markdown(ok_rep))

            # Latest tag, realistic floating refs, digest-pinned images, & version inversions fail closed
            (go_dir / "bad.yaml").write_text(
                "image: example.invalid/ci/multica-agent-runtime:latest\n"
                "image: example.invalid/ci/arc-runner:2.339.1-devkit2.8.0@sha256:abc123\n"
                "image: example.invalid/ci/arc-runner:2.339.1\n"
                "image: example.invalid/ci/arc-runner:devkit\n"
                "image: example.invalid/ci/arc-runner:<TAG>\n",
                encoding="utf-8",
            )
            (cons / "tools" / "ci" / "_devkit_loader.py").write_text('PINNED_DEVKIT_VERSION = "2.8.0"\nPINNED_DEVKIT_REF = "v2.7.0"\n', encoding="utf-8")
            (cons / ".github" / "workflows" / "ci.yml").write_text(
                "uses: org/ai-team-devkit/.github/workflows/ci.yml@main\n"
                "run: pip install git+https://github.com/org/ai-team-devkit.git@main\n"
                "uses: org/ai-team-devkit/.github/workflows/ci.yml@v2\n"
                "uses: org/ai-team-devkit/.github/workflows/ci.yml@v2.9.0\n",
                encoding="utf-8",
            )
            bad_rep = check_release_train("2.7.0", gitops_paths=[go_dir], consumer_root=cons)
            codes = {f["code"] for f in bad_rep["findings"]}
            self.assertFalse(bad_rep["ok"])
            self.assertIn("forbidden_latest_tag", codes)
            self.assertIn("consumer_loader_ref_mismatch", codes)
            self.assertIn("gitops_ahead_of_devkit", codes)
            self.assertIn("invalid_gitops_version", codes)
            self.assertIn("consumer_ahead_of_devkit", codes)

            # consumer > gitops & gitops > devkit
            (go_dir / "bad.yaml").unlink()
            (go_dir / "values.yaml").write_text("image: example.invalid/ci/arc-runner:2.339.1-devkit2.8.0\n", encoding="utf-8")
            (cons / "tools" / "ci" / "_devkit_loader.py").write_text('PINNED_DEVKIT_VERSION = "2.7.0"\nPINNED_DEVKIT_REF = "v2.7.0"\n', encoding="utf-8")
            (cons / ".github" / "workflows" / "ci.yml").write_text("uses: actions/checkout@v4\n", encoding="utf-8")
            inv = check_release_train("2.7.0", gitops_paths=[go_dir], consumer_root=cons)
            self.assertIn("gitops_ahead_of_devkit", {f["code"] for f in inv["findings"]})

            (go_dir / "values.yaml").write_text("image: example.invalid/ci/arc-runner:2.339.1-devkit2.5.2\n", encoding="utf-8")
            (go_dir / "Dockerfile.agent").write_text("ARG AI_DEVKIT_VERSION=2.5.2\n", encoding="utf-8")
            inv2 = check_release_train("2.7.0", gitops_paths=[go_dir], consumer_root=cons)
            self.assertIn("consumer_ahead_of_gitops", {f["code"] for f in inv2["findings"]})

            # Missing gitops/consumer paths fail closed & CLI exit codes
            miss = check_release_train("latest", gitops_paths=[root / "nope"], consumer_root=root / "nope2")
            self.assertEqual({"invalid_target_version", "gitops_path_missing", "consumer_repo_missing"}, {f["code"] for f in miss["findings"]})

            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc_ok = main(["release-check", "--target-version", __version__, "--gitops-path", str(go_dir), "--format", "json"])
            self.assertEqual(rc_ok, 0)
            self.assertTrue(json.loads(buf.getvalue())["ok"])

            buf_fail = io.StringIO()
            with contextlib.redirect_stdout(buf_fail):
                rc_fail = main(["release-check", "--target-version", "latest", "--format", "json"])
            self.assertEqual(rc_fail, 1)
            self.assertEqual(main(["--repo", str(root / "no-such-dir"), "release-check", "--target-version", "2.7.0", "--format", "json"]), 2)
            self.assertEqual(main(["--repo", str(root / "no-such-dir"), "migrate", "--to-v3", "--check", "--format", "json"]), 2)

    def test_v3_migration_check_read_only_and_cli_exit_codes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            clean = Path(tmp) / "clean"
            clean.mkdir()
            (clean / ".ai-devkit.json").write_text(json.dumps({
                "gates": {"options": {"evolution_sync": {"require_non_empty_ledger": True}}},
                "merge_queue": {"auto_tier2_two_team": True},
                "ci": {"web_smoke": {"dir": "web"}},
                "observability": {"max_escape_rate_pct": 5.0},
            }), encoding="utf-8")
            (clean / ".github" / "workflows").mkdir(parents=True)
            (clean / ".github" / "workflows" / "ci.yml").write_text('if [ "${AI_DEVKIT_ALLOW_DEV_VERSION:-}" = "1" ]; then exit 1; fi\n', encoding="utf-8")
            (clean / "tools" / "ci").mkdir(parents=True)
            (clean / "tools" / "ci" / "_devkit_loader.py").write_text('ALLOW_DEV_VERSION_ENV = "AI_DEVKIT_ALLOW_DEV_VERSION"\nCI_ENV_VARS = ("CI",)\nclass DevKitVersionError(RuntimeError): pass\n', encoding="utf-8")
            c_rep = check_v3_migration(clean)
            self.assertTrue(c_rep["ok"], c_rep)
            self.assertEqual(c_rep["finding_count"], 0)
            # Current ai-team-devkit repo itself passes v3 migration pre-flight cleanly
            repo_rep = check_v3_migration(Path(__file__).resolve().parents[1])
            self.assertTrue(repo_rep["ok"], repo_rep)

            legacy = Path(tmp) / "legacy"
            legacy.mkdir()
            (legacy / ".ai-devkit.json").write_text(json.dumps({
                "gates": {"gate_options": {}, "required_gitignore": [".venv"]},
                "review": {"require_two_team_review": True, "fix_backend": "multica"},
                "ci": {"frontend_dir": "web"},
                "northstar": {"max_escape_rate_pct": 3.0},
            }), encoding="utf-8")
            (legacy / "radar-loop.py").write_text("print('old')\n", encoding="utf-8")
            (legacy / "tools" / "ci").mkdir(parents=True)
            (legacy / "tools" / "ci" / "_devkit_loader.py").write_text("# comment mentions AI_DEVKIT_ALLOW_DEV_VERSION only\n", encoding="utf-8")
            (legacy / ".github" / "workflows").mkdir(parents=True)
            (legacy / ".github" / "workflows" / "ci.yml").write_text(
                "env: {AI_DEVKIT_ALLOW_DEV_VERSION: true}\n"
                "run: |\n"
                "  AI_DEVKIT_ALLOW_DEV_VERSION=1; echo ok\n"
                "  echo 'AI_DEVKIT_ALLOW_DEV_VERSION=true'\n",
                encoding="utf-8",
            )
            # Symlinked radar-loop.py pointing outside repo must be ignored
            sym_dir = Path(tmp) / "sym"
            sym_dir.mkdir()
            ext = Path(tmp) / "ext_radar.py"
            ext.write_text("x = 1\n", encoding="utf-8")
            (sym_dir / "radar-loop.py").symlink_to(ext)
            self.assertTrue(check_v3_migration(sym_dir)["ok"])

            # Corrupt YAML fails closed
            bad_yml = Path(tmp) / "bad_yml"
            bad_yml.mkdir()
            (bad_yml / ".ai-devkit.yml").write_text("gates: [unclosed\n", encoding="utf-8")
            self.assertIn("config_parse_error", {f["code"] for f in check_v3_migration(bad_yml)["findings"]})
            (bad_yml / ".ai-devkit.yml").write_text("- a\n- b\n", encoding="utf-8")
            self.assertIn("config_parse_error", {f["code"] for f in check_v3_migration(bad_yml)["findings"]})

            before = _tree_digest(legacy)
            l_rep = check_v3_migration(legacy)
            self.assertFalse(l_rep["ok"])
            bypass_lines = [f["location"].split(":")[-1] for f in l_rep["findings"] if f["code"] == "forbidden_ci_dev_bypass"]
            self.assertEqual(bypass_lines, ["1", "3"])
            l_codes = {f["code"] for f in l_rep["findings"]}
            self.assertTrue({"deprecated_config_key", "legacy_radar_loop_shim", "legacy_loader_without_ci_lock", "forbidden_ci_dev_bypass"}.issubset(l_codes))
            self.assertIn("FAIL", render_v3_migration_markdown(l_rep))
            self.assertEqual(_tree_digest(legacy), before)

            # CLI exit codes: 2 without --to-v3 --check, 0 on clean, 1 on legacy
            b_err = io.StringIO()
            with contextlib.redirect_stdout(b_err):
                self.assertEqual(main(["--repo", str(clean), "migrate", "--format", "json"]), 2)
            self.assertEqual(main(["--repo", str(clean), "migrate", "--to-v3", "--check", "--format", "md"]), 0)
            self.assertEqual(main(["--repo", str(legacy), "migrate", "--to-v3", "--check", "--format", "md"]), 1)


if __name__ == "__main__":
    unittest.main()
