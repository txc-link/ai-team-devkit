"""Integration & unit tests for Wave 2: safe worktree GC CLI and L3 Tier-2 two-team auto-enqueue."""
from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

from ai_devkit import worktree_gc
from ai_devkit.ci import github_merge_queue, merge_queue
from ai_devkit.cli import build_parser, main as cli_main
from ai_devkit.config import DevKitConfig, load_config
from ai_devkit.gates.two_team_sod import is_auto_tier2_two_team_enabled


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True)
    return proc.stdout.strip()


class _FakeGLClient:
    def __init__(self, responses: dict[str, object], raw_responses: dict[str, str] | None = None):
        self.responses = responses
        self.raw_responses = raw_responses or {}
        self.calls: list[tuple[str, str, dict | None]] = []

    def req(self, method: str, path: str, body: dict | None = None):
        self.calls.append((method, path, body))
        if method == "GET":
            if path in self.responses:
                return self.responses[path]
            stripped = path.replace("&per_page=100&page=1", "").replace("?per_page=100&page=1", "")
            if stripped in self.responses:
                return self.responses[stripped]
            base = path.split("?", 1)[0]
            if base in self.responses:
                return self.responses[base]
            if "per_page=" in path and "page=1" not in path:
                return []
            return {}
        return {"id": 99}

    def req_raw(self, path: str) -> str:
        if path in self.raw_responses:
            return self.raw_responses[path]
        raise FileNotFoundError(path)


