"""Tests for hardened dual-forge Merge Queue, Slash Commands, Conflict Fast-Fail, Health Radar & Overlap Notifier."""
from __future__ import annotations

from pathlib import Path
import subprocess
import tempfile
import unittest

from unittest import mock

from ai_devkit.ci import (
    conflict_fast_fail,
    github_merge_queue,
    health_radar,
    merge_queue,
    overlap_notifier,
    review_fix_dispatch,
)
from ai_devkit.config import DevKitConfig


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True)


class _FakeGitHub:
    def __init__(self, roles: dict[str, dict[str, object]]):
        self.roles = roles
        self.labeled: list[tuple[int, str]] = []
        self.rebased: list[int] = []

    def get_collaborator_role(self, login: str, user_obj=None):
        return self.roles.get(login, {"username": login, "access_level": 0, "bot": False})

    def set_pr_labels(self, number, *, current_labels=None, add="", remove=""):
        self.labeled.append((int(number), add or f"-{remove}"))
        return True

    def update_pr_branch(self, number):
        self.rebased.append(int(number))
        return {"message": "ok"}


class MergeQueueAndRadarTests(unittest.TestCase):
    def setUp(self):
        self.cfg = DevKitConfig(repo_root=Path("."), project_name="demo", default_branch="main")

    def test_human_upvote_and_tier3_actor_sod_verification(self):
        members = {
            1: {"id": 1, "username": "dev1", "access_level": 30, "bot": False},
            2: {"id": 2, "username": "maint1", "access_level": 40, "bot": False},
            3: {"id": 3, "username": "project_1_bot_abc", "access_level": 40, "bot": True},
        }
        # Bot upvote rejected.
        self.assertEqual(merge_queue.verify_human_upvote([{"name": "thumbsup", "user": {"id": 3, "username": "project_1_bot_abc"}}], mr_author_id=1, members=members), (False, ""))
        # Non-maintainer self-approval rejected.
        self.assertEqual(merge_queue.verify_human_upvote([{"name": "thumbsup", "user": {"id": 1, "username": "dev1"}}], mr_author_id=1, members=members), (False, ""))
        # Maintainer approval accepted.
        self.assertEqual(merge_queue.verify_human_upvote([{"name": "thumbsup", "user": {"id": 2, "username": "maint1"}}], mr_author_id=1, members=members), (True, "maint1"))
        # Empty members fail-closed.
        self.assertEqual(merge_queue.verify_tier3_label_actor([{"action": "add", "label": {"name": "tier3:approved"}, "user": {"id": 2}}], members={}), (False, ""))
        # Developer cannot apply tier3:approved.
        events = [{"action": "add", "label": {"name": "tier3:approved"}, "user": {"id": 1}}]
        self.assertEqual(merge_queue.verify_tier3_label_actor(events, members=members), (False, ""))
        # Maintainer can apply tier3:approved.
        events_ok = [{"action": "add", "label": {"name": "tier3:approved"}, "user": {"id": 2}}]
        self.assertEqual(merge_queue.verify_tier3_label_actor(events_ok, members=members), (True, "maint1"))

    def test_preemptive_rebase_vs_merge_method_policy(self):
        mr = {
            "draft": False,
            "labels": ["mq:ready"],
            "upvotes": 1,
            "blocking_discussions_resolved": True,
            "has_conflicts": False,
            "diverged_commits_count": 3,
            "head_pipeline": {"id": 9, "status": "running"},
        }
        dec_ff, _ = merge_queue.evaluate_mr_candidate(self.cfg, mr, changed_files=["src/app.py"], require_ff_rebase=True)
        self.assertEqual(dec_ff, "rebase")
        dec_merge, _ = merge_queue.evaluate_mr_candidate(self.cfg, mr, changed_files=["src/app.py"], require_ff_rebase=False)
        self.assertEqual(dec_merge, "wait_ci")

    def test_github_slash_command_permissions_and_routing(self):
        gh = _FakeGitHub(
            {
                "alice": {"username": "alice", "access_level": 30, "bot": False},
                "lead": {"username": "lead", "access_level": 40, "bot": False},
                "ci[bot]": {"username": "ci[bot]", "access_level": 40, "bot": True},
            }
        )
        self.assertFalse(github_merge_queue.handle_slash_command(gh, 10, "/enqueue", "ci[bot]")["ok"])  # type: ignore[arg-type]
        self.assertFalse(github_merge_queue.handle_slash_command(gh, 10, "/approve-tier3", "alice")["ok"])  # type: ignore[arg-type]
        self.assertEqual(github_merge_queue.handle_slash_command(gh, 10, "/approve-tier3", "lead")["action"], "labeled_tier3_approved")  # type: ignore[arg-type]
        self.assertEqual(github_merge_queue.handle_slash_command(gh, 10, "/enqueue", "alice")["action"], "labeled_mq_ready")  # type: ignore[arg-type]
        self.assertEqual(github_merge_queue.handle_slash_command(gh, 10, "/rebase", "alice")["action"], "triggered_update_branch")  # type: ignore[arg-type]
        self.assertEqual(github_merge_queue.handle_slash_command(gh, 10, "plain comment", "lead")["action"], "ignored_no_command")  # type: ignore[arg-type]

    def test_conflict_fast_fail_detects_real_merge_conflict(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _git(root, "init", "-b", "main")
            _git(root, "config", "user.email", "t@example.com")
            _git(root, "config", "user.name", "T")
            (root / "app.py").write_text("x = 1\n", encoding="utf-8")
            _git(root, "add", "app.py")
            _git(root, "commit", "-m", "base")

            _git(root, "checkout", "-b", "feat/c")
            (root / "app.py").write_text("x = 2\n", encoding="utf-8")
            _git(root, "commit", "-am", "feat change")

            _git(root, "checkout", "main")
            (root / "app.py").write_text("x = 3\n", encoding="utf-8")
            _git(root, "commit", "-am", "main change")

            rc, msg, files = conflict_fast_fail.check_mr_conflicts(root, "main", "feat/c")
            self.assertEqual(rc, 1)
            self.assertIn("app.py", files)
            self.assertIn("FAIL-FAST", msg)

    def test_health_radar_states_and_overlap_parser(self):
        self.assertEqual(health_radar.classify_mr_health_state({"state": "merged"}, "Tier-1")["card_status"], "done")
        self.assertEqual(health_radar.classify_mr_health_state({"state": "opened", "has_conflicts": True}, "Tier-2")["card_status"], "blocked")
        warn = health_radar.build_stacked_target_warning({"iid": 12, "target_branch": "feat/a"}, {"iid": 11}, forge="github")
        self.assertIn("PR `#12`", warn)
        self.assertIn("`main`", warn)
        self.assertEqual(
            overlap_notifier.parse_overlap_targets([{"mr": "[PR #8] x", "files": ["a.py", "a.py", "b.py"]}]),
            [{"iid": 8, "files": ["a.py", "b.py"]}],
        )
        self.assertFalse(overlap_notifier.is_overlap_relevant("docs/README.md"))
        self.assertTrue(overlap_notifier.is_overlap_relevant("ai_devkit/cli.py"))

    def test_tier1_human_labeled_does_not_stall_waiting_for_ai_review(self):
        mr = {
            "draft": False,
            "labels": ["mq:ready"],
            "upvotes": 0,
            "blocking_discussions_resolved": True,
            "has_conflicts": False,
            "diverged_commits_count": 0,
            "head_pipeline": {"id": 10, "status": "success"},
        }
        dec_human, _ = merge_queue.evaluate_mr_candidate(
            self.cfg, mr, changed_files=["docs/guide.md"], ai_p1_count=None, require_ai_zero_p1=False
        )
        self.assertEqual(dec_human, "merge")
        dec_auto_wait, _ = merge_queue.evaluate_mr_candidate(
            self.cfg, mr, changed_files=["docs/guide.md"], ai_p1_count=None, require_ai_zero_p1=True
        )
        self.assertEqual(dec_auto_wait, "wait_ci")
        dec_auto_block, _ = merge_queue.evaluate_mr_candidate(
            self.cfg, mr, changed_files=["docs/guide.md"], ai_p1_count=1, require_ai_zero_p1=True
        )
        self.assertEqual(dec_auto_block, "dequeue")

    def test_configurable_comment_markers_and_circuit_breaker_camelcase(self):
        import datetime as dt

        custom_cfg = DevKitConfig(
            repo_root=Path("."),
            conflict_marker="<!-- custom-conflict -->",
            stacked_target_marker="<!-- custom-stacked -->",
            mq_status_marker="<!-- custom-status -->",
        )
        c_body = health_radar.build_conflict_alert_body(
            {"iid": 7, "source_branch": "feat/x", "target_branch": "main"},
            main_sha="12345678abcd",
            marker=custom_cfg.conflict_marker,
        )
        s_body = health_radar.build_stacked_target_warning(
            {"iid": 7, "target_branch": "feat/p"}, {"iid": 6}, marker=custom_cfg.stacked_target_marker
        )
        self.assertTrue(c_body.startswith("<!-- custom-conflict -->"))
        self.assertTrue(s_body.startswith("<!-- custom-stacked -->"))

        now = dt.datetime(2026, 12, 20, 12, 0, tzinfo=dt.timezone.utc)
        issues = [
            {"description": "<!-- custom-fix:42:7:aaaa1111 -->", "createdAt": (now - dt.timedelta(hours=1)).isoformat()},
            {"description": "<!-- custom-fix:42:7:bbbb2222 -->", "created_at": (now - dt.timedelta(hours=2)).isoformat()},
        ]
        counts = review_fix_dispatch.count_dispatch_window(
            issues, "42", 7, marker_prefix="custom-fix", now=now
        )
        self.assertEqual(counts["item_24h"], 2)
        self.assertEqual(counts["global_24h"], 2)
        ok, reason = review_fix_dispatch.check_dispatch_circuit_breaker(
            issues, "42", 7, max_per_item_day=2, marker_prefix="custom-fix", now=now
        )
        self.assertFalse(ok)
        self.assertIn("item_limit", reason)
        ok_unlim, _ = review_fix_dispatch.check_dispatch_circuit_breaker(
            issues, "42", 7, max_per_day=0, max_per_item_day=0, marker_prefix="custom-fix", now=now
        )
        self.assertTrue(ok_unlim)

    def test_v21_dispatch_bot_routing_label_swap_and_rate_limit_comment(self):
        self.assertEqual(review_fix_dispatch.bot_author_model("uni-ai-pi-bot"), "pi")
        self.assertEqual(review_fix_dispatch.bot_author_model("uni-ai-claude-bot"), "claude")
        self.assertEqual(review_fix_dispatch.bot_author_model("uni-ai-codex-worker"), "codex")
        self.assertEqual(
            review_fix_dispatch.resolve_bot_agent(["ai:fix-review", "bot:pi"], "uni-ai-codex-worker"),
            "uni-ai-pi-bot",
        )
        self.assertEqual(
            review_fix_dispatch.resolve_bot_agent(
                ["ai:fix-review", "bot:custom"],
                "uni-ai-codex-worker",
                routing={"bot:custom": "custom-bot"},
            ),
            "custom-bot",
        )

        cfg = DevKitConfig(
            repo_root=Path("."),
            project_name="demo",
            github_repo="acme/demo",
            multica_url="https://mc.example",
            multica_workspace_id="ws-1",
            review_fix_agent="uni-ai-codex-worker",
        )
        fake_gh = mock.Mock()
        fake_gh.get_pull_request.return_value = {
            "head": {"sha": "abcdef123456", "ref": "ai/feat-1"},
            "base": {"ref": "main"},
            "labels": [{"name": "ai:fix-review"}, {"name": "bot:claude"}],
            "mergeable": True,
        }
        fake_gh.list_review_threads.return_value = [
            {
                "id": "PRRT_1",
                "isResolved": False,
                "path": "src/a.py",
                "line": 12,
                "comments": {"nodes": [{"databaseId": 9988, "body": "P1 null deref"}]},
            }
        ]
        fake_gh.list_issue_comments.return_value = []
        created_payloads: list[dict] = []

        def _fake_mc(url, tok, ws, method, path, body=None):
            if method == "POST" and path == "/api/issues":
                created_payloads.append(body)
                return {"id": "iss-1", "identifier": "DEMO-2"}
            return {}

        with (
            mock.patch.object(DevKitConfig, "resolve_multica_auth", return_value=("https://mc.example", "ws-1", "tok")),
            mock.patch.object(DevKitConfig, "resolve_github_auth", return_value=("https://api.github.com", "acme/demo", "gh-tok")),
            mock.patch.object(review_fix_dispatch, "GitHubClient", return_value=fake_gh),
            mock.patch.object(review_fix_dispatch, "fetch_all_issues", return_value=[]),
            mock.patch.object(review_fix_dispatch, "find_sandbox_agent_id", return_value="agent-claude-1"),
            mock.patch.object(review_fix_dispatch, "multica_request", side_effect=_fake_mc),
        ):
            res = review_fix_dispatch.dispatch_fix_task(cfg, forge="github", number=7, mode="auto")
        self.assertTrue(res["ok"])
        self.assertEqual(res["agent"], "uni-ai-claude-bot")
        self.assertIn("comment_id=9988", created_payloads[0]["description"])
        self.assertIn("AI-Author-Model: claude", created_payloads[0]["description"])
        fake_gh.set_pr_labels.assert_called_once_with(
            7, current_labels=["ai:fix-review", "bot:claude"], add="ai:fixing", remove="ai:fix-review"
        )
        fake_gh.upsert_pr_comment.assert_called_once()

        # Circuit breaker posts rate-limit warning comment on GitHub PR.
        fake_gh.reset_mock()
        with (
            mock.patch.object(DevKitConfig, "resolve_multica_auth", return_value=("https://mc.example", "ws-1", "tok")),
            mock.patch.object(DevKitConfig, "resolve_github_auth", return_value=("https://api.github.com", "acme/demo", "gh-tok")),
            mock.patch.object(review_fix_dispatch, "GitHubClient", return_value=fake_gh),
            mock.patch.object(review_fix_dispatch, "fetch_all_issues", return_value=[]),
            mock.patch.object(review_fix_dispatch, "check_dispatch_circuit_breaker", return_value=(False, "circuit_breaker_item_limit (2/2)")),
        ):
            cb_res = review_fix_dispatch.dispatch_fix_task(cfg, forge="github", number=7, mode="review")
        self.assertFalse(cb_res["ok"])
        self.assertEqual(cb_res["action"], "blocked")
        fake_gh.upsert_pr_comment.assert_called_once()

    def test_v21_radar_no_dispatch_and_mq_tier2_zero_p1_gate(self):
        fake_gh = mock.Mock()
        fake_gh.list_pull_requests.side_effect = [
            [{"number": 3, "labels": [{"name": "ai:fix-review"}], "draft": False}],
            [],
        ]
        fake_gh.get_pull_request.return_value = {
            "number": 3, "state": "open", "draft": False,
            "head": {"ref": "ai/fix-1", "sha": "abc123"},
            "base": {"ref": "main", "sha": "def456"},
            "labels": [{"name": "ai:fix-review"}],
            "mergeable": True,
        }
        fake_gh.list_pr_files.return_value = ["src/a.py"]
        dispatcher = mock.Mock()
        out = github_merge_queue.run_github_health_radar(
            self.cfg, fake_gh, dispatch_fixes=False, fix_dispatcher_fn=dispatcher
        )
        self.assertEqual(out["fix_dispatches"], [])
        dispatcher.assert_not_called()

        cfg_t2 = DevKitConfig(repo_root=Path("."), project_name="demo", default_branch="main")
        cfg_t2.mq_require_ai_zero_p1_tiers = ("Tier-1", "Tier-2")  # type: ignore[attr-defined]
        fake_gh_mq = mock.Mock()
        fake_gh_mq.list_pull_requests.return_value = [
            {"number": 9, "labels": [{"name": "mq:ready"}], "draft": False}
        ]
        pr_norm = {
            "number": 9, "title": "feat", "sha": "aaa111", "source_branch": "feat/t2",
            "target_branch": "main", "draft": False, "labels": ["mq:ready"],
            "upvotes": 0, "author": {"id": 1}, "has_conflicts": False,
            "blocking_discussions_resolved": True, "diverged_commits_count": 0,
            "head_pipeline": {"id": 1, "status": "success"},
        }
        with (
            mock.patch.object(github_merge_queue, "_enrich_pr", return_value=(pr_norm, ["src/x.py"], [], {}, [])),
            mock.patch.object(github_merge_queue, "verify_human_label_actor", return_value=(True, "maint")),
            mock.patch.object(github_merge_queue, "_fetch_pr_ai_p1_github", return_value=2),
        ):
            res = github_merge_queue.process_github_queue(cfg_t2, fake_gh_mq, dry_run=True)
        self.assertEqual(res["decision"], "dequeue")
        self.assertIn("2 P1 blocker", res["reason"])


if __name__ == "__main__":
    unittest.main()
