"""Unit and L4 integration tests for multi-repo GitLab MR Radar daemon & Draft Revert MR."""
from __future__ import annotations

import base64
import io
import json
from pathlib import Path
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

from ai_devkit.cli import main as cli_main
from ai_devkit.ci.gitlab_radar_daemon import (
    build_gitlab_git_env,
    derive_gitlab_server_url,
    load_gitlab_daemon_config,
    parse_gitlab_repos,
    run_gitlab_daemon,
    run_gitlab_radar_cycle,
)
from ai_devkit.ci.mq_safety import create_revert_pr, create_revert_pr_github
from ai_devkit.ci.radar_daemon_l4 import run_repo_l4_loops
from ai_devkit.config import DevKitConfig
from ai_devkit.forge.gitlab_client import GitLabClient
from ai_devkit.orchestration.contracts import DispatchResult, TaskSpec


class _StubAdapter:
    backend_name = "multica"

    def __init__(self) -> None:
        self.tasks: list[TaskSpec] = []

    def submit(self, task: TaskSpec) -> DispatchResult:
        self.tasks.append(task)
        return DispatchResult(True, self.backend_name, "submitted", external_id=f"CARD-{len(self.tasks)}")

    def observe(self, external_id: str) -> DispatchResult:
        return DispatchResult(True, self.backend_name, "observed", external_id=external_id)

    def steer(self, external_id: str, note: str) -> DispatchResult:
        return DispatchResult(True, self.backend_name, "steered", external_id=external_id)

    def cancel(self, external_id: str) -> DispatchResult:
        return DispatchResult(True, self.backend_name, "cancelled", external_id=external_id)


class _StubGitLabClient(GitLabClient):
    def __init__(self, project_id: str = "42", token: str = "glpat-test", api_url: str = "https://gitlab.example/api/v4") -> None:
        super().__init__(project_id, token, api_url=api_url)
        self.responses: dict[tuple[str, str], object] = {}
        self.paginated: dict[str, list[dict]] = {}
        self.calls: list[tuple[str, str, dict | None]] = []

    def req(self, method: str, path: str, body: dict | None = None):  # type: ignore[override]
        self.calls.append((method, path, body))
        if (method, path) in self.responses:
            return self.responses[(method, path)]
        for (m, pfx), val in self.responses.items():
            if m == method and path.startswith(pfx):
                return val
        return {}

    def req_paginated(self, path: str, *, per_page: int = 100, max_pages: int = 10):  # type: ignore[override]
        self.calls.append(("PAGINATED", path, None))
        for pfx, val in self.paginated.items():
            if path.startswith(pfx):
                return list(val)
        return []