class WorktreeGcTests(unittest.TestCase):
    def _build_worktree_fixture(self, tmp_path: Path) -> dict[str, Path]:
        remote = tmp_path / "remote.git"
        main_wt = tmp_path / "main-repo"
        wt_root = tmp_path / "wts"
        wt_root.mkdir()
        _git(tmp_path, "init", "--bare", str(remote))
        _git(tmp_path, "init", "-b", "main", str(main_wt))
        _git(main_wt, "config", "user.email", "t@example.org")
        _git(main_wt, "config", "user.name", "Tester")
        (main_wt / "README.md").write_text("root\n", encoding="utf-8")
        _git(main_wt, "add", "README.md")
        _git(main_wt, "commit", "-m", "initial")
        _git(main_wt, "remote", "add", "origin", str(remote))
        _git(main_wt, "push", "-u", "origin", "main")

        def _add_wt(name: str, branch: str, filename: str, *, push_upstream: bool = False) -> Path:
            wt = wt_root / name
            _git(main_wt, "worktree", "add", "-b", branch, str(wt), "origin/main")
            _git(wt, "config", "user.email", "t@example.org")
            _git(wt, "config", "user.name", "Tester")
            (wt / filename).write_text(f"{name}\n", encoding="utf-8")
            _git(wt, "add", filename)
            _git(wt, "commit", "-m", f"feat: {name}")
            if push_upstream:
                _git(wt, "push", "-u", "origin", branch)
            return wt

        # 1. Merged into origin/main & clean -> eligible (merged_git)
        wt_merged = _add_wt("merged-clean", "feat/merged-clean", "m1.txt")
        _git(main_wt, "merge", "--no-ff", "feat/merged-clean", "-m", "merge m1")
        _git(main_wt, "push", "origin", "main")

        # 2. Squashed/deleted on remote (NOT ancestor of main) & clean -> eligible (remote_gone)
        wt_gone = _add_wt("remote-gone", "feat/remote-gone", "g1.txt", push_upstream=True)
        _git(main_wt, "push", "origin", "--delete", "feat/remote-gone")
        _git(main_wt, "fetch", "--prune", "origin")

        # 3. Marked merged by PR dict & clean -> eligible (merged_pr)
        wt_merged_pr = _add_wt("merged-pr", "feat/merged-pr", "mp1.txt")

        # 4. Merged into origin/main, BUT dirty -> PROTECTED
        wt_dirty = _add_wt("dirty-merged", "feat/dirty-merged", "d1.txt")
        _git(main_wt, "merge", "--no-ff", "feat/dirty-merged", "-m", "merge d1")
        _git(main_wt, "push", "origin", "main")
        (wt_dirty / "untracked.tmp").write_text("keep me\n", encoding="utf-8")

        # 5. Merged into origin/main & clean, BUT has OPEN PR -> PROTECTED
        wt_open_pr = _add_wt("open-pr", "feat/open-pr", "o1.txt")
        _git(main_wt, "merge", "--no-ff", "feat/open-pr", "-m", "merge o1")
        _git(main_wt, "push", "origin", "main")

        # 6. Active unmerged branch with live remote -> KEPT
        wt_active = _add_wt("active-unmerged", "feat/active", "a1.txt", push_upstream=True)

        # 7. Manually deleted directory -> prunable entry cleaned by `git worktree prune`
        wt_stale = _add_wt("stale-missing", "feat/stale", "s1.txt")
        shutil.rmtree(wt_stale)

        return {
            "main": main_wt,
            "merged": wt_merged,
            "gone": wt_gone,
            "merged_pr": wt_merged_pr,
            "dirty": wt_dirty,
            "open_pr": wt_open_pr,
            "active": wt_active,
            "stale": wt_stale,
        }

    def test_dry_run_default_and_apply_protections_with_prune(self):
        with tempfile.TemporaryDirectory() as tmp:
            paths = self._build_worktree_fixture(Path(tmp))
            cfg = DevKitConfig(repo_root=paths["main"], default_branch="main")

            # Dry-run removes nothing and does not prune.
            dry = worktree_gc.run_worktree_gc(
                cfg,
                apply=False,
                open_branches={"feat/open-pr"},
                merged_branches={"feat/merged-pr": {"iid": 99}},
                current_cwd=paths["main"],
            )
            self.assertTrue(dry["ok"])
            self.assertTrue(dry["dry_run"])
            self.assertFalse(dry["pruned"])
            self.assertEqual(dry["would_remove_count"], 3)
            self.assertEqual(dry["removed_count"], 0)
            self.assertEqual(len(dry["prunable_entries"]), 1)
            for key in ("main", "merged", "gone", "merged_pr", "dirty", "open_pr", "active"):
                self.assertTrue(paths[key].is_dir(), f"{key} must stay on dry-run")

            by_branch = {a["branch"]: a for a in dry["actions"]}
            self.assertEqual(by_branch["main"]["action"], "protected_primary")
            self.assertEqual(by_branch["feat/dirty-merged"]["action"], "protected_dirty")
            self.assertEqual(by_branch["feat/open-pr"]["action"], "protected_open_pr")
            self.assertEqual(by_branch["feat/active"]["action"], "kept_active_unmerged")
            self.assertEqual(by_branch["feat/merged-clean"]["action"], "would_remove")
            self.assertIn("merged_git", by_branch["feat/merged-clean"]["reason"])
            self.assertEqual(by_branch["feat/remote-gone"]["action"], "would_remove")
            self.assertIn("remote_gone", by_branch["feat/remote-gone"]["reason"])
            self.assertEqual(by_branch["feat/merged-pr"]["action"], "would_remove")
            self.assertIn("merged_pr", by_branch["feat/merged-pr"]["reason"])

            # Apply removes ONLY eligible clean worktrees & prunes stale directory entry.
            res = worktree_gc.run_worktree_gc(
                cfg,
                apply=True,
                open_branches={"feat/open-pr"},
                merged_branches={"feat/merged-pr": {"iid": 99}},
                current_cwd=paths["main"],
            )
            self.assertTrue(res["ok"], res)
            self.assertTrue(res["pruned"])
            self.assertEqual(res["removed_count"], 3)
            for key in ("merged", "gone", "merged_pr"):
                self.assertFalse(paths[key].exists(), f"{key} should be removed")
            for key in ("main", "dirty", "open_pr", "active"):
                self.assertTrue(paths[key].is_dir(), f"{key} must be protected")

            porcelain = _git(paths["main"], "worktree", "list", "--porcelain")
            self.assertNotIn("stale-missing", porcelain)

    def test_current_worktree_protection_and_repushed_branch_protection(self):
        with tempfile.TemporaryDirectory() as tmp:
            paths = self._build_worktree_fixture(Path(tmp))
            # Invoking from inside merged-clean protects it as current worktree.
            cfg_cur = DevKitConfig(repo_root=paths["merged"], default_branch="main")
            res = worktree_gc.run_worktree_gc(
                cfg_cur,
                apply=True,
                open_branches=set(),
                merged_branches={},
                current_cwd=paths["merged"],
            )
            self.assertTrue(res["ok"])
            self.assertTrue(paths["merged"].is_dir())
            by_branch = {a["branch"]: a for a in res["actions"]}
            self.assertEqual(by_branch["feat/merged-clean"]["action"], "protected_current_worktree")

            # Re-pushed branch reusing an old merged PR branch name with a different SHA is protected.
            _git(paths["active"], "push", "origin", "feat/active")
            active_sha = _git(paths["active"], "rev-parse", "HEAD")
            res_re = worktree_gc.run_worktree_gc(
                DevKitConfig(repo_root=paths["main"], default_branch="main"),
                apply=False,
                open_branches=set(),
                merged_branches={"feat/active": {"iid": 10, "sha": "0000000011111111"}},
                current_cwd=paths["main"],
            )
            self.assertNotEqual(active_sha[:8], "00000000")
            by_br2 = {a["branch"]: a for a in res_re["actions"]}
            self.assertEqual(by_br2["feat/active"]["action"], "kept_repushed_after_merge")

    def test_apply_refuses_when_open_prs_unverified_and_cli_entrypoints(self):
        with tempfile.TemporaryDirectory() as tmp:
            paths = self._build_worktree_fixture(Path(tmp))
            cfg = DevKitConfig(repo_root=paths["main"], default_branch="main", forge_provider="github")
            with mock.patch.object(worktree_gc, "fetch_open_and_merged", side_effect=RuntimeError("network down")):
                refused = worktree_gc.run_worktree_gc(cfg, apply=True, forge="github", offline=False)
            self.assertFalse(refused["ok"])
            self.assertFalse(refused["pruned"])
            self.assertEqual(refused["removed_count"], 0)
            self.assertTrue(paths["merged"].is_dir())

            # CLI `worktree-gc` defaults to dry-run.
            buf_dry = io.StringIO()
            with contextlib.redirect_stdout(buf_dry):
                rc_dry = cli_main(["--repo", str(paths["main"]), "worktree-gc", "--offline", "--json"])
            self.assertEqual(rc_dry, 0)
            payload_dry = json.loads(buf_dry.getvalue())
            self.assertTrue(payload_dry["dry_run"])
            self.assertTrue(paths["merged"].is_dir())

            # CLI `radar gc-worktrees --offline --apply` removes clean merged/gone worktrees & prunes.
            buf_apply = io.StringIO()
            with contextlib.redirect_stdout(buf_apply):
                rc_apply = cli_main(
                    ["--repo", str(paths["main"]), "radar", "gc-worktrees", "--offline", "--apply", "--json"]
                )
            self.assertEqual(rc_apply, 0)
            payload_apply = json.loads(buf_apply.getvalue())
            self.assertTrue(payload_apply["pruned"])
            self.assertFalse(paths["merged"].exists())
            self.assertFalse(paths["gone"].exists())
            self.assertTrue(paths["dirty"].is_dir())
            self.assertTrue(paths["active"].is_dir())


