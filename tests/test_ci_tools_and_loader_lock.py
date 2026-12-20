"""Unit tests for parallel_pytest, frontend_smoke_qa, loader CI hard-lock, and CI template guards."""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import types
import unittest
from unittest import mock

from ai_devkit import __version__
from ai_devkit.ci import frontend_smoke_qa, parallel_pytest
from ai_devkit.cli import main as cli_main
from ai_devkit.config import DevKitConfig
from ai_devkit.loader_guard import (
    DevKitLoaderPolicyError,
    active_ci_env_vars,
    assert_no_ci_dev_version_bypass,
    render_devkit_loader_template,
)
from ai_devkit.scaffold import init_repository

REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_rendered_loader(path: Path):
    spec = importlib.util.spec_from_file_location("rendered_devkit_loader_test", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class ParallelPytestTests(unittest.TestCase):
    def test_discover_partition_and_url_rewrite(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            u1 = root / "test_alpha.py"
            u2 = root / "test_beta.py"
            db = root / "test_store.py"
            u1.write_text("def test_a(): assert 1\n", encoding="utf-8")
            u2.write_text("def test_b(): assert 2\n", encoding="utf-8")
            db.write_text("import os\nDSN = os.getenv('CUSTOM_DB_MARKER')\n", encoding="utf-8")

            found = parallel_pytest.discover_test_files([str(root)])
            self.assertEqual(len(found), 3)

            rx = parallel_pytest.build_db_stateful_regex(("CUSTOM_DB_MARKER",))
            shards = dict(parallel_pytest.partition_test_files(found, workers=3, isolate_db_per_shard=False, db_pattern_re=rx))
            self.assertEqual(shards["shard-db"], [db])
            isolated = parallel_pytest.partition_test_files(found, workers=2, isolate_db_per_shard=True, db_pattern_re=rx)
            self.assertEqual(len(isolated), 2)
            self.assertNotIn("shard-db", dict(isolated))

        rewritten = parallel_pytest.rewrite_pg_url_db("postgresql+psycopg://u:p@localhost:5432/main?sslmode=disable", "shard_1")
        self.assertEqual(rewritten, "postgresql+psycopg://u:p@localhost:5432/shard_1?sslmode=disable")
        self.assertEqual(parallel_pytest._normalize_psycopg_dsn(rewritten), "postgresql://u:p@localhost:5432/shard_1?sslmode=disable")

    def test_pg_provisioning_drop_and_require_pg_shards_fail_closed(self):
        executed: list[str] = []

        class _FakeCursor:
            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

            def execute(self, stmt, params=None):
                executed.append(f"{stmt}|{params}")

        class _FakeConn:
            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

            def cursor(self):
                return _FakeCursor()

        class _FakeSqlObj:
            def __init__(self, text: str):
                self.text = text

            def format(self, *args):
                return _FakeSqlObj(self.text.format(*[a.text if isinstance(a, _FakeSqlObj) else str(a) for a in args]))

            def __str__(self):
                return self.text

        fake_sql = types.SimpleNamespace(SQL=lambda s: _FakeSqlObj(s), Identifier=lambda s: _FakeSqlObj(f'"{s}"'))
        fake_psycopg = types.SimpleNamespace(connect=lambda *_a, **_kw: _FakeConn(), sql=fake_sql)

        with mock.patch.dict(sys.modules, {"psycopg": fake_psycopg, "psycopg.sql": fake_sql}):
            prov = parallel_pytest._provision_pg_shard_dbs(
                ["shard-1", "shard-2"],
                pg_env_keys=("DATABASE_URL",),
                env={"DATABASE_URL": "postgresql://u:p@db:5432/app_tpl"},
                db_prefix="demo_ps",
            )
            self.assertIsNotNone(prov)
            shard_dbs, admin_dsn, tpl_db = prov
            self.assertEqual(tpl_db, "app_tpl")
            self.assertEqual(set(shard_dbs.keys()), {"shard-1", "shard-2"})
            parallel_pytest._drop_pg_shard_dbs(shard_dbs, admin_dsn)
            joined = "\n".join(executed)
            self.assertIn("state = 'idle'", joined)
            self.assertIn("CREATE DATABASE", joined)
            self.assertIn("DROP DATABASE IF EXISTS", joined)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "test_a.py").write_text("assert True\n", encoding="utf-8")
            (root / "test_b.py").write_text("assert True\n", encoding="utf-8")
            with mock.patch.object(parallel_pytest, "_provision_pg_shard_dbs", return_value=None):
                rc = parallel_pytest.run_parallel_pytest(
                    [str(root)],
                    workers=2,
                    require_pg_shards=True,
                    env={"DATABASE_URL": "postgresql://u:p@db:5432/app_tpl"},
                )
            self.assertEqual(rc, 1)

    def test_cli_parallel_pytest_passthrough_after_double_dash(self):
        with mock.patch.object(parallel_pytest, "run_parallel_pytest", return_value=0) as m_run:
            rc = cli_main(["ci", "parallel-pytest", "tests/unit", "--workers", "3", "--", "-k", "smoke"])
        self.assertEqual(rc, 0)
        self.assertEqual(m_run.call_args.args[0], ["tests/unit"])
        self.assertEqual(m_run.call_args.kwargs["workers"], 3)
        self.assertEqual(m_run.call_args.kwargs["extra_args"], ["-k", "smoke"])


class FrontendSmokeQaTests(unittest.TestCase):
    def test_safe_next_env_strips_ci_secrets(self):
        env = frontend_smoke_qa.build_safe_next_env(
            {
                "PATH": "/usr/bin",
                "NEXT_PUBLIC_API": "https://api.example.com",
                "GITLAB_TOKEN": "glpat-secret",
                "GITHUB_TOKEN": "ghp-secret",
                "AWS_SECRET_ACCESS_KEY": "secret",
            },
            port=4123,
        )
        self.assertEqual(env["NEXT_PUBLIC_API"], "https://api.example.com")
        self.assertEqual(env["PORT"], "4123")
        self.assertNotIn("GITLAB_TOKEN", env)
        self.assertNotIn("GITHUB_TOKEN", env)
        self.assertNotIn("AWS_SECRET_ACCESS_KEY", env)

    def test_skip_without_build_id_dry_run_and_dual_forge_posting(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = DevKitConfig(repo_root=root, ci_frontend_dir="web", ci_frontend_routes=("/", "/health"))
            out_dir = root / "qa-out"

            # Clean skip without .next/BUILD_ID.
            self.assertEqual(frontend_smoke_qa.run_frontend_smoke_qa(cfg, output_dir=str(out_dir)), 0)
            # Fail closed with require_build=True.
            self.assertEqual(frontend_smoke_qa.run_frontend_smoke_qa(cfg, output_dir=str(out_dir), require_build=True), 1)

            # Dry-run renders markdown report.
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = frontend_smoke_qa.run_frontend_smoke_qa(cfg, output_dir=str(out_dir), dry_run=True)
            self.assertEqual(rc, 0)
            self.assertIn("/health", buf.getvalue())

            sample = [{"route": "/", "status": 200, "durationMs": 50, "consoleErrors": [], "pageErrors": [], "screenshot": "home.png", "ok": True}]
            # GitHub branch posts PR comment and appends step summary.
            summary_file = root / "summary.md"
            with mock.patch.object(frontend_smoke_qa, "run_playwright_routes", return_value=sample), mock.patch.object(
                frontend_smoke_qa.GitHubClient, "upsert_pr_comment", return_value="created"
            ) as m_gh:
                rc_gh = frontend_smoke_qa.run_frontend_smoke_qa(
                    cfg,
                    forge="github",
                    base_url="http://127.0.0.1:9999",
                    output_dir=str(out_dir),
                    env={
                        "GITHUB_ACTIONS": "true",
                        "GITHUB_REPOSITORY": "acme/demo",
                        "GITHUB_PR_NUMBER": "12",
                        "GITHUB_TOKEN": "tok",
                        "GITHUB_STEP_SUMMARY": str(summary_file),
                    },
                )
            self.assertEqual(rc_gh, 0)
            m_gh.assert_called_once()
            self.assertIn("<!-- ai-devkit-qa-smoke -->", summary_file.read_text(encoding="utf-8"))

            # GitLab branch upserts paginated MR note.
            with mock.patch.object(frontend_smoke_qa, "run_playwright_routes", return_value=sample), mock.patch.object(
                frontend_smoke_qa, "gitlab_get_paginated", return_value=[{"id": 9, "body": "<!-- ai-devkit-qa-smoke --> old"}]
            ), mock.patch.object(frontend_smoke_qa, "gitlab_request", return_value={}) as m_gl:
                rc_gl = frontend_smoke_qa.run_frontend_smoke_qa(
                    cfg,
                    forge="gitlab",
                    base_url="http://127.0.0.1:9999",
                    output_dir=str(out_dir),
                    env={
                        "GITLAB_CI": "true",
                        "CI_API_V4_URL": "https://gitlab.example.com/api/v4",
                        "CI_PROJECT_ID": "42",
                        "CI_MERGE_REQUEST_IID": "7",
                        "GITLAB_TOKEN": "gl-tok",
                    },
                )
            self.assertEqual(rc_gl, 0)
            self.assertEqual(m_gl.call_args.kwargs["method"], "PUT")


class LoaderCiHardLockTests(unittest.TestCase):
    def test_loader_guard_blocks_dev_version_bypass_in_all_ci_envs(self):
        self.assertEqual(active_ci_env_vars({}), [])
        assert_no_ci_dev_version_bypass({"AI_DEVKIT_ALLOW_DEV_VERSION": "1"})  # allowed locally
        for ci_var in ("CI", "GITHUB_ACTIONS", "GITLAB_CI"):
            with self.assertRaises(DevKitLoaderPolicyError) as ctx:
                assert_no_ci_dev_version_bypass({ci_var: "true", "AI_DEVKIT_ALLOW_DEV_VERSION": "1"})
            self.assertIn(ci_var, str(ctx.exception))

    def test_rendered_loader_template_blocks_ci_bypass_and_validates_version(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            init_repository(root, project_name="demo", with_loader=True)
            loader_path = root / "tools" / "ci" / "_devkit_loader.py"
            self.assertTrue(loader_path.is_file())
            rendered = loader_path.read_text(encoding="utf-8")
            self.assertNotIn("__PINNED_DEVKIT_VERSION__", rendered)
            self.assertIn(f'PINNED_DEVKIT_VERSION = "{__version__}"', rendered)

            mod = _load_rendered_loader(loader_path)
            for ci_var in ("CI", "GITHUB_ACTIONS", "GITLAB_CI"):
                with mock.patch.dict(os.environ, {ci_var: "true", "AI_DEVKIT_ALLOW_DEV_VERSION": "1"}, clear=False):
                    with self.assertRaises(mod.DevKitVersionError):
                        mod.ensure_devkit_importable()

            # CLI startup rejects CI bypass with exit code 2.
            err_buf = io.StringIO()
            with mock.patch.dict(os.environ, {"GITLAB_CI": "true", "AI_DEVKIT_ALLOW_DEV_VERSION": "yes"}, clear=False), contextlib.redirect_stderr(err_buf):
                rc = cli_main(["--version"])
            self.assertEqual(rc, 2)
            self.assertIn("GITLAB_CI", err_buf.getvalue())

    def test_ci_templates_contain_fail_closed_allow_dev_version_guard(self):
        gl_raw = (REPO_ROOT / "ai_devkit" / "templates" / "gitlab-ci.yml.tmpl").read_text(encoding="utf-8")
        gh_raw = (REPO_ROOT / "ai_devkit" / "templates" / "github_ci.yml.tmpl").read_text(encoding="utf-8")
        gl_txt = gl_raw.format(ci_python_image="python:3.12-slim", runner_tags_yaml="    - docker")
        gh_txt = gh_raw.format(default_branch="main", github_runner="ubuntu-latest")
        for txt in (gl_txt, gh_txt):
            self.assertIn("AI_DEVKIT_ALLOW_DEV_VERSION", txt)
            self.assertIn("forbidden in CI (fail-closed)", txt)
            self.assertIsNotNone(re.search(r"1\|true\|yes", txt))


if __name__ == "__main__":
    unittest.main()