class GitLabRadarDaemonAndL4Tests(unittest.TestCase):
    def test_parse_repos_server_url_and_git_env_security(self) -> None:
        self.assertEqual(parse_gitlab_repos("42, org/sub/app, 42, /team/api/"), ("42", "org/sub/app", "team/api"))
        with self.assertRaises(ValueError):
            parse_gitlab_repos("org/../evil")
        with self.assertRaises(ValueError):
            parse_gitlab_repos("bad repo;rm")

        self.assertEqual(derive_gitlab_server_url("https://gitlab.example/api/v4/"), "https://gitlab.example")
        with self.assertRaises(ValueError):
            derive_gitlab_server_url("ftp://gitlab.example/api/v4")

        git_env = build_gitlab_git_env(
            "secret-gl-tok",
            gitlab_server_url="https://gitlab.example",
            base_env={"GITLAB_TOKEN": "leak", "CI_JOB_TOKEN": "leak2", "PATH": "/usr/bin"},
        )
        self.assertNotIn("GITLAB_TOKEN", git_env)
        self.assertNotIn("CI_JOB_TOKEN", git_env)
        self.assertEqual(git_env["GIT_TERMINAL_PROMPT"], "0")
        self.assertEqual(git_env["GIT_CONFIG_KEY_0"], "http.https://gitlab.example/.extraheader")
        expected_b64 = base64.b64encode(b"oauth2:secret-gl-tok").decode("ascii")
        self.assertEqual(git_env["GIT_CONFIG_VALUE_0"], f"AUTHORIZATION: basic {expected_b64}")

    def test_load_config_validation_and_clamping(self) -> None:
        with self.assertRaises(ValueError):
            load_gitlab_daemon_config(env={"RADAR_REPOS": "42"})
        with self.assertRaises(ValueError):
            load_gitlab_daemon_config(env={"RADAR_REPOS": "42", "GITLAB_API_URL": "https://gl.example/api/v4", "RADAR_SELF_HEAL_PREAUTHORIZED_PATHS": "**"})

        cfg = load_gitlab_daemon_config(
            env={
                "RADAR_REPOS": "42,org/app",
                "AI_DEVKIT_GITLAB_API_URL": "https://gl.example/api/v4",
                "RADAR_POLL_SECONDS": "3",
                "RADAR_RECONCILE_SECONDS": "5",
                "RADAR_ENABLE_REVIEW_LOOP": "1",
                "RADAR_ENABLE_SELF_HEAL": "true",
                "RADAR_AUTO_TIER1": "1",
            }
        )
        self.assertEqual(cfg.poll_seconds, 15)
        self.assertEqual(cfg.reconcile_seconds, 60)
        self.assertEqual(cfg.gitlab_server_url, "https://gl.example")
        self.assertTrue(cfg.enable_review_loop)
        self.assertTrue(cfg.enable_self_heal)
        self.assertTrue(cfg.auto_tier1)

    def test_cycle_isolates_repo_errors_resolves_numeric_id_and_writes_heartbeat(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            tok_file = work / "gitlab_token"
            tok_file.write_text("glpat-file-tok\n", encoding="utf-8")
            dcfg = load_gitlab_daemon_config(
                env={
                    "RADAR_REPOS": "42,org/bad",
                    "AI_DEVKIT_GITLAB_API_URL": "https://gl.example/api/v4",
                    "RADAR_WORK_DIR": str(work),
                    "RADAR_GITLAB_TOKEN_FILE": str(tok_file),
                    "RADAR_ENABLE_REVIEW_LOOP": "1",
                },
                dry_run=True,
            )
            good_client = _StubGitLabClient("42")
            good_client.responses[("GET", "projects/42/")] = {"id": 42, "path_with_namespace": "org/good"}
            bad_client = _StubGitLabClient("org/bad")

            def fake_queue(cfg, **kwargs):
                if kwargs.get("project_id") == "org%2Fbad":
                    raise RuntimeError("boom")
                return {"queue_length": 0, "decision": "idle"}

            seen_sync: list[str] = []
            seen_l4: list[str] = []

            summary = run_gitlab_radar_cycle(
                dcfg,
                clients={"42": good_client, "org/bad": bad_client},
                do_reconcile=True,
                sync_repo_fn=lambda path, *_a, **_kw: seen_sync.append(path) or False,
                queue_fn=fake_queue,
                reconcile_fn=lambda cfg, client, **kw: {"ok": True, "checked": 1, "updated": []},
                l4_runner_fn=lambda cfg, client, **kw: seen_l4.append(kw["repo"]) or {"review_loop": []},
                now_fn=lambda: 1700000000.0,
            )
            self.assertEqual(summary["forge"], "gitlab")
            self.assertIn("42", summary["repos"])
            self.assertIn("org/bad", summary["errors"])
            self.assertEqual(seen_sync, ["org/good", "org/bad"])
            self.assertEqual(seen_l4, ["org/good"])
            self.assertTrue((work / "heartbeat").is_file())

    def test_l4_review_loop_and_self_heal_draft_revert_mr_on_gitlab(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = DevKitConfig(repo_root=root, forge_provider="gitlab", project_slug="org/app", gitlab_project_id="42")
            head_sha = "a" * 40
            merge_sha = "b" * 40
            gl = _StubGitLabClient("42", token="glpat-l4", api_url="https://gl.example/api/v4")

            # Open MR for review_loop + merged culprit MR for self_heal
            gl.paginated["projects/42/merge_requests?state=opened"] = [
                {
                    "iid": 11,
                    "sha": head_sha,
                    "title": "feat: add endpoint",
                    "description": "ready",
                    "source_branch": "feat/ep",
                    "target_branch": "main",
                    "labels": ["Tier-2"],
                    "author": {"id": 1, "username": "codex-dev"},
                }
            ]
            gl.paginated["projects/42/merge_requests?state=merged"] = [
                {
                    "iid": 10,
                    "merged_at": "2026-12-24T01:00:00Z",
                    "target_branch": "main",
                    "merge_commit_sha": merge_sha,
                    "title": "feat: risky change",
                }
            ]
            gl.paginated["projects/42/merge_requests/11/diffs"] = [{"new_path": "app/api.py", "old_path": "app/api.py"}]
            gl.paginated["projects/42/merge_requests/11/commits"] = [
                {"id": head_sha, "message": "feat: x\n\nAI-Author-Model: codex", "parent_ids": ["0" * 40]}
            ]
            gl.paginated["projects/42/merge_requests/11/discussions"] = []
            gl.paginated["projects/42/merge_requests/11/notes"] = []
            gl.paginated["projects/42/merge_requests/10/diffs"] = [{"new_path": "app/core.py", "old_path": "app/core.py"}]
            gl.responses[("GET", f"projects/42/pipelines?sha={head_sha}")] = [{"id": 50, "status": "success", "sha": head_sha}]
            gl.responses[("GET", "projects/42/pipelines?ref=main")] = [{"id": 51, "status": "failed", "sha": merge_sha, "web_url": "https://gl.example/p/51"}]
            gl.paginated["projects/42/pipelines/51/jobs"] = [{"id": 501, "name": "unit-tests", "status": "failed", "allow_failure": False}]

            bots_json = json.dumps([{"name": "claude-reviewer", "model": "claude", "role": "reviewer"}])
            dcfg = load_gitlab_daemon_config(
                env={
                    "RADAR_REPOS": "42",
                    "AI_DEVKIT_GITLAB_API_URL": "https://gl.example/api/v4",
                    "RADAR_WORK_DIR": str(root / "work"),
                    "RADAR_ENABLE_REVIEW_LOOP": "1",
                    "RADAR_ENABLE_SELF_HEAL": "1",
                    "RADAR_REVIEW_BOTS": bots_json,
                },
                dry_run=False,
            )
            adapter = _StubAdapter()
            captured_revert: dict[str, object] = {}

            def fake_create_revert(_cfg, client, **kwargs):
                captured_revert.update(kwargs)
                captured_revert["forge"] = getattr(client, "forge", "")
                return {"ok": True, "action": "created", "mr_iid": 99, "pr_number": 99, "draft": True}

            with patch("ai_devkit.ci.radar_daemon_l4.create_revert_pr", side_effect=fake_create_revert):
                out = run_repo_l4_loops(cfg, gl, repo="org/app", daemon_cfg=dcfg, adapter_factory=lambda _c, _e: adapter, now_fn=lambda: 1700000100.0)

            self.assertEqual(len(out["review_loop"]), 1)
            self.assertEqual(out["review_loop"][0]["action"], "dispatch_review")
            self.assertEqual(out["self_heal"]["triage"], "open_draft_revert")
            self.assertEqual(captured_revert["forge"], "gitlab")
            self.assertEqual(captured_revert["original_pr_number"], 10)
            git_env = captured_revert["git_env"]
            self.assertEqual(git_env["GIT_CONFIG_KEY_0"], "http.https://gl.example/.extraheader")
            self.assertEqual(git_env["GIT_CONFIG_VALUE_0"], "AUTHORIZATION: basic " + base64.b64encode(b"oauth2:glpat-l4").decode("ascii"))

            # Verify create_revert_pr dry-run formats GitLab MR title & alias compatibility
            self.assertIs(create_revert_pr_github, create_revert_pr)
            dry = create_revert_pr(cfg, gl, merge_commit_sha=merge_sha, original_pr_number=10, dry_run=True)
            self.assertTrue(dry["ok"])
            self.assertIn("MR !10", dry["title"])

    def test_cli_radar_daemon_forge_gitlab_dispatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            buf = io.StringIO()
            with patch("ai_devkit.ci.gitlab_radar_daemon.run_gitlab_daemon", return_value=[{"forge": "gitlab"}]) as mock_run:
                with redirect_stdout(buf):
                    rc = cli_main([
                        "ci", "radar-daemon", "--forge", "gitlab",
                        "--api-url", "https://gl.example/api/v4",
                        "--repos", "42,org/app",
                        "--work-dir", tmp,
                        "--auto-tier1", "--once", "--dry-run", "--json",
                    ])
            self.assertEqual(rc, 0)
            mock_run.assert_called_once()
            dcfg = mock_run.call_args[0][0]
            self.assertEqual(dcfg.repos, ("42", "org/app"))
            self.assertTrue(dcfg.auto_tier1)
            self.assertTrue(dcfg.dry_run)

        # Missing API URL fails closed with exit code 2
        with patch.dict("os.environ", {}, clear=True):
            rc_err = cli_main(["ci", "radar-daemon", "--forge", "gitlab", "--repos", "42", "--once"])
        self.assertEqual(rc_err, 2)


    def test_real_process_gitlab_queue_and_health_radar_signature_integration(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            cfg = load_gitlab_daemon_config(
                env={
                    "RADAR_REPOS": "txc-link/demo",
                    "AI_DEVKIT_GITLAB_API_URL": "https://gitlab.example/api/v4",
                    "RADAR_WORK_DIR": str(work),
                    "RADAR_AUTO_TIER1": "1",
                    "RADAR_AUTO_TIER2_TWO_TEAM": "1",
                }
            )
            stub = _StubGitLabClient(project_id="txc-link/demo", token="glpat-real-sig")
            stub.responses[("GET", "projects/txc-link%2Fdemo/repository/branches/main")] = {"commit": {"id": "abc1234"}}
            stub.responses[("GET", "projects/txc-link%2Fdemo/merge_requests")] = []
            stub.responses[("GET", "projects/txc-link%2Fdemo")] = {"path_with_namespace": "txc-link/demo"}
            res = run_gitlab_radar_cycle(
                cfg,
                clients={"txc-link/demo": stub},
                do_reconcile=False,
                sync_repo_fn=lambda *a, **kw: False,
            )
            self.assertEqual(res["errors"], {}, res)
            self.assertEqual(res["repos"]["txc-link/demo"]["queue"]["action"], "idle")
            self.assertIn("radar", res["repos"]["txc-link/demo"])

            radar_only_cfg = load_gitlab_daemon_config(
                env={
                    "RADAR_REPOS": "txc-link/demo",
                    "AI_DEVKIT_GITLAB_API_URL": "https://gitlab.example/api/v4",
                    "RADAR_WORK_DIR": str(work),
                    "RADAR_ONLY": "1",
                }
            )
            res2 = run_gitlab_radar_cycle(
                radar_only_cfg,
                clients={"txc-link/demo": stub},
                do_reconcile=False,
                sync_repo_fn=lambda *a, **kw: False,
            )
            self.assertEqual(res2["errors"], {}, res2)
            self.assertEqual(res2["repos"]["txc-link/demo"]["queue"]["action"], "radar_only")

if __name__ == "__main__":
    unittest.main()