class Tier2AutoEnqueueTests(unittest.TestCase):
    def _make_gh_pr(
        self,
        num: int,
        *,
        body: str,
        draft: bool = False,
        labels: list[str] | None = None,
        has_conflicts: bool = False,
        resolved: bool = True,
        ci_status: str = "success",
        diverged: int = 0,
    ) -> dict:
        return {
            "number": num,
            "title": f"PR {num}",
            "description": body,
            "sha": f"aaa{num:05d}",
            "source_branch": f"feat/pr-{num}",
            "target_branch": "main",
            "draft": draft,
            "labels": list(labels or []),
            "upvotes": 0,
            "author": {"id": 1},
            "has_conflicts": has_conflicts,
            "detailed_merge_status": "conflict" if has_conflicts else "mergeable",
            "blocking_discussions_resolved": resolved,
            "diverged_commits_count": diverged,
            "head_pipeline": {"id": num, "status": ci_status},
        }

    def test_config_and_env_parsing_defaults_false(self):
        self.assertFalse(DevKitConfig(repo_root=Path(".")).auto_tier2_two_team)
        variants = (
            ("risk_tiers:\n  auto_tier2_two_team: true\n", True),
            ("merge_queue:\n  auto_tier2_two_team: on\n", True),
            ("review:\n  auto_tier2_two_team: yes\n", True),
            ("ci:\n  auto_tier2_two_team: 1\n", True),
            ("risk_tiers:\n  auto_tier2_two_team: false\n", False),
        )
        for text, expected in variants:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                (root / ".ai-devkit.yml").write_text(text, encoding="utf-8")
                cfg = load_config(root)
                self.assertEqual(cfg.auto_tier2_two_team, expected, text)
        cfg_env = DevKitConfig(repo_root=Path("."), env_prefix="ACME")
        self.assertTrue(is_auto_tier2_two_team_enabled(cfg_env, env={"AI_DEVKIT_AUTO_TIER2_TWO_TEAM": "true"}))
        self.assertTrue(is_auto_tier2_two_team_enabled(cfg_env, env={"ACME_AUTO_TIER2_TWO_TEAM": "on"}))
        self.assertFalse(is_auto_tier2_two_team_enabled(cfg_env, env={}))

    def test_github_tier2_auto_enqueue_positive_rebase_and_default_off(self):
        good_body = "AI-Author-Model: gemini\nIndependent-Reviewer: Team-A (claude-opus-4)\nReview-Verdict: APPROVE\n"
        commits = [{"parents": [{}], "commit": {"message": "feat: x\n\nAI-Author-Model: gemini\nWork-Item: DEMO-1"}}]
        pr_ok = self._make_gh_pr(10, body=good_body)
        raw_ok = {"number": 10, "labels": [], "draft": False}

        fake_gh = mock.Mock()
        fake_gh.list_pull_requests.return_value = [raw_ok]
        fake_gh.list_pr_commits.return_value = commits

        # Default OFF: Tier-2 PR is skipped even with green CI + 0 P1 + two-team APPROVE.
        cfg_off = DevKitConfig(repo_root=Path("."), default_branch="main", auto_tier2_two_team=False)
        with (
            mock.patch.object(github_merge_queue, "_enrich_pr", return_value=(pr_ok, ["src/a.py"], [], {}, [])),
            mock.patch.object(github_merge_queue, "_fetch_pr_ai_p1_github", return_value=0),
        ):
            res_off = github_merge_queue.process_github_queue(cfg_off, fake_gh, auto_tier1=False, accept_upvotes=False)
        self.assertEqual(res_off["action"], "idle")
        fake_gh.merge_pr.assert_not_called()

        # Enabled ON: merges serially and deletes source branch.
        cfg_on = DevKitConfig(repo_root=Path("."), default_branch="main", auto_tier2_two_team=True)
        with (
            mock.patch.object(github_merge_queue, "_enrich_pr", return_value=(pr_ok, ["src/a.py"], [], {}, [])),
            mock.patch.object(github_merge_queue, "_fetch_pr_ai_p1_github", return_value=0),
        ):
            res_on = github_merge_queue.process_github_queue(cfg_on, fake_gh, auto_tier1=False, accept_upvotes=False)
        self.assertEqual(res_on["decision"], "merge")
        self.assertEqual(res_on["executed"], "merged_rebase")
        self.assertIn("two-team SoD APPROVE", res_on["reason"])
        fake_gh.merge_pr.assert_called_once_with(10, "aaa00010", method="rebase")
        fake_gh.delete_branch.assert_called_once_with("feat/pr-10")

        # Diverged branch triggers rebase instead of immediate merge.
        fake_gh.reset_mock()
        pr_div = self._make_gh_pr(11, body=good_body, diverged=2)
        fake_gh.list_pull_requests.return_value = [{"number": 11, "labels": [], "draft": False}]
        with (
            mock.patch.object(github_merge_queue, "_enrich_pr", return_value=(pr_div, ["src/a.py"], [], {}, [])),
            mock.patch.object(github_merge_queue, "_fetch_pr_ai_p1_github", return_value=0),
        ):
            res_div = github_merge_queue.process_github_queue(cfg_on, fake_gh, auto_tier1=False, accept_upvotes=False)
        self.assertEqual(res_div["decision"], "rebase")
        self.assertEqual(res_div["executed"], "triggered_update_branch")

    def test_github_tier2_negative_guards_and_no_hol_block(self):
        cfg_on = DevKitConfig(repo_root=Path("."), default_branch="main", auto_tier2_two_team=True)
        good_body = "AI-Author-Model: gemini\nIndependent-Reviewer: claude-opus-4\nReview-Verdict: APPROVE\n"
        commits = [{"parents": [{}], "commit": {"message": "feat: x\n\nAI-Author-Model: gemini\nWork-Item: DEMO-2"}}]

        blocked_cases = [
            ("draft", self._make_gh_pr(1, body=good_body, draft=True), 0, commits),
            ("unresolved", self._make_gh_pr(2, body=good_body, resolved=False), 0, commits),
            ("ci_failed", self._make_gh_pr(3, body=good_body, ci_status="failed"), 0, commits),
            ("ci_running", self._make_gh_pr(4, body=good_body, ci_status="running"), 0, commits),
            ("p1_nonzero", self._make_gh_pr(5, body=good_body), 1, commits),
            ("p1_missing", self._make_gh_pr(6, body=good_body), None, commits),
            (
                "same_vendor_sod",
                self._make_gh_pr(7, body="AI-Author-Model: gemini\nIndependent-Reviewer: gemini-2.5-pro\nReview-Verdict: APPROVE\n"),
                0,
                commits,
            ),
            (
                "spoofed_author",
                self._make_gh_pr(8, body="AI-Author-Model: deepseek\nIndependent-Reviewer: claude\nReview-Verdict: APPROVE\n"),
                0,
                commits,
            ),
            (
                "minor_revision",
                self._make_gh_pr(9, body="AI-Author-Model: gemini\nIndependent-Reviewer: claude\nReview-Verdict: MINOR_REVISION\n"),
                0,
                commits,
            ),
            ("commit_fetch_error", self._make_gh_pr(10, body=good_body), 0, RuntimeError("boom")),
        ]
        for label, pr_obj, p1_val, commit_resp in blocked_cases:
            fake_gh = mock.Mock()
            fake_gh.list_pull_requests.return_value = [{"number": pr_obj["number"], "labels": [], "draft": pr_obj["draft"]}]
            if isinstance(commit_resp, Exception):
                fake_gh.list_pr_commits.side_effect = commit_resp
            else:
                fake_gh.list_pr_commits.return_value = commit_resp
            with (
                mock.patch.object(github_merge_queue, "_enrich_pr", return_value=(pr_obj, ["src/a.py"], [], {}, [])),
                mock.patch.object(github_merge_queue, "_fetch_pr_ai_p1_github", return_value=p1_val),
            ):
                res = github_merge_queue.process_github_queue(cfg_on, fake_gh, auto_tier1=False, accept_upvotes=False)
            self.assertNotEqual(res.get("decision"), "merge", f"{label} must NOT merge: {res}")
            fake_gh.merge_pr.assert_not_called()

        # Unapproved Tier-2 PR #20 does NOT head-of-line block valid Tier-2 PR #21.
        pr_bad = self._make_gh_pr(20, body="Independent-Reviewer: <TBD>\nReview-Verdict: <APPROVE>\n")
        pr_good = self._make_gh_pr(21, body=good_body)
        fake_gh2 = mock.Mock()
        fake_gh2.list_pull_requests.return_value = [
            {"number": 20, "labels": [], "draft": False},
            {"number": 21, "labels": [], "draft": False},
        ]
        fake_gh2.list_pr_commits.return_value = commits
        enrich_map = {
            20: (pr_bad, ["src/a.py"], [], {}, []),
            21: (pr_good, ["src/b.py"], [], {}, []),
        }
        with (
            mock.patch.object(github_merge_queue, "_enrich_pr", side_effect=lambda _c, r, _d: enrich_map[r["number"]]),
            mock.patch.object(github_merge_queue, "_fetch_pr_ai_p1_github", return_value=0),
        ):
            res2 = github_merge_queue.process_github_queue(cfg_on, fake_gh2, auto_tier1=False, accept_upvotes=False)
        self.assertEqual(res2["head_pr_number"], 21)
        self.assertEqual(res2["executed"], "merged_rebase")

    def test_tier3_remains_strictly_blocked_on_github_and_gitlab(self):
        cfg_on = DevKitConfig(repo_root=Path("."), default_branch="main", auto_tier2_two_team=True)
        good_body = "AI-Author-Model: gemini\nIndependent-Reviewer: claude-opus-4\nReview-Verdict: APPROVE\n"
        commits_gh = [{"parents": [{}], "commit": {"message": "feat: x\n\nAI-Author-Model: gemini\nWork-Item: DEMO-3"}}]
        pr_t3 = self._make_gh_pr(30, body=good_body, labels=["tier:3"])
        fake_gh = mock.Mock()
        fake_gh.list_pull_requests.return_value = [{"number": 30, "labels": [{"name": "tier:3"}], "draft": False}]
        fake_gh.list_pr_commits.return_value = commits_gh
        with (
            mock.patch.object(github_merge_queue, "_enrich_pr", return_value=(pr_t3, ["migrations/001.sql"], [], {}, [])),
            mock.patch.object(github_merge_queue, "_fetch_pr_ai_p1_github", return_value=0),
        ):
            res_t3_gh = github_merge_queue.process_github_queue(cfg_on, fake_gh, auto_tier1=False, accept_upvotes=False)
        self.assertEqual(res_t3_gh["action"], "idle")
        fake_gh.merge_pr.assert_not_called()

        # Even with mq:ready, Tier-3 without tier3:approved is dequeued.
        pr_t3_lbl = self._make_gh_pr(31, body=good_body, labels=["mq:ready", "tier:3"])
        fake_gh.list_pull_requests.return_value = [{"number": 31, "labels": [{"name": "mq:ready"}, {"name": "tier:3"}], "draft": False}]
        with (
            mock.patch.object(github_merge_queue, "_enrich_pr", return_value=(pr_t3_lbl, ["migrations/001.sql"], [], {}, [])),
            mock.patch.object(github_merge_queue, "verify_human_label_actor", return_value=(True, "lead")),
            mock.patch.object(github_merge_queue, "verify_tier3_label_actor", return_value=(True, "lead")),
            mock.patch.object(github_merge_queue, "_fetch_pr_ai_p1_github", return_value=0),
        ):
            res_t3_deq = github_merge_queue.process_github_queue(cfg_on, fake_gh, dry_run=True)
        self.assertEqual(res_t3_deq["decision"], "dequeue")
        self.assertIn("tier3:approved", res_t3_deq["reason"])

    def test_gitlab_tier2_auto_enqueue_positive_negative_and_tier3_blocked(self):
        cfg_gl = DevKitConfig(
            repo_root=Path("."),
            default_branch="main",
            gitlab_api_url="https://gitlab.example.local/api/v4",
            gitlab_project_id="42",
            auto_tier2_two_team=True,
        )
        good_desc = "AI-Author-Model: gemini\nIndependent-Reviewer: claude-opus-4\nReview-Verdict: APPROVE\n"
        bad_desc = "AI-Author-Model: gemini\nIndependent-Reviewer: gemini-2.5-pro\nReview-Verdict: APPROVE\n"
        mr_ok = {
            "iid": 50, "title": "feat: t2 ok", "description": good_desc, "sha": "bbb00050",
            "labels": [], "upvotes": 0, "author": {"id": 1}, "draft": False,
            "blocking_discussions_resolved": True, "has_conflicts": False, "diverged_commits_count": 0,
            "head_pipeline": {"id": 77, "status": "success", "sha": "bbb00050"},
        }
        mr_bad_sod = {**mr_ok, "iid": 49, "description": bad_desc, "sha": "bbb00049"}
        mr_t3 = {**mr_ok, "iid": 48, "labels": ["tier:3"], "sha": "bbb00048"}

        client = _FakeGLClient(
            {
                "projects/42": {"merge_method": "ff"},
                "projects/42/members/all": [{"id": 2, "username": "lead", "access_level": 40}],
                "projects/42/merge_requests?state=opened&order_by=created_at&sort=asc": [mr_t3, mr_bad_sod, mr_ok],
                "projects/42/merge_requests/48/diffs": [{"new_path": "migrations/001.sql"}],
                "projects/42/merge_requests/49/diffs": [{"new_path": "src/bad.py"}],
                "projects/42/merge_requests/50/diffs": [{"new_path": "src/good.py"}],
                "projects/42/merge_requests/48": mr_t3,
                "projects/42/merge_requests/49": mr_bad_sod,
                "projects/42/merge_requests/50": mr_ok,
                "projects/42/merge_requests/49/commits": [{"parent_ids": ["p1"], "message": "feat\n\nAI-Author-Model: gemini"}],
                "projects/42/merge_requests/50/commits": [{"parent_ids": ["p1"], "message": "feat\n\nAI-Author-Model: gemini"}],
                "projects/42/pipelines/77/jobs": [{"id": 88, "name": "mr-ai-review", "status": "success"}],
            },
            raw_responses={
                "projects/42/jobs/88/artifacts/artifacts/mr-review.json": json.dumps(
                    {"commit_sha": "bbb00050", "p1_count": 0, "review": {"status": "completed", "p1_findings": []}}
                )
            },
        )
        res = merge_queue.process_gitlab_queue(
            cfg_gl, client=client, accept_upvotes=False, auto_tier1=False, dry_run=False
        )
        self.assertEqual(res["head_mr_iid"], 50)
        self.assertEqual(res["decision"], "merge")
        self.assertEqual(res["executed"], "merged_fast_forward")
        self.assertIn("two-team SoD APPROVE", res["reason"])
        merges = [p for m, p, _ in client.calls if m == "PUT" and p.endswith("/merge")]
        self.assertEqual(merges, ["projects/42/merge_requests/50/merge"])

    def test_cli_parser_wave2_flags(self):
        parser = build_parser()
        for argv in (
            ["worktree-gc", "--offline", "--json"],
            ["radar", "gc-worktrees", "--dry-run", "--fetch", "--delete-branches"],
            ["ci", "merge-queue", "--forge", "github", "--auto-tier2-two-team", "--dry-run"],
        ):
            ns = parser.parse_args(argv)
            self.assertTrue(callable(ns.func), argv)


if __name__ == "__main__":
    unittest.main()
