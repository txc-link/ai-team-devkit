"""Tests for Issue #64 PR 1: declarative Multica projects sync & routing."""
from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from ai_devkit import cli, multica, multica_workspace, onboard
from ai_devkit.ci import multica_notify, multica_reconcile
from ai_devkit.config import DevKitConfig, load_config

_ENV = {
    "MULTICA_URL": "https://mc.example.test",
    "MULTICA_WORKSPACE_ID": "ws-test",
    "MULTICA_TOKEN": "tok-test",
}


class _Resp:
    def __init__(self, payload: object) -> None:
        self._body = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> "_Resp":
        return self

    def __exit__(self, *_: object) -> None:
        return None


def _write_cfg(root: Path, text: str) -> None:
    (root / ".ai-devkit.yml").write_text(text, encoding="utf-8")


_PROJECTS_YAML = """
project:
  name: "demo"
  slug: "acme/demo"
forge:
  provider: "github"
github:
  repo: "acme/demo"
multica:
  workspace_slug: "demo"
  projects:
    - name: "Core Engine"
      description: "Core Python modules"
      match_labels: ["area:core", "AREA:CORE"]
      match_path_prefixes: ["ai_devkit", "AI_DEVKIT"]
      default: false
    - name: "CI Automation"
      description: "CI & Radar"
      match_labels: ["area:ci"]
      match_path_prefixes: ["ai_devkit/ci"]
      default: false
    - name: "General"
      description: "Fallback bucket"
      match_labels: []
      match_path_prefixes: []
      default: true
""".lstrip()


