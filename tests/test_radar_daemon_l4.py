"""Tests for opt-in L4 radar_daemon loops (`review_loop`, `self_heal`, `entropy_loop`)."""
from __future__ import annotations

import json
from pathlib import Path
import re
import tempfile
import unittest
from unittest import mock

from ai_devkit.ci import radar_daemon, radar_daemon_l4
from ai_devkit.config import DevKitConfig
from ai_devkit.orchestration.contracts import DispatchResult

REPO_ROOT = Path(__file__).resolve().parents[1]


def _seed_debt(root: Path) -> DevKitConfig:
    bdir = root / "tools" / "gates" / "baselines"
    bdir.mkdir(parents=True)
    (bdir / "file-sizes-baseline.json").write_text(json.dumps({"oversized_files": {"src/big.py": 920}}), encoding="utf-8")
    (root / "src").mkdir()
    (root / "src" / "big.py").write_text("x = 1\n", encoding="utf-8")
    return DevKitConfig(
        repo_root=root,
        github_repo="acme/demo",
        review_bot_routing={"bot:deepseek": "ds-bot", "bot:gemini": "gm-bot"},
    )


class TestRadarDaemonL4(unittest.TestCase):
    def test_defaults_backward_compat_env_validation_and_error_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dcfg = radar_daemon.load_daemon_config(env={"RADAR_REPOS": "acme/demo", "RADAR_WORK_DIR": tmp})
            self.assertFalse(dcfg.enable_review_loop or dcfg.enable_self_heal or dcfg.enable_entropy_loop or dcfg.entropy_tier1_auto_enqueue)
            l4_mock = mock.Mock()
            out = radar_daemon.run_radar_cycle(
                dcfg,
                clients={"acme/demo": mock.Mock(last_rate_limit={})},
                providers={"acme/demo": lambda: "dummy-gh-tok"},
                sync_repo_fn=lambda *a, **kw: True,
                load_config_fn=lambda p: DevKitConfig(repo_root=p, github_repo="acme/demo"),
                radar_fn=lambda *a, **kw: {"scanned": True},
                l4_runner_fn=l4_mock,
            )
            l4_mock.assert_not_called()
            self.assertNotIn("l4", out["repos"]["acme/demo"])

            # Core radar result retained even when l4_runner_fn raises
            opt = radar_daemon.load_daemon_config(
                env={
                    "RADAR_REPOS": "acme/demo",
                    "RADAR_WORK_DIR": tmp,
                    "RADAR_ENABLE_REVIEW_LOOP": "1",
                    "RADAR_ENABLE_SELF_HEAL": "true",
                    "RADAR_ENABLE_ENTROPY_LOOP": "yes",
                    "RADAR_REVIEW_BOTS": json.dumps([{"name": "gm-rev", "model": "gemini-pro", "role": "reviewer"}]),
                    "RADAR_SELF_HEAL_PREAUTHORIZED_PATHS": "./docs/, docs/",
                    "RADAR_ENTROPY_INTERVAL_SECONDS": "10",
                    "RADAR_ENTROPY_WEEKLY_QUOTA": "3",
                    "RADAR_ENTROPY_TIER1_AUTO_ENQUEUE": "1",
                }
            )
            self.assertEqual(opt.self_heal_preauthorized_paths, ("docs",))
            self.assertEqual(opt.entropy_interval_seconds, 300)
            self.assertEqual(opt.entropy_weekly_quota, 3)
            self.assertTrue(opt.entropy_tier1_auto_enqueue)
            res_err = radar_daemon.run_radar_cycle(
                opt,
                clients={"acme/demo": mock.Mock(last_rate_limit={})},
                providers={"acme/demo": lambda: "dummy-gh-tok"},
                sync_repo_fn=lambda *a, **kw: True,
                load_config_fn=lambda p: DevKitConfig(repo_root=p, github_repo="acme/demo"),
                radar_fn=lambda *a, **kw: {"scanned": True},
                l4_runner_fn=mock.Mock(side_effect=RuntimeError("l4-boom")),
            )
            self.assertEqual(res_err["repos"]["acme/demo"]["radar"], {"scanned": True})
            self.assertFalse(res_err["repos"]["acme/demo"]["l4"]["ok"])

            for bad_env in (
                {"RADAR_REPOS": "acme/demo", "RADAR_REVIEW_BOTS": "{bad"},
                {"RADAR_REPOS": "acme/demo", "RADAR_SELF_HEAL_PREAUTHORIZED_PATHS": "../etc"},
                {"RADAR_REPOS": "acme/demo", "RADAR_SELF_HEAL_PREAUTHORIZED_PATHS": "."},
                {"RADAR_REPOS": "acme/demo", "RADAR_SELF_HEAL_PREAUTHORIZED_PATHS": "*"},
                {"RADAR_REPOS": "acme/demo", "RADAR_SELF_HEAL_PREAUTHORIZED_PATHS": "./**"},
            ):
                with self.assertRaises(ValueError):
                    radar_daemon.load_daemon_config(env=bad_env)

    def test_review_loop_full_lifecycle_sod_and_ambiguous_authors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _seed_debt(Path(tmp))
            bots = json.dumps([
                {"name": "mm-rev", "model": "minimax-m4", "role": "reviewer"},
                {"name": "ds-rev", "model": "deepseek-chat", "role": "reviewer"},
                {"name": "gm-fix", "model": "gemini-pro", "role": "fixer"},
            ])
            sha_a, sha_b = "aaaa111122223333", "bbbb444455556666"
            pr = {"number": 5, "title": "feat", "draft": False, "head": {"sha": sha_a, "ref": "ai/feat"}, "labels": [], "user": {"login": "alice"}}
            client = mock.Mock()
            client.list_pull_requests.return_value = [pr]
            client.get_commit_check_status.return_value = {"status": "success"}
            client.list_review_threads.return_value = []
            client.list_pr_files.return_value = ["ai_devkit/foo.py"]
            client.list_pr_reviews.return_value = []
            client.list_pr_commits.return_value = [{"parents": [1], "commit": {"message": "feat\n\nAI-Author-Model: deepseek"}}]
            adapter = mock.Mock(backend_name="multica")
            adapter.submit.return_value = DispatchResult(True, "multica", "submitted", external_id="M-1")

            dcfg_dry = radar_daemon.load_daemon_config(env={"RADAR_REPOS": "acme/demo", "RADAR_WORK_DIR": tmp, "RADAR_ENABLE_REVIEW_LOOP": "1", "RADAR_REVIEW_BOTS": bots}, dry_run=True)
            self.assertEqual(radar_daemon_l4.run_repo_l4_loops(cfg, client, repo="acme/demo", daemon_cfg=dcfg_dry, adapter_factory=lambda *_: adapter)["review_loop"][0]["action"], "dispatch_review")
            adapter.submit.assert_not_called()
            self.assertFalse((Path(tmp) / "l4-state-acme__demo.json").exists())

            dcfg = radar_daemon.load_daemon_config(env={"RADAR_REPOS": "acme/demo", "RADAR_WORK_DIR": tmp, "RADAR_ENABLE_REVIEW_LOOP": "1", "RADAR_REVIEW_BOTS": bots})
            state_path = Path(tmp) / "l4-state-acme__demo.json"
            r1 = radar_daemon_l4.run_repo_l4_loops(cfg, client, repo="acme/demo", daemon_cfg=dcfg, adapter_factory=lambda *_: adapter, now_fn=lambda: 100.0)
            self.assertEqual(r1["review_loop"][0]["agent"], "mm-rev")
            self.assertEqual(adapter.submit.call_count, 1)
            st1 = json.loads(state_path.read_text(encoding="utf-8"))["review_active"]["5"]
            self.assertEqual((st1["review_rounds"], st1["fix_rounds"]), (1, 0))

            # Same SHA with no new review dedups
            r2 = radar_daemon_l4.run_repo_l4_loops(cfg, client, repo="acme/demo", daemon_cfg=dcfg, adapter_factory=lambda *_: adapter, now_fn=lambda: 110.0)
            self.assertEqual(r2["review_loop"][0]["reason"], "review_already_active")

            # CHANGES_REQUESTED on SHA A unlatches review_active and dispatches fixer (increments fix_rounds)
            client.list_pr_reviews.return_value = [{"state": "CHANGES_REQUESTED", "commit_id": sha_a, "submitted_at": "2026-12-23T01:00:00Z", "user": {"login": "mm-bot", "type": "Bot"}, "body": "Independent-Reviewer: minimax-m4"}]
            r3 = radar_daemon_l4.run_repo_l4_loops(cfg, client, repo="acme/demo", daemon_cfg=dcfg, adapter_factory=lambda *_: adapter, now_fn=lambda: 120.0)
            self.assertEqual(r3["review_loop"][0]["action"], "dispatch_fix")
            self.assertEqual(r3["review_loop"][0]["agent"], "gm-fix")
            self.assertEqual(adapter.submit.call_count, 2)
            st3 = json.loads(state_path.read_text(encoding="utf-8"))["review_active"]["5"]
            self.assertEqual((st3["review_rounds"], st3["fix_rounds"]), (1, 1))

            # Duplicate tick on SHA A while fix is active dedups
            r4 = radar_daemon_l4.run_repo_l4_loops(cfg, client, repo="acme/demo", daemon_cfg=dcfg, adapter_factory=lambda *_: adapter, now_fn=lambda: 130.0)
            self.assertEqual(r4["review_loop"][0]["reason"], "review_already_active")

            # Fixer pushes SHA B -> stale SHA A CHANGES_REQUESTED ignored -> dispatches re-review on SHA B
            pr["head"] = {"sha": sha_b, "ref": "ai/feat"}
            r5 = radar_daemon_l4.run_repo_l4_loops(cfg, client, repo="acme/demo", daemon_cfg=dcfg, adapter_factory=lambda *_: adapter, now_fn=lambda: 140.0)
            self.assertEqual(r5["review_loop"][0]["action"], "dispatch_review")
            self.assertEqual(r5["review_loop"][0]["invalidated_sha"], sha_a[:12])
            self.assertEqual(adapter.submit.call_count, 3)
            st5 = json.loads(state_path.read_text(encoding="utf-8"))["review_active"]["5"]
            self.assertEqual((st5["review_rounds"], st5["fix_rounds"]), (2, 1))

            # Same-vendor bot APPROVED and unknown bot without trailer do NOT suppress loop; cross-vendor APPROVED yields already_approved
            client.list_pr_reviews.return_value = [{"state": "APPROVED", "commit_id": sha_b, "user": {"login": "ds-bot", "type": "Bot"}, "body": "Independent-Reviewer: deepseek-chat"}]
            r_same = radar_daemon_l4.run_repo_l4_loops(cfg, client, repo="acme/demo", daemon_cfg=dcfg, adapter_factory=lambda *_: adapter, now_fn=lambda: 150.0)
            self.assertNotEqual(r_same["review_loop"][0].get("reason"), "already_approved")
            client.list_pr_reviews.return_value = [{"state": "APPROVED", "commit_id": sha_b, "user": {"login": "ds-bot", "type": "Bot"}, "body": "LGTM"}]
            r_unk = radar_daemon_l4.run_repo_l4_loops(cfg, client, repo="acme/demo", daemon_cfg=dcfg, adapter_factory=lambda *_: adapter, now_fn=lambda: 155.0)
            self.assertNotEqual(r_unk["review_loop"][0].get("reason"), "already_approved")

            client.list_pr_reviews.return_value = [{"state": "APPROVED", "commit_id": sha_b, "user": {"login": "mm-bot", "type": "Bot"}, "body": "Independent-Reviewer: minimax-m4"}]
            r_ok = radar_daemon_l4.run_repo_l4_loops(cfg, client, repo="acme/demo", daemon_cfg=dcfg, adapter_factory=lambda *_: adapter, now_fn=lambda: 160.0)
            self.assertEqual(r_ok["review_loop"][0]["reason"], "already_approved")

            # 2nd CR on SHA B exhausts unified review_rounds+fix_rounds budget
            client.list_pr_reviews.return_value = [{"state": "CHANGES_REQUESTED", "commit_id": sha_b, "submitted_at": "2026-12-23T02:00:00Z", "user": {"login": "mm-bot", "type": "Bot"}, "body": "Independent-Reviewer: minimax-m4"}]
            r_cap = radar_daemon_l4.run_repo_l4_loops(cfg, client, repo="acme/demo", daemon_cfg=dcfg, adapter_factory=lambda *_: adapter, now_fn=lambda: 165.0)
            self.assertEqual((r_cap["review_loop"][0]["action"], r_cap["review_loop"][0]["reason"]), ("escalate_human", "max_repair_rounds_reached"))

            # Ambiguous multi-vendor commit authors fail closed
            pr["head"] = {"sha": "cccc777788889999", "ref": "ai/feat"}
            client.list_pr_reviews.return_value = []
            client.list_pr_commits.return_value = [
                {"parents": [1], "commit": {"message": "a\n\nAI-Author-Model: deepseek"}},
                {"parents": [1], "commit": {"message": "b\n\nAI-Author-Model: gemini"}},
            ]
            r_amb = radar_daemon_l4.run_repo_l4_loops(cfg, client, repo="acme/demo", daemon_cfg=dcfg, adapter_factory=lambda *_: adapter, now_fn=lambda: 170.0)
            self.assertEqual(r_amb["review_loop"][0]["action"], "escalate_human")

    def test_self_heal_real_sha_fail_closed_entropy_and_state_resilience(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = _seed_debt(root)
            client = mock.Mock(repo="acme/demo")
            webhook = mock.Mock(backend_name="webhook")
            webhook.submit.return_value = DispatchResult(True, "webhook", "submitted", external_id="W-1")
            dcfg = radar_daemon.load_daemon_config(env={"RADAR_REPOS": "acme/demo", "RADAR_WORK_DIR": tmp, "RADAR_ENABLE_SELF_HEAL": "1"})

            # Real API SHA resolved when get_commit_check_status returns literal "main"
            client.get_commit_check_status.return_value = {"status": "failed", "sha": "main", "failed_jobs": [{"name": "test", "conclusion": "failure"}]}
            client.req.return_value = {"sha": "deadbeef12345678"}
            client.list_pull_requests.return_value = [{"number": 99, "merged_at": "2026-12-20T00:00:00Z", "merge_commit_sha": "0000111122223333", "base": {"ref": "main"}}]
            # Unmatched culprit -> fail-closed Tier-3 escalate_human WITHOUT calling webhook.submit
            r_miss = radar_daemon_l4.run_repo_l4_loops(cfg, client, repo="acme/demo", daemon_cfg=dcfg, adapter_factory=lambda *_: webhook, now_fn=lambda: 100.0)
            self.assertEqual(r_miss["self_heal"]["triage"], "escalate_human")
            webhook.submit.assert_not_called()
            client.create_or_find_issue.assert_called_once()
            self.assertEqual(client.get_commit_check_status.call_count, 1)

            # Matching culprit deterministic regression opens Draft revert PR with ephemeral git_env auth
            client.token = "dummy-" + "app-tok"
            client.list_pull_requests.return_value = [{"number": 10, "merged_at": "2026-12-20T00:00:00Z", "merge_commit_sha": "deadbeef12345678", "base": {"ref": "main"}}]
            client.list_pr_files.return_value = ["ai_devkit/a.py"]
            with mock.patch.object(radar_daemon_l4, "create_revert_pr_github", return_value={"ok": True, "pr_number": 99}) as rev_mock:
                r_rev = radar_daemon_l4.run_repo_l4_loops(cfg, client, repo="acme/demo", daemon_cfg=dcfg, base_env={"GITHUB_TOKEN": "strip-me", "GH_TOKEN": "strip-me-too"}, adapter_factory=lambda *_: webhook, now_fn=lambda: 110.0)
            self.assertEqual(r_rev["self_heal"]["triage"], "open_draft_revert")
            self.assertTrue(rev_mock.call_args.kwargs["draft"])
            genv = rev_mock.call_args.kwargs["git_env"]
            self.assertEqual(genv["GIT_TERMINAL_PROMPT"], "0")
            self.assertEqual(genv["GIT_CONFIG_KEY_0"], "http.https://github.com/.extraheader")
            self.assertTrue(genv["GIT_CONFIG_VALUE_0"].startswith("AUTHORIZATION: basic "))
            self.assertNotIn("GITHUB_TOKEN", genv)
            self.assertNotIn("GH_TOKEN", genv)

            # Per-loop error isolation: review_loop persists even if self_heal raises; entropy still runs
            state_path = root / "l4-state-acme__demo.json"
            state_path.write_bytes(b"\xff\xfe")
            self.assertEqual(radar_daemon_l4._load_l4_state(state_path)["entropy"]["weekly_dispatched"], 0)
            state_path.write_text('{"review_active":{"1":{"sha":"abc","rounds":[]}},"entropy":{"weekly_dispatched":1e400,"last_run_ts":Infinity}}', encoding="utf-8")
            self.assertEqual(radar_daemon_l4._load_l4_state(state_path)["entropy"], {"week": "", "weekly_dispatched": 0, "dispatched_keys": [], "last_run_ts": 0.0})
            dcfg_all = radar_daemon.load_daemon_config(env={"RADAR_REPOS": "acme/demo", "RADAR_WORK_DIR": tmp, "RADAR_ENABLE_REVIEW_LOOP": "1", "RADAR_ENABLE_SELF_HEAL": "1", "RADAR_ENABLE_ENTROPY_LOOP": "1", "RADAR_ENTROPY_INTERVAL_SECONDS": "600"})
            client.list_pull_requests.return_value = []
            client.get_commit_check_status.side_effect = RuntimeError("ci-api-down")
            out_iso = radar_daemon_l4.run_repo_l4_loops(cfg, client, repo="acme/demo", daemon_cfg=dcfg_all, adapter_factory=lambda *_: webhook, now_fn=lambda: 1_760_000_000.0)
            self.assertFalse(out_iso["self_heal"]["ok"])
            self.assertEqual(out_iso["entropy_loop"]["action"], "dispatched")
            self.assertFalse(out_iso["entropy_loop"]["auto_enqueue_tier1"])
            self.assertTrue(state_path.is_file())

            # Entropy dedup sets last_run_ts so next tick throttles, and weekly rollover resets quota
            client.get_commit_check_status.side_effect = None
            client.get_commit_check_status.return_value = {"status": "success"}
            (root / "leases-acme__demo.json").write_text("{}", encoding="utf-8")
            st = json.loads(state_path.read_text(encoding="utf-8"))
            st["entropy"]["last_run_ts"] = 0.0
            state_path.write_text(json.dumps(st), encoding="utf-8")
            r_dedup = radar_daemon_l4.run_repo_l4_loops(cfg, client, repo="acme/demo", daemon_cfg=dcfg_all, adapter_factory=lambda *_: webhook, now_fn=lambda: 1_760_000_700.0)
            self.assertEqual(r_dedup["entropy_loop"]["action"], "dedup")
            r_thr = radar_daemon_l4.run_repo_l4_loops(cfg, client, repo="acme/demo", daemon_cfg=dcfg_all, adapter_factory=lambda *_: webhook, now_fn=lambda: 1_760_000_710.0)
            self.assertEqual(r_thr["entropy_loop"]["action"], "throttled")

            # Active PR path conflict defers GC next week
            client.list_pull_requests.return_value = [{"number": 7, "draft": False, "head": {"sha": "1234567", "ref": "ai/x"}, "labels": [], "user": {"login": "bob"}}]
            client.list_pr_files.return_value = ["src/big.py"]
            r_def = radar_daemon_l4.run_repo_l4_loops(cfg, client, repo="acme/demo", daemon_cfg=dcfg_all, adapter_factory=lambda *_: webhook, now_fn=lambda: 1_760_700_000.0)
            self.assertEqual(r_def["entropy_loop"]["action"], "deferred_external_conflict")

            # LRU pruning evicts oldest updated_at (not lexicographically smallest key)
            many = {f"z-{i:03d}": {"updated_at": i} for i in range(205)}
            many["a-newest"] = {"updated_at": 9999}
            radar_daemon_l4._save_l4_state(state_path, {"review_active": many, "self_heal_seen": {}, "entropy": {}})
            reloaded = radar_daemon_l4._load_l4_state(state_path)["review_active"]
            self.assertIn("a-newest", reloaded)
            self.assertNotIn("z-000", reloaded)

    def test_zero_sensitive_leaks(self) -> None:
        txt = (REPO_ROOT / "ai_devkit" / "ci" / "radar_daemon_l4.py").read_text(encoding="utf-8")
        for pat in (r"\b10\.\d+\.\d+\.\d+", r"\b192\.168\.\d+\.\d+", r"sleepnow\.top", r"/Users/", r"uni-ai-platform", r"ailink-gitops"):
            self.assertIsNone(re.search(pat, txt, re.I), pat)


if __name__ == "__main__":
    unittest.main()
