"""Regression tests for Multica board status sync, cancelled guard, pagination & reconciliation."""
from __future__ import annotations

import datetime as dt
import io
import json
from contextlib import redirect_stdout
from pathlib import Path
import unittest
from unittest import mock

from ai_devkit import multica
from ai_devkit.ci import multica_notify
from ai_devkit.cli import main as cli_main
from ai_devkit.config import DevKitConfig

REPO_ROOT = Path(__file__).resolve().parents[1]


class MulticaSyncAndReconcileTests(unittest.TestCase):
    def test_compute_board_status_merge_sticky_and_cancelled_ignored(self) -> None:
        self.assertEqual(
            multica_notify.compute_board_status(
                is_default_branch_merge=True, is_draft=False, pipeline_status="failed"
            ),
            "done",
        )
        self.assertEqual(
            multica_notify.compute_board_status(
                is_default_branch_merge=True, is_draft=False, pipeline_status="cancelled"
            ),
            "done",
        )
        self.assertEqual(
            multica_notify.compute_board_status(
                is_default_branch_merge=False, is_draft=False, pipeline_status="cancelled"
            ),
            "",
        )
        self.assertEqual(
            multica_notify.compute_board_status(
                is_default_branch_merge=False, is_draft=False, pipeline_status="skipped"
            ),
            "",
        )
        self.assertEqual(
            multica_notify.compute_board_status(
                is_default_branch_merge=False, is_draft=False, pipeline_status="failure"
            ),
            "blocked",
        )

    def test_sync_skips_cancelled_never_downgrades_done_and_promotes_legacy_wip(self) -> None:
        cfg = DevKitConfig(
            repo_root=Path("."), project_name="demo", github_repo="acme/demo",
            forge_provider="github", work_item_prefix="DEMO",
        )
        mc_env = {
            "GITHUB_REPOSITORY": "acme/demo",
            "AI_DEVKIT_MULTICA_URL": "https://mc.example",
            "AI_DEVKIT_MULTICA_WORKSPACE_ID": "ws-1",
            "AI_DEVKIT_MULTICA_TOKEN": "tok",
        }
        calls: list[tuple[str, str, dict]] = []

        def _fake_mc(url, tok, ws, method, path, body=None):
            calls.append((method, path, body or {}))
            return {}

        # Cancelled pipeline skips without touching Multica.
        with mock.patch.object(multica_notify, "multica_request", side_effect=_fake_mc):
            res_cancel = multica_notify.sync_ci_event_to_multica(
                cfg, forge="github", pr_number=21, source_branch="feat/x",
                pipeline_status="cancelled", env=mc_env,
            )
        self.assertTrue(res_cancel["skipped"])
        self.assertEqual(calls, [])

        # Existing `done` card is never downgraded by delayed failure.
        done_card = [
            {
                "id": "done-21", "identifier": "DEMO-21", "title": "[PR #21] feat",
                "description": "<!-- github-pr-mirror:acme/demo:21 -->", "status": "done",
            }
        ]
        with (
            mock.patch.object(multica_notify, "fetch_all_issues", return_value=done_card),
            mock.patch.object(multica_notify, "multica_request", side_effect=_fake_mc),
        ):
            res_keep = multica_notify.sync_ci_event_to_multica(
                cfg, forge="github", pr_number=21, source_branch="feat/x",
                pipeline_status="failed", env=mc_env,
            )
        self.assertEqual(res_keep["action"], "skipped_terminal_done")
        self.assertEqual(res_keep["status"], "done")
        self.assertEqual(calls, [])

        # Legacy gitlab-branch-mirror WIP card promotes in place on GitHub PR event.
        legacy_wip = [
            {
                "id": "wip-22", "identifier": "DEMO-22", "title": "[WIP] feat/legacy",
                "description": "<!-- gitlab-branch-mirror:159:feat/legacy -->\n<!-- source:local-worktree -->",
                "status": "in_progress",
            }
        ]
        with (
            mock.patch.object(multica_notify, "fetch_all_issues", return_value=legacy_wip),
            mock.patch.object(multica_notify, "multica_request", side_effect=_fake_mc),
        ):
            res_promo = multica_notify.sync_ci_event_to_multica(
                cfg, forge="github", pr_number=22, mr_title="feat: legacy",
                source_branch="feat/legacy", pipeline_status="success", env=mc_env,
            )
        self.assertEqual(res_promo["action"], "updated")
        self.assertEqual(res_promo["identifier"], "DEMO-22")
        self.assertTrue(calls[0][2]["title"].startswith("[PR #22]"))
        self.assertIn("<!-- github-pr-mirror:acme/demo:22 -->", calls[0][2]["description"])

    def test_fetch_all_issues_handles_server_page_clamp_and_wip_dual_markers(self) -> None:
        all_items = [{"id": f"id-{i}", "identifier": f"T-{i}"} for i in range(125)]

        def _fake_req(url, tok, ws, method, path, body=None):
            off = int(path.split("offset=")[1].split("&")[0])
            return {"issues": all_items[off : off + 50], "total": 125}

        with mock.patch.object(multica, "multica_request", side_effect=_fake_req):
            got = multica.fetch_all_issues("https://mc.example", "tok", "ws-1")
        self.assertEqual(len(got), 125)

        dual_cfg = DevKitConfig(
            repo_root=Path("."), project_name="demo", gitlab_project_id="159",
            github_repo="acme/demo", forge_provider="auto",
        )
        p_dual = multica.build_local_wip_card_payload(
            dual_cfg, branch="feat/d", worktree_name="wt", head_sha="12345678",
            subject="demo", ahead=1, dirty=0,
        )
        self.assertIn("<!-- gitlab-branch-mirror:159:feat/d -->", p_dual["description"])
        self.assertIn("<!-- github-branch-mirror:acme/demo:feat/d -->", p_dual["description"])

        gh_cfg = DevKitConfig(
            repo_root=Path("."), project_name="demo", github_repo="acme/demo", forge_provider="github",
        )
        p_gh = multica.build_local_wip_card_payload(
            gh_cfg, branch="feat/g", worktree_name="wt", head_sha="12345678",
            subject="demo", ahead=1, dirty=0,
        )
        self.assertNotIn("gitlab-branch-mirror", p_gh["description"])
        self.assertIn("<!-- github-branch-mirror:acme/demo:feat/g -->", p_gh["description"])

    def test_reconcile_covers_custom_prefix_urls_blocked_recovery_fix_cards_and_wip(self) -> None:
        cfg = DevKitConfig(
            repo_root=Path("."), project_name="demo", github_repo="acme/demo",
            forge_provider="github", fix_marker_prefix="custom-fix-review",
        )
        mc_env = {
            "AI_DEVKIT_MULTICA_URL": "https://mc.example",
            "AI_DEVKIT_MULTICA_WORKSPACE_ID": "ws-1",
            "AI_DEVKIT_MULTICA_TOKEN": "tok",
        }
        issues = [
            # Custom fix prefix on merged PR -> done
            {"id": "c1", "identifier": "D-1", "title": "[Fix-review] PR #10",
             "description": "<!-- custom-fix-review:acme/demo:10:aaa11111 -->", "status": "in_progress"},
            # Manual card with plain PR URL on merged PR -> done
            {"id": "c2", "identifier": "D-2", "title": "Manual task",
             "description": "See https://github.com/acme/demo/pull/10", "status": "blocked"},
            # Blocked open PR whose HEAD CI is now green -> in_review
            {"id": "c3", "identifier": "D-3", "title": "[PR #20] open",
             "description": "<!-- github-pr-mirror:acme/demo:20 -->", "status": "blocked"},
            # Fix card round 1 superseded by round 2 -> cancelled
            {"id": "f1", "identifier": "D-4", "title": "[Fix-review] PR #20 R1",
             "description": "<!-- custom-fix-review:acme/demo:20:bbb22222 -->",
             "status": "in_progress", "created_at": "2026-12-22T01:00:00Z"},
            # Fix card round 2 whose HEAD moved -> done
            {"id": "f2", "identifier": "D-5", "title": "[Fix-review] PR #20 R2",
             "description": "<!-- custom-fix-review:acme/demo:20:bbb22222:r2 -->",
             "status": "in_progress", "created_at": "2026-12-22T02:00:00Z"},
            # Fix card on PR with ai:fix-failed -> blocked
            {"id": "f3", "identifier": "D-6", "title": "[Fix-review] PR #30",
             "description": "<!-- custom-fix-review:acme/demo:30:ccc33333 -->",
             "status": "in_progress", "created_at": "2026-12-22T02:00:00Z"},
            # Fix card on PR whose fix labels cleared -> cancelled
            {"id": "f4", "identifier": "D-7", "title": "[Fix-review] PR #40",
             "description": "<!-- custom-fix-review:acme/demo:40:ddd44444 -->",
             "status": "in_progress", "created_at": "2026-12-22T02:00:00Z"},
            # Orphan WIP branch whose PR merged -> done
            {"id": "w1", "identifier": "D-8", "title": "[WIP] feat/merged-br",
             "description": "<!-- github-branch-mirror:acme/demo:feat/merged-br -->\n<!-- source:local-worktree -->",
             "status": "in_progress"},
            # Duplicate WIP branch whose PR already has a mirror card (D-3) -> cancelled
            {"id": "w2", "identifier": "D-9", "title": "[WIP] feat/open-br",
             "description": "<!-- github-branch-mirror:acme/demo:feat/open-br -->\n<!-- source:local-worktree -->",
             "status": "in_progress"},
        ]

        fake_gh = mock.Mock(repo="acme/demo")

        def _get_pr(num: int):
            if num == 10:
                return {"state": "closed", "merged_at": "2026-12-22T00:00:00Z", "draft": False, "head": {"sha": "aaa11111ffff"}, "labels": []}
            if num == 20:
                return {"state": "open", "merged_at": None, "draft": False, "head": {"sha": "99998888ffff"}, "labels": [{"name": "ai:fixing"}]}
            if num == 30:
                return {"state": "open", "merged_at": None, "draft": False, "head": {"sha": "ccc33333ffff"}, "labels": [{"name": "ai:fix-failed"}]}
            return {"state": "open", "merged_at": None, "draft": False, "head": {"sha": "ddd44444ffff"}, "labels": [{"name": "tier:2"}]}

        fake_gh.get_pull_request.side_effect = _get_pr
        fake_gh.get_commit_check_status.return_value = {"status": "success"}
        fake_gh.list_pull_requests.return_value = [
            {"number": 10, "state": "closed", "merged_at": "2026-12-22T00:00:00Z", "head": {"ref": "feat/merged-br"}},
            {"number": 20, "state": "open", "merged_at": None, "head": {"ref": "feat/open-br"}},
        ]
        calls: list[tuple[str, dict]] = []
        with (
            mock.patch.object(multica_notify, "fetch_all_issues", return_value=issues),
            mock.patch.object(multica_notify, "multica_request", side_effect=lambda u, t, w, m, p, b=None: calls.append((p, b or {}))),
        ):
            rec = multica_notify.reconcile_multica_board(
                cfg, fake_gh, env=mc_env, now=dt.datetime(2026, 12, 22, 12, 0, tzinfo=dt.timezone.utc)
            )
        self.assertEqual(
            {u["identifier"]: u["to"] for u in rec["updated"]},
            {
                "D-1": "done",
                "D-2": "done",
                "D-3": "in_review",
                "D-4": "cancelled",
                "D-5": "done",
                "D-6": "blocked",
                "D-7": "cancelled",
                "D-8": "done",
                "D-9": "cancelled",
            },
        )
        self.assertEqual(len(calls), 9)

    def test_cli_multica_reconcile_and_cancelled_workflow_mapping(self) -> None:
        ci_live = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        ci_tmpl = (REPO_ROOT / "ai_devkit" / "templates" / "github_ci.yml.tmpl").read_text(encoding="utf-8")
        for text in (ci_live, ci_tmpl):
            self.assertIn('cancelled) STATUS="cancelled" ;;', text)
            self.assertNotIn('failure|cancelled|timed_out) STATUS="failed" ;;', text)

        buf = io.StringIO()
        with (
            mock.patch.object(multica_notify, "reconcile_multica_board", return_value={"ok": True, "checked": 0, "updated": []}),
            redirect_stdout(buf),
        ):
            rc = cli_main(["ci", "multica-reconcile", "--repo-slug", "acme/demo", "--dry-run"])
        self.assertEqual(rc, 0)
        self.assertTrue(json.loads(buf.getvalue())["ok"])


if __name__ == "__main__":
    unittest.main()