class MulticaProjectsTests(unittest.TestCase):
    def test_config_parsing_and_fail_closed_validation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _write_cfg(root, _PROJECTS_YAML)
            cfg = load_config(root)
            self.assertEqual(len(cfg.multica_projects), 3)
            self.assertEqual(cfg.multica_projects[0]["match_labels"], ["area:core"])
            self.assertEqual(cfg.multica_projects[0]["match_path_prefixes"], ["ai_devkit"])
            self.assertTrue(cfg.multica_projects[2]["default"])

            bad_cases = {
                "scalar_root": "multica:\n  projects: invalid\n",
                "non_dict_entry": 'multica:\n  projects:\n    - "oops"\n',
                "dup_names": 'multica:\n  projects:\n    - name: "Core"\n    - name: "core"\n',
                "multi_default": 'multica:\n  projects:\n    - name: "A"\n      default: true\n    - name: "B"\n      default: true\n',
                "bad_default": 'multica:\n  projects:\n    - name: "A"\n      default: maybe\n',
                "str_bool_default": 'multica:\n  projects:\n    - name: "A"\n      default: "true"\n',
                "bad_id_int": 'multica:\n  projects:\n    - name: "A"\n      id: 123\n',
                "bad_id_ws": 'multica:\n  projects:\n    - name: "A"\n      id: " "\n',
                "bad_traversal": 'multica:\n  projects:\n    - name: "A"\n      match_path_prefixes: ["../x"]\n',
                "bad_abs": 'multica:\n  projects:\n    - name: "A"\n      match_path_prefixes: ["/abs/path"]\n',
                "bad_drive": 'multica:\n  projects:\n    - name: "A"\n      match_path_prefixes: ["C:/abs"]\n',
                "bad_home": 'multica:\n  projects:\n    - name: "A"\n      match_path_prefixes: ["~/x"]\n',
                "scalar_labels": 'multica:\n  projects:\n    - name: "A"\n      match_labels: "area:ci"\n',
                "ws_label": 'multica:\n  projects:\n    - name: "A"\n      match_labels: [" "]\n',
            }
            for label, body in bad_cases.items():
                with self.subTest(case=label):
                    _write_cfg(root, body)
                    bad_cfg = load_config(root)
                    with mock.patch("urllib.request.urlopen") as mock_open:
                        res = multica_workspace.sync_projects_to_multica(bad_cfg, env=_ENV)
                    mock_open.assert_not_called()
                    self.assertTrue(any(r["status"] == "FAIL" for r in res), res)
                    self.assertIsNone(multica.resolve_multica_project_id(bad_cfg, labels=["area:ci"], paths=["a/b.py"]))

    def test_routing_priority_longest_prefix_segment_safe_and_default(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _write_cfg(root, _PROJECTS_YAML)
            cfg = load_config(root)
            pmap = {"Core Engine": "p-core", "CI Automation": "p-ci", "General": "p-gen"}

            # Label match beats path prefix match
            self.assertEqual(
                multica.resolve_multica_project_id(cfg, labels=["area:ci"], paths=["ai_devkit/cli.py"], projects=pmap),
                "p-ci",
            )
            # Longest path prefix wins (ai_devkit/ci over ai_devkit)
            self.assertEqual(
                multica.resolve_multica_project_id(cfg, paths=["ai_devkit/ci/northstar.py"], projects=pmap),
                "p-ci",
            )
            # Segment-safe prefix prevents ai_devkit matching ai_devkit_extra or traversal ai_devkit/../other
            self.assertEqual(
                multica.resolve_multica_project_id(cfg, paths=["ai_devkit_extra/foo.py"], projects=pmap),
                "p-gen",
            )
            self.assertEqual(
                multica.resolve_multica_project_id(cfg, paths=["ai_devkit/../other/x.py"], projects=pmap),
                "p-gen",
            )
            self.assertEqual(
                multica.resolve_multica_project_id(cfg, paths=["ai_devkit//ci/a.py"], projects=pmap),
                "p-ci",
            )
            # Default fallback
            self.assertEqual(
                multica.resolve_multica_project_id(cfg, labels=["unknown"], paths=["docs/readme.md"], projects=pmap),
                "p-gen",
            )
            # Ambiguous remote project list fails closed to None
            dup_list = [{"id": "p1", "title": "Core Engine"}, {"id": "p2", "name": "core engine"}]
            self.assertIsNone(
                multica.resolve_multica_project_id(cfg, labels=["area:core"], projects=dup_list)
            )
            # Live GET /api/projects lookup
            with mock.patch(
                "ai_devkit.multica.multica_request",
                return_value={"projects": [{"id": "p-live", "title": "CI Automation"}]},
            ):
                self.assertEqual(
                    multica.resolve_multica_project_id(cfg, paths=["ai_devkit/ci/a.py"], env=_ENV),
                    "p-live",
                )

    def test_sync_projects_dry_run_idempotent_and_ambiguous(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _write_cfg(root, _PROJECTS_YAML)
            cfg = load_config(root)
            self.assertIs(onboard.sync_projects_to_multica, multica_workspace.sync_projects_to_multica)

            calls: list[tuple[str, str, dict | None]] = []

            def fake_urlopen(req, timeout=15):
                body = json.loads(req.data.decode("utf-8")) if req.data else None
                calls.append((req.method, req.full_url, body))
                if req.method == "GET":
                    return _Resp(
                        {
                            "projects": [
                                {"id": "p-core", "title": "Core Engine", "description": "Core Python modules"},
                                {"id": "p-ci", "title": "CI Automation", "description": "Old desc"},
                            ]
                        }
                    )
                return _Resp({"id": "p-new"})

            with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
                dry_res = multica_workspace.sync_projects_to_multica(cfg, dry_run=True, env=_ENV)
            self.assertEqual([c[0] for c in calls], ["GET"])
            by_dry = {r["check"]: r for r in dry_res}
            self.assertEqual(by_dry["sync_multica_project:Core Engine"]["status"], "PASS")
            self.assertEqual(by_dry["sync_multica_project:CI Automation"]["status"], "WARN")
            self.assertEqual(by_dry["sync_multica_project:General"]["status"], "WARN")

            calls.clear()
            with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
                live_res = multica_workspace.sync_projects_to_multica(cfg, env=_ENV)
            self.assertEqual({r["status"] for r in live_res}, {"PASS"})
            writes = [(m, u, b) for m, u, b in calls if m != "GET"]
            self.assertEqual(
                writes,
                [
                    ("PATCH", "https://mc.example.test/api/projects/p-ci", {"title": "CI Automation", "description": "CI & Radar"}),
                    ("POST", "https://mc.example.test/api/projects", {"title": "General", "description": "Fallback bucket"}),
                ],
            )

            # Duplicate remote project fails closed; malformed payload fails closed
            with mock.patch(
                "ai_devkit.multica_workspace.multica_request",
                return_value=[{"id": "1", "title": "General"}, {"id": "2", "name": "general"}],
            ):
                dup_res = multica_workspace.sync_projects_to_multica(cfg, env=_ENV)
            by_dup = {r["check"]: r for r in dup_res}
            self.assertEqual(by_dup["sync_multica_project:General"]["status"], "FAIL")

            with mock.patch("ai_devkit.multica_workspace.multica_request", return_value={"unexpected": []}):
                bad_shape = multica_workspace.sync_projects_to_multica(cfg, env=_ENV)
            self.assertEqual(bad_shape[0]["status"], "FAIL")

            # Configured inline id matches renamed remote title & fails closed when id missing
            inline_cfg = load_config(root)
            _write_cfg(root, _PROJECTS_YAML.replace('name: "CI Automation"', 'name: "CI Automation"\n      id: "p-ci-fixed"'))
            inline_cfg = load_config(root)
            with mock.patch(
                "ai_devkit.multica_workspace.multica_request",
                side_effect=[
                    [{"id": "p-ci-fixed", "title": "Old CI", "description": "CI & Radar"}],
                    {"id": "p-ci-fixed"},
                    {"id": "p-core-new"},
                    {"id": "p-gen-new"},
                ],
            ) as mock_sync:
                ren_res = multica_workspace.sync_projects_to_multica(inline_cfg, env=_ENV)
            self.assertEqual({r["status"] for r in ren_res}, {"PASS"})
            self.assertEqual(mock_sync.call_args_list[2].args[3], "PATCH")
            self.assertEqual(mock_sync.call_args_list[2].args[4], "/api/projects/p-ci-fixed")

            with mock.patch("ai_devkit.multica_workspace.multica_request", return_value=[]):
                miss_res = multica_workspace.sync_projects_to_multica(inline_cfg, env=_ENV)
            self.assertEqual({r["check"]: r for r in miss_res}["sync_multica_project:CI Automation"]["status"], "FAIL")

    def test_wiring_dispatch_wip_notify_reconcile_and_cli(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            inline_yaml = _PROJECTS_YAML.replace('name: "CI Automation"', 'name: "CI Automation"\n      id: "p-ci-inline"')
            _write_cfg(root, inline_yaml)
            cfg = load_config(root)

            # 1. dispatch create --dry-run resolves inline id with zero network calls (incl. backticked --scope)
            self.assertEqual(
                multica.resolve_multica_project_id(cfg, labels=["area:ci"], projects=[{"id": "1", "title": "CI Automation"}, {"id": "2", "title": "CI Automation"}]),
                "p-ci-inline",
            )
            with mock.patch("urllib.request.urlopen") as mock_open, mock.patch("ai_devkit.cli.verify_repo_project_identity", return_value=(True, "acme/demo")):
                rc = cli.main(["--repo", str(root), "dispatch", "create", "--title", "Fix CI", "--scope", "`ai_devkit/ci/a.py`,", "--dry-run"])
            self.assertEqual(rc, 0)
            mock_open.assert_not_called()

            # 2. upsert_branch_wip attaches project_id on create and preserves existing project_id on update
            with (
                mock.patch("ai_devkit.multica.verify_repo_project_identity", return_value=(True, "acme/demo")),
                mock.patch("ai_devkit.multica._collect_worktree_changed_paths", return_value=["ai_devkit/ci/radar.py"]),
                mock.patch("ai_devkit.multica.fetch_all_issues", return_value=[]),
                mock.patch("ai_devkit.multica.multica_request", return_value={"identifier": "TASK-9"}) as mock_req,
            ):
                wip = multica.upsert_branch_wip(cfg, branch="feat/ci", wt_path=root, env=_ENV)
            self.assertTrue(wip["ok"])
            self.assertEqual(mock_req.call_args.args[5]["project_id"], "p-ci-inline")

            existing_wip = {
                "id": "w-1", "identifier": "TASK-11", "title": "[WIP] feat/ci", "status": "in_progress",
                "description": "<!-- github-branch-mirror:acme/demo:feat/ci -->", "project_id": "p-manual",
            }
            with (
                mock.patch("ai_devkit.multica.verify_repo_project_identity", return_value=(True, "acme/demo")),
                mock.patch("ai_devkit.multica._collect_worktree_changed_paths", return_value=["ai_devkit/ci/radar.py"]),
                mock.patch("ai_devkit.multica.fetch_all_issues", return_value=[existing_wip]),
                mock.patch("ai_devkit.multica.multica_request", return_value={"identifier": "TASK-11"}) as mock_wupd,
            ):
                multica.upsert_branch_wip(cfg, branch="feat/ci", wt_path=root, env=_ENV)
            self.assertNotIn("project_id", mock_wupd.call_args.args[5])

            # 3. multica_notify attaches project_id on POST, preserves on PUT, backfills in comment mode, ignores null label, reads head_commit paths
            ev_path = root / "gh_ev.json"
            ev_path.write_text(json.dumps({"pull_request": {"number": 7, "title": "CI", "labels": [{"name": None}, {"name": "area:ci"}]}}), encoding="utf-8")
            with (
                mock.patch("ai_devkit.ci.multica_notify.fetch_all_issues", return_value=[]),
                mock.patch("ai_devkit.ci.multica_notify.multica_request", return_value={"identifier": "TASK-10"}) as mock_nreq,
            ):
                multica_notify.sync_ci_event_to_multica(
                    cfg, forge="github", source_branch="feat/ci", env={**_ENV, "GITHUB_EVENT_PATH": str(ev_path)}
                )
            self.assertEqual(mock_nreq.call_args.args[5]["project_id"], "p-ci-inline")

            existing_card = {
                "id": "i-7", "identifier": "TASK-7", "title": "[PR #7] CI",
                "description": "<!-- github-pr-mirror:acme/demo:7 -->", "status": "in_review", "project_id": "p-keep",
            }
            with (
                mock.patch("ai_devkit.ci.multica_notify.fetch_all_issues", return_value=[existing_card]),
                mock.patch("ai_devkit.ci.multica_notify.multica_request", return_value={}) as mock_ureq,
            ):
                multica_notify.sync_ci_event_to_multica(
                    cfg, forge="github", source_branch="feat/ci", env={**_ENV, "GITHUB_EVENT_PATH": str(ev_path)}
                )
            self.assertNotIn("project_id", mock_ureq.call_args.args[5])

            no_pid_card = {k: v for k, v in existing_card.items() if k != "project_id"}
            with (
                mock.patch("ai_devkit.ci.multica_notify.fetch_all_issues", return_value=[no_pid_card]),
                mock.patch("ai_devkit.ci.multica_notify.multica_request", return_value={}) as mock_creq,
            ):
                multica_notify.sync_ci_event_to_multica(
                    cfg, forge="github", mode="comment", source_branch="feat/ci", env={**_ENV, "GITHUB_EVENT_PATH": str(ev_path)}
                )
            put_calls = [c for c in mock_creq.call_args_list if c.args[3] == "PUT"]
            self.assertEqual(len(put_calls), 1)
            self.assertEqual(put_calls[0].args[5]["project_id"], "p-ci-inline")

            push_ev = root / "gh_push.json"
            push_ev.write_text(json.dumps({"head_commit": {"message": "ci", "modified": ["ai_devkit/ci/northstar.py"]}}), encoding="utf-8")
            push_dry = multica_notify.sync_ci_event_to_multica(
                cfg, forge="github", source_branch="feat/p", dry_run=True, env={**_ENV, "GITHUB_EVENT_PATH": str(push_ev)}
            )
            self.assertEqual(push_dry["project_id"], "p-ci-inline")

            # 4. multica_reconcile backfills missing project_id
            fake_gh = mock.MagicMock()
            fake_gh.repo = "acme/demo"
            fake_gh.get_pull_request.return_value = {"state": "open", "draft": False, "labels": [{"name": "area:ci"}], "head": {"sha": "abc12345"}}
            reconcile_calls: list[tuple[str, str, dict | None]] = []

            def fake_rec_req(url, tok, ws, method, path, body=None):
                reconcile_calls.append((method, path, body))
                if method == "GET" and path == "/api/projects":
                    return [{"id": "p-ci", "title": "CI Automation"}]
                return {}

            rec = multica_reconcile.reconcile_multica_board_impl(
                cfg, fake_gh, repo_slug="acme/demo", env=_ENV,
                fetch_issues_fn=lambda *_: [{
                    "id": "i-8", "identifier": "TASK-8", "title": "[PR #8] CI",
                    "description": "<!-- github-pr-mirror:acme/demo:8 -->", "status": "in_review",
                }],
                request_fn=fake_rec_req,
            )
            self.assertTrue(rec["ok"])
            self.assertEqual(rec["updated"][0]["project_id"], "p-ci-inline")
            self.assertEqual(reconcile_calls[-1][2]["project_id"], "p-ci-inline")

            # Reconcile checks path prefixes before falling back to remote default project
            path_gh = mock.MagicMock()
            path_gh.repo = "acme/demo"
            path_gh.get_pull_request.return_value = {"state": "open", "draft": False, "labels": [], "head": {"sha": "def12345"}}
            path_gh.list_pr_files.return_value = ["ai_devkit/ci/a.py"]
            rec_path = multica_reconcile.reconcile_multica_board_impl(
                cfg, path_gh, repo_slug="acme/demo", env=_ENV,
                fetch_issues_fn=lambda *_: [{
                    "id": "i-9", "identifier": "TASK-9", "title": "[PR #9] Path",
                    "description": "<!-- github-pr-mirror:acme/demo:9 -->", "status": "in_review",
                }],
                request_fn=lambda *a, **kw: [{"id": "p-gen-remote", "title": "General"}] if len(a) > 3 and a[3] == "GET" else {},
            )
            self.assertEqual(rec_path["updated"][0]["project_id"], "p-ci-inline")

            # 5. CLI sync --sync-multica-projects exit codes (0 when inline id exists, 1 when missing)
            with mock.patch.dict(os.environ, _ENV, clear=False), mock.patch(
                "ai_devkit.multica_workspace.multica_request",
                return_value=[{"id": "p-ci-inline", "title": "CI Automation", "description": "CI & Radar"}],
            ):
                self.assertEqual(cli.main(["--repo", str(root), "sync", "--sync-multica-projects", "--dry-run"]), 0)
            with mock.patch.dict(os.environ, _ENV, clear=False), mock.patch(
                "ai_devkit.multica_workspace.multica_request", return_value=[]
            ):
                self.assertEqual(cli.main(["--repo", str(root), "sync", "--sync-multica-projects", "--dry-run"]), 1)

            empty_cfg = DevKitConfig(repo_root=root)
            self.assertIsNone(multica.resolve_multica_project_id(empty_cfg, labels=["area:ci"]))


if __name__ == "__main__":
    unittest.main()
