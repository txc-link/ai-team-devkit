"""Tests for `ai_devkit.ci.radar_daemon`, CLI registration, reconciliation & zero-leak hygiene."""
from __future__ import annotations

import contextlib
import datetime as dt
import io
from pathlib import Path
import re
import subprocess
import tempfile
import unittest
from unittest import mock

from ai_devkit.ci import multica_notify, radar_daemon, review_fix_dispatch
from ai_devkit.cli import main as cli_main
from ai_devkit.config import DevKitConfig

REPO_ROOT = Path(__file__).resolve().parents[1]


class RadarDaemonTests(unittest.TestCase):
    def test_parse_repos_and_load_daemon_config_clamping(self):
        self.assertEqual(
            radar_daemon.parse_repos(" acme/app-a , ACME/app-a, acme/app-b "),
            ("acme/app-a", "acme/app-b"),
        )
        with self.assertRaises(ValueError):
            radar_daemon.parse_repos("invalid-slug")
        with self.assertRaises(ValueError):
            radar_daemon.parse_repos("acme/repo/extra")

        cfg = radar_daemon.load_daemon_config(
            env={
                "RADAR_REPOS": "acme/one,acme/two",
                "RADAR_POLL_SECONDS": "3",
                "RADAR_RECONCILE_SECONDS": "10",
                "AI_DEVKIT_GITHUB_APP_SCOPE": "BOT",
                "RADAR_WORK_DIR": "/tmp/custom-radar",
                "RADAR_ENABLE_LOCAL_FIX_DISPATCH": "0",
            }
        )
        self.assertEqual(cfg.repos, ("acme/one", "acme/two"))
        self.assertEqual(cfg.poll_seconds, 15)
        self.assertEqual(cfg.reconcile_seconds, 60)
        self.assertEqual(cfg.github_app_scope, "bot")
        self.assertEqual(cfg.work_dir, Path("/tmp/custom-radar"))
        self.assertFalse(cfg.enable_local_fix_dispatch)

    def test_token_provider_cache_refresh_and_pat_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            pat_file = Path(tmp) / "gh_token"
            pat_file.write_text("pat_from_file\n", encoding="utf-8")
            now_box = [1_760_000_000.0]
            cache: dict[str, tuple[str, float]] = {}

            exp_1 = dt.datetime.fromtimestamp(now_box[0] + 1800, tz=dt.timezone.utc).isoformat().replace("+00:00", "Z")
            exp_2 = dt.datetime.fromtimestamp(now_box[0] + 5400, tz=dt.timezone.utc).isoformat().replace("+00:00", "Z")
            mint_mock = mock.Mock(
                side_effect=[
                    {"token": "app_tok_1", "expires_at": exp_1},
                    {"token": "app_tok_2", "expires_at": exp_2},
                ]
            )
            prov = radar_daemon.make_token_provider(
                "acme/demo",
                scope="radar",
                fallback_pat_file=pat_file,
                env={},
                cache=cache,
                now_fn=lambda: now_box[0],
            )
            with (
                mock.patch.object(radar_daemon, "resolve_github_app_credentials", return_value=("1", "2", "PEM", "full")),
                mock.patch.object(radar_daemon, "mint_installation_token", mint_mock),
            ):
                self.assertEqual(prov(), "app_tok_1")
                # Still >600s before expiry -> cached hit
                now_box[0] += 300.0
                self.assertEqual(prov(), "app_tok_1")
                self.assertEqual(mint_mock.call_count, 1)
                # <=600s before expiry -> refreshes via parse_iso_epoch
                now_box[0] += 1000.0
                self.assertEqual(prov(), "app_tok_2")
                self.assertEqual(mint_mock.call_count, 2)

            # Mint failure falls back to PAT file with warning (never leaks token)
            stderr_buf = io.StringIO()
            cache.clear()
            with (
                mock.patch.object(radar_daemon, "resolve_github_app_credentials", return_value=("1", "2", "PEM", "full")),
                mock.patch.object(radar_daemon, "mint_installation_token", side_effect=RuntimeError("boom")),
                contextlib.redirect_stderr(stderr_buf),
            ):
                self.assertEqual(prov(), "pat_from_file")
            self.assertIn("using fallback PAT", stderr_buf.getvalue())
            self.assertNotIn("pat_from_file", stderr_buf.getvalue())

            # Explicit disable uses fallback PAT without minting
            prov_disabled = radar_daemon.make_token_provider(
                "acme/demo",
                fallback_pat_file=pat_file,
                env={"AI_DEVKIT_DISABLE_GITHUB_APP": "1"},
            )
            with mock.patch.object(radar_daemon, "mint_installation_token") as never_mint:
                self.assertEqual(prov_disabled(), "pat_from_file")
                never_mint.assert_not_called()

            # Env PAT fallback when PAT file does not exist
            missing_pat = Path(tmp) / "missing_pat"
            prov_env = radar_daemon.make_token_provider(
                "acme/demo",
                fallback_pat_file=missing_pat,
                env={"GITHUB_TOKEN": "pat_from_env"},
            )
            with mock.patch.object(radar_daemon, "resolve_github_app_credentials", return_value=("", "", "", "radar")):
                self.assertEqual(prov_env(), "pat_from_env")

            # Re-raises mint error when no fallback PAT is available
            prov_no_fallback = radar_daemon.make_token_provider(
                "acme/demo",
                fallback_pat_file=missing_pat,
                env={},
            )
            with (
                mock.patch.object(radar_daemon, "resolve_github_app_credentials", return_value=("1", "2", "PEM", "full")),
                mock.patch.object(radar_daemon, "mint_installation_token", side_effect=RuntimeError("mint-down")),
            ):
                with self.assertRaises(RuntimeError):
                    prov_no_fallback()

    def test_generic_local_fix_dispatcher_detection_and_traversal_guard(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo_dir = Path(tmp) / "acme__any-service"
            script_path = repo_dir / "tools" / "ci" / "review_fix_dispatch.py"
            script_path.parent.mkdir(parents=True)
            script_path.write_text("#!/usr/bin/env python3\n", encoding="utf-8")
            mc_file = Path(tmp) / "multica_pat"
            mc_file.write_text("mc-secret\n", encoding="utf-8")

            # Path traversal rejected
            self.assertIsNone(radar_daemon.resolve_local_fix_script(repo_dir, "../escape.py"))
            self.assertEqual(
                radar_daemon.resolve_local_fix_script(repo_dir, "tools/ci/review_fix_dispatch.py"),
                script_path.resolve(),
            )

            cfg = DevKitConfig(repo_root=repo_dir, github_repo="acme/any-service")
            dcfg = radar_daemon.load_daemon_config(
                env={"RADAR_REPOS": "acme/any-service"},
                multica_token_file=mc_file,
                enable_local_fix_dispatch=True,
            )
            fake_proc = subprocess.CompletedProcess(args=[], returncode=0, stdout="dispatched ok\n", stderr="")
            run_mock = mock.Mock(return_value=fake_proc)
            dispatcher = radar_daemon.build_fix_dispatcher(
                cfg,
                repo="acme/any-service",
                repo_dir=repo_dir,
                token_provider=lambda: "gh-short-tok",
                daemon_cfg=dcfg,
                base_env={},
                run_fn=run_mock,
            )
            res = dispatcher(42, "review")
            self.assertTrue(res["ok"])
            self.assertEqual(res["dispatcher"], "repo_local")
            cmd, kw = run_mock.call_args.args[0], run_mock.call_args.kwargs
            self.assertEqual(cmd[1:], [str(script_path.resolve()), "--forge", "github", "--repo", "acme/any-service", "--pr", "42", "--mode", "review"])
            self.assertEqual(kw["env"]["GH_TOKEN"], "gh-short-tok")
            self.assertEqual(kw["env"]["AI_DEVKIT_MULTICA_TOKEN"], "mc-secret")
            self.assertEqual(kw["env"]["GITHUB_REPOSITORY"], "acme/any-service")

            # Disabled local dispatch falls back to review_fix_dispatch.dispatch_fix_task
            dcfg_off = radar_daemon.load_daemon_config(
                env={"RADAR_REPOS": "acme/any-service"},
                multica_token_file=mc_file,
                enable_local_fix_dispatch=False,
            )
            dispatcher_off = radar_daemon.build_fix_dispatcher(
                cfg,
                repo="acme/any-service",
                repo_dir=repo_dir,
                token_provider=lambda: "gh-short-tok",
                daemon_cfg=dcfg_off,
                base_env={},
            )
            with mock.patch.object(review_fix_dispatch, "dispatch_fix_task", return_value={"ok": True, "action": "created_multica_card"}) as df_mock:
                out = dispatcher_off(42, "conflict")
            self.assertEqual(out["action"], "created_multica_card")
            df_mock.assert_called_once()
            self.assertEqual(df_mock.call_args.kwargs["env"]["AI_DEVKIT_MULTICA_TOKEN"], "mc-secret")

            # Absent script also falls back to dispatch_fix_task
            script_path.unlink()
            dispatcher_absent = radar_daemon.build_fix_dispatcher(
                cfg,
                repo="acme/any-service",
                repo_dir=repo_dir,
                token_provider=lambda: "gh-short-tok",
                daemon_cfg=dcfg,
                base_env={},
            )
            with mock.patch.object(review_fix_dispatch, "dispatch_fix_task", return_value={"ok": True, "action": "fallback"}) as df_mock2:
                self.assertEqual(dispatcher_absent(7, "review")["action"], "fallback")
            df_mock2.assert_called_once()

    def test_reconcile_continues_after_pr_fetch_error_and_updates_statuses(self):
        cfg = DevKitConfig(repo_root=Path("."), github_repo="acme/demo")
        issues = [
            {"id": "1", "identifier": "D-1", "title": "bad", "status": "in_review", "description": "<!-- github-pr-mirror:acme/demo:99 -->"},
            {"id": "2", "identifier": "D-2", "title": "merged", "status": "in_review", "description": "<!-- github-pr-mirror:acme/demo:10 -->"},
            {"id": "3", "identifier": "D-3", "title": "fix", "status": "todo", "description": "<!-- ai-devkit-fix-review:acme/demo:10:deadbeef -->"},
            {"id": "4", "identifier": "D-4", "title": "closed", "status": "in_review", "description": "<!-- github-pr-mirror:acme/demo:11 -->"},
            {"id": "5", "identifier": "D-5", "title": "draft", "status": "in_review", "description": "<!-- github-pr-mirror:acme/demo:12 -->"},
        ]
        mc_calls: list[tuple[str, dict]] = []

        def _fake_mc(_url, _tok, _ws, method, path, body=None):
            if method == "PUT":
                mc_calls.append((path, body or {}))
            return {}

        fake_gh = mock.Mock(repo="acme/demo")

        def _get_pr(num: int):
            if num == 99:
                raise RuntimeError("transient 502")
            if num == 10:
                return {"state": "closed", "merged_at": "2026-12-20T01:00:00Z", "draft": False}
            if num == 11:
                return {"state": "closed", "merged_at": None, "draft": False}
            return {"state": "open", "merged_at": None, "draft": True}

        fake_gh.get_pull_request.side_effect = _get_pr
        env = {
            "AI_DEVKIT_MULTICA_URL": "https://mc.example",
            "AI_DEVKIT_MULTICA_WORKSPACE_ID": "ws-1",
            "AI_DEVKIT_MULTICA_TOKEN": "tok",
        }
        stderr_buf = io.StringIO()
        with (
            mock.patch.object(multica_notify, "fetch_all_issues", return_value=issues),
            mock.patch.object(multica_notify, "multica_request", side_effect=_fake_mc),
            contextlib.redirect_stderr(stderr_buf),
        ):
            rec = multica_notify.reconcile_multica_board(cfg, fake_gh, env=env)
        self.assertIn("acme/demo#99 fetch failed (RuntimeError)", stderr_buf.getvalue())
        self.assertEqual(rec["checked"], 5)
        self.assertEqual(
            {u["identifier"]: u["to"] for u in rec["updated"]},
            {"D-2": "done", "D-3": "done", "D-4": "cancelled", "D-5": "in_progress"},
        )
        self.assertEqual(len(mc_calls), 4)

    def test_heartbeat_run_daemon_once_and_cli_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            work_dir = Path(tmp) / "radar-work"
            mc_file = Path(tmp) / "multica_pat"
            mc_file.write_text("mc-tok-file\n", encoding="utf-8")
            dcfg = radar_daemon.load_daemon_config(
                env={
                    "RADAR_REPOS": "acme/demo",
                    "RADAR_WORK_DIR": str(work_dir),
                    "AI_DEVKIT_MULTICA_URL": "https://mc.example",
                    "AI_DEVKIT_MULTICA_WORKSPACE_ID": "ws-1",
                },
                multica_token_file=mc_file,
                fallback_pat_file=Path(tmp) / "missing_pat",
            )
            seen_rec_env: dict[str, str] = {}

            def _fake_reconcile(_cfg, _client, *, repo_slug="", dry_run=False, env=None):
                seen_rec_env.update(env or {})
                return {"ok": True, "repo": repo_slug, "checked": 2, "updated": []}

            cycles = radar_daemon.run_daemon(
                dcfg,
                once=True,
                env={
                    "AI_DEVKIT_MULTICA_URL": "https://mc.example",
                    "AI_DEVKIT_MULTICA_WORKSPACE_ID": "ws-1",
                    "GITHUB_TOKEN": "gh-tok",
                },
                now_fn=lambda: 1_760_000_123.0,
                sync_repo_fn=lambda *a, **kw: True,
                load_config_fn=lambda p: DevKitConfig(repo_root=p, github_repo="acme/demo"),
                radar_fn=lambda *a, **kw: {"scanned": True, "open_prs": 1},
                reconcile_fn=_fake_reconcile,
            )
            self.assertEqual(len(cycles), 1)
            self.assertTrue(cycles[0]["reconciled"])
            hb = work_dir / "heartbeat"
            self.assertTrue(hb.is_file())
            self.assertEqual(hb.read_text(encoding="utf-8"), "1760000123")
            self.assertEqual(seen_rec_env.get("AI_DEVKIT_MULTICA_TOKEN"), "mc-tok-file")

            # CLI validation exits 2 on empty/invalid RADAR_REPOS
            with mock.patch.dict("os.environ", {"RADAR_REPOS": ""}, clear=False), contextlib.redirect_stderr(io.StringIO()):
                rc_empty = cli_main(["ci", "radar-daemon", "--once"])
            self.assertEqual(rc_empty, 2)
            with contextlib.redirect_stderr(io.StringIO()):
                rc_bad = cli_main(["ci", "radar-daemon", "--repos", "bad-slug", "--once"])
            self.assertEqual(rc_bad, 2)

            # CLI --once runs daemon cleanly
            stdout_buf = io.StringIO()
            with (
                mock.patch.object(radar_daemon, "run_daemon", return_value=[{"ok": True}]) as run_mock,
                contextlib.redirect_stdout(stdout_buf),
            ):
                rc_ok = cli_main(
                    ["ci", "radar-daemon", "--repos", "acme/demo", "--work-dir", str(work_dir), "--once", "--dry-run"]
                )
            self.assertEqual(rc_ok, 0)
            run_mock.assert_called_once()
            self.assertTrue(run_mock.call_args.kwargs["once"])

    def test_radar_daemon_and_example_manifest_zero_sensitive_leaks(self):
        targets = (
            REPO_ROOT / "ai_devkit" / "ci" / "radar_daemon.py",
            REPO_ROOT / "deploy" / "rancher" / "multica" / "github-pr-radar.example.yaml",
        )
        forbidden = (
            ("private_ip_rfc1918_10", re.compile(r"\b10\.\d+\.\d+\.\d+")),
            ("private_ip_rfc1918_192", re.compile(r"\b192\.168\.\d+\.\d+")),
            ("personal_domain", re.compile(r"sleepnow\.top", re.I)),
            ("personal_home", re.compile(r"/Users/")),
            ("business_repo_slug", re.compile(r"uni-ai-platform", re.I)),
            ("gitops_repo_slug", re.compile(r"ailink-gitops", re.I)),
            ("secret_ghp", re.compile(r"\bghp_[A-Za-z0-9]{10,}")),
            ("secret_pat", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{10,}")),
            ("secret_sk", re.compile(r"\bsk-[A-Za-z0-9]{10,}")),
            ("private_import", re.compile(r"\b_parse_iso_epoch\b")),
        )
        for fp in targets:
            txt = fp.read_text(encoding="utf-8")
            for name, pat in forbidden:
                self.assertIsNone(pat.search(txt), f"{fp} matched forbidden pattern {name}")


if __name__ == "__main__":
    unittest.main()
