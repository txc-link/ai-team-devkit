"""Tests for Issue #65 PR 1: Multica KB sync template, anchor safety & observability digest."""
from __future__ import annotations

import datetime as dt
import http.server
import io
import json
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
from unittest import mock
import urllib.error

from ai_devkit import cli, multica_kb, telemetry
from ai_devkit.ci import northstar
from ai_devkit.config import DevKitConfig
from ai_devkit.scaffold import init_repository

_MC_ENV = {
    "MULTICA_URL": "https://mc.example.test",
    "MULTICA_WORKSPACE_ID": "ws-test",
    "MULTICA_TOKEN": "tok-test",
}


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True)


class MulticaKbAndObservabilityTests(unittest.TestCase):
    def test_kb_sync_template_scaffold_and_cli_flag(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _git(root, "init", "-b", "main")
            _git(root, "config", "user.email", "dev@example.com")
            _git(root, "config", "user.name", "Dev")

            res = init_repository(
                root,
                project_name="kb-demo",
                project_slug="acme/kb-demo",
                forge="github",
                default_branch="develop",
                github_runner="self-hosted",
                with_kb_sync=True,
            )
            self.assertEqual(res["actions"][".github/workflows/multica-kb-sync.yml"], "written")
            wf = (root / ".github" / "workflows" / "multica-kb-sync.yml").read_text(encoding="utf-8")
            self.assertIn('branches: ["develop"]', wf)
            self.assertIn("vars.AI_DEVKIT_CI_RUNNER || 'self-hosted'", wf)
            self.assertIn("python -m ai_devkit kb-sync sync-git", wf)
            self.assertIn("python -m ai_devkit kb-sync publish-report", wf)
            self.assertIn("actions: read", wf)
            self.assertIn("AI_DEVKIT_ALLOW_DEV_VERSION", wf)
            self.assertNotIn("{default_branch}", wf)
            self.assertNotIn("{github_runner}", wf)

            root_l4 = root / "l4"
            res_l4 = init_repository(root_l4, project_name="l4-demo", forge="github", profile="l4-multica")
            self.assertEqual(res_l4["actions"][".github/workflows/multica-kb-sync.yml"], "written")

            root_cli = root / "cli-demo"
            rc = cli.main(["init", str(root_cli), "--forge", "github", "--with-kb-sync"])
            self.assertEqual(rc, 0)
            self.assertTrue((root_cli / ".github" / "workflows" / "multica-kb-sync.yml").is_file())

    def test_kb_sync_anchor_only_overwrite_safety(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "docs").mkdir()
            (root / "docs" / "ARCH.md").write_text("# Arch v2\n", encoding="utf-8")
            cfg = DevKitConfig(
                repo_root=root,
                project_slug="acme/demo",
                multica_kb_mirrors=[{"folder_id": "f-1", "paths": ["docs/*.md"]}],
            )
            exact_marker = multica_kb.mirror_marker("acme/demo", "docs/ARCH.md")
            other_marker = multica_kb.mirror_marker("acme/demo", "docs/OTHER.md")
            self.assertTrue(multica_kb.is_mirror_document(f"{exact_marker}\nbody", marker=exact_marker))
            self.assertFalse(multica_kb.is_mirror_document(f"{other_marker}\nbody", marker=exact_marker))
            self.assertFalse(multica_kb.is_mirror_document("# Human live doc\n", marker=exact_marker))

            # 1. Live doc with same title and NO anchor -> skipped, zero PATCH/POST
            def fake_live(url, tok, ws, method, path, body=None):
                if method == "GET" and path == "/api/docs":
                    return {"docs": [{"id": "d-live", "title": "ARCH", "folder_id": "f-1", "content": "# Team live doc"}], "folders": [{"id": "f-1"}]}
                raise AssertionError(f"unexpected write {method} {path}")

            with mock.patch.object(multica_kb, "multica_request", side_effect=fake_live):
                r1 = multica_kb.sync_git_docs_to_multica(cfg, env=_MC_ENV)
            self.assertEqual(r1["synced"][0]["action"], "skipped_live_doc")

            # 2. Same title carrying ANOTHER file's mirror marker -> skipped, zero overwrites
            def fake_other(url, tok, ws, method, path, body=None):
                if method == "GET" and path == "/api/docs":
                    return {"docs": [{"id": "d-other", "title": "ARCH", "folder_id": "f-1", "content": f"{other_marker}\n# Other"}], "folders": [{"id": "f-1"}]}
                raise AssertionError(f"unexpected write {method} {path}")

            with mock.patch.object(multica_kb, "multica_request", side_effect=fake_other):
                r2 = multica_kb.sync_git_docs_to_multica(cfg, env=_MC_ENV)
            self.assertEqual(r2["synced"][0]["action"], "skipped_live_doc")

            # 3. Folder has BOTH live doc (same title) and exact mirror doc -> updates ONLY mirror doc
            writes: list[tuple[str, str]] = []

            def fake_both(url, tok, ws, method, path, body=None):
                if method == "GET" and path == "/api/docs":
                    return {
                        "docs": [
                            {"id": "d-live", "title": "ARCH", "folder_id": "f-1", "content": "# Human notes"},
                            {"id": "d/mir", "title": "ARCH-mirror", "folder_id": "f-1", "revision": 2, "content": f"{exact_marker}\n# Old"},
                        ],
                        "folders": [{"id": "f-1"}],
                    }
                writes.append((method, path))
                return {"id": "d/mir", "revision": 3}

            with mock.patch.object(multica_kb, "multica_request", side_effect=fake_both):
                r3 = multica_kb.sync_git_docs_to_multica(cfg, env=_MC_ENV)
            self.assertEqual(r3["synced"][0]["action"], "updated")
            self.assertEqual(writes, [("PATCH", "/api/docs/d%2Fmir")])

            # 4. 409 retry URL-quotes doc_id and publish_report falls back to root folder when folder_id=""
            retry_calls: list[tuple[str, str]] = []

            def fake_409(url, tok, ws, method, path, body=None):
                retry_calls.append((method, path))
                if method == "PATCH" and len(retry_calls) == 1:
                    raise urllib.error.HTTPError("https://mc.example.test", 409, "conflict", {}, io.BytesIO(b""))
                if method == "GET":
                    return {"id": "d/mir", "revision": 5}
                return {"id": "d/mir", "revision": 6}

            with mock.patch.object(multica_kb, "multica_request", side_effect=fake_409):
                multica_kb._patch_doc_with_retry("https://mc.example.test", "t", "w", "d/mir", title="ARCH", content="x", folder_id="f-1", base_revision=2, message="sync")
            self.assertEqual(retry_calls, [("PATCH", "/api/docs/d%2Fmir"), ("GET", "/api/docs/d%2Fmir"), ("PATCH", "/api/docs/d%2Fmir")])

            cfg_root = DevKitConfig(repo_root=root, project_slug="acme/demo", multica_kb_root_folder_id="root-f")
            pub_bodies: list[dict] = []
            with mock.patch.object(multica_kb, "multica_request", side_effect=lambda u, t, w, m, p, b=None: (pub_bodies.append(b) or {"id": "rep-1"})):
                multica_kb.publish_report_to_multica(cfg_root, title="Weekly", markdown_body="# R", folder_id="", env=_MC_ENV)
            self.assertEqual(pub_bodies[0]["folder_id"], "root-f")

    def test_load_observability_summary_sources_and_sanitization(self) -> None:
        cfg = DevKitConfig(repo_root=Path("."), project_name="demo", langfuse_url="https://lf.example.test")
        self.assertEqual(telemetry.load_observability_summary(cfg, env={})["status"], "not_configured")

        with mock.patch("urllib.request.urlopen") as m_open:
            off = telemetry.load_observability_summary(
                cfg, offline=True, env={"AI_DEVKIT_OBSERVABILITY_URL": "https://obs.example.test/stats"}
            )
            m_open.assert_not_called()
        self.assertEqual(off["status"], "offline-skipped")
        self.assertFalse(off["available"])

        payload = {
            "secret_token": "leak-me",
            "models": [
                {"model": "claude-sonnet", "runs": 3, "tokens": 10000, "cost_usd": 1.0},
                {"model": "claude-sonnet", "runs": 1, "tokens": 2000, "cost_usd": 0.5},
                {"model": "gemini-pro", "runs": 6, "tokens": 8000, "cost_usd": 0.5},
                {"model": "bad-neg", "runs": True, "tokens": -5, "cost_usd": "NaN"},
            ],
            "ci": {"duration_median_s": 42.5, "duration_p95_s": 90.0, "retry_rate_pct": 12.5},
            "escape_rate_7d_pct": 2.0,
        }
        parsed = telemetry.load_observability_summary(
            cfg, offline=True, env={"AI_DEVKIT_OBSERVABILITY_JSON": json.dumps(payload)}
        )
        self.assertTrue(parsed["available"])
        self.assertNotIn("secret_token", json.dumps(parsed))
        self.assertEqual(parsed["total_cost_usd"], 2.0)
        self.assertEqual(parsed["total_tokens"], 20000)
        self.assertEqual(parsed["models"][0]["model"], "claude-sonnet")
        self.assertEqual(parsed["models"][0]["runs"], 4)
        self.assertEqual(parsed["models"][0]["share_pct"], 75.0)
        self.assertEqual(parsed["models"][2]["runs"], 0)
        self.assertEqual(parsed["models"][2]["tokens"], 0)
        self.assertEqual(parsed["models"][2]["cost_usd"], 0.0)
        self.assertEqual(parsed["ci_duration_p95_s"], 90.0)

        # Huge integers & non-finite numbers fail open without OverflowError
        huge_json = '{"total_cost_usd": ' + "1" + "0" * 400 + ', "models": [{"model": "m", "runs": ' + "1" + "0" * 400 + '}]}'
        huge_res = telemetry.load_observability_summary(cfg, env={"AI_DEVKIT_OBSERVABILITY_JSON": huge_json})
        self.assertTrue(huge_res["available"])
        self.assertEqual(huge_res["total_cost_usd"], 0.0)
        self.assertEqual(huge_res["models"][0]["runs"], 0)
        self.assertIsNone(telemetry.load_observability_summary(cfg, env={"AI_DEVKIT_OBSERVABILITY_JSON": '{"total_cost_usd": ' + "1" + "0" * 400 + "}"})["total_cost_usd"])
        self.assertIsNone(telemetry._nonneg_float(1e400))

        with tempfile.TemporaryDirectory() as td:
            fp = Path(td) / "obs.json"
            fp.write_text(json.dumps({"model_costs": {"deepseek": 3.0, "gpt": 1.0}}), encoding="utf-8")
            from_file = telemetry.load_observability_summary(
                cfg, offline=True, env={"AI_DEVKIT_OBSERVABILITY_FILE": str(fp)}
            )
            self.assertEqual(from_file["source"], "file")
            self.assertEqual(from_file["total_cost_usd"], 4.0)
            self.assertEqual(from_file["models"][0]["share_pct"], 75.0)

        bad_scheme = telemetry.load_observability_summary(cfg, endpoint_url="file:///etc/passwd", env={})
        self.assertEqual(bad_scheme["status"], "invalid_url")

        tok = "tok_" + "x" * 8
        with mock.patch("urllib.request.OpenerDirector.open", side_effect=urllib.error.URLError(f"fail https://obs.example.test?t={tok}")):
            err = telemetry.load_observability_summary(
                cfg, endpoint_url="https://obs.example.test/stats?secret=abc", env={"AI_DEVKIT_OBSERVABILITY_TOKEN": tok}
            )
        self.assertFalse(err["available"])
        self.assertEqual(err["status"], "unreachable (URLError)")
        self.assertNotIn(tok, json.dumps(err))

        # Cross-origin 302 redirect must NOT forward Authorization header
        seen_b: list[str] = []

        class _Landing(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                seen_b.append(self.headers.get("Authorization") or "")
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"total_cost_usd": 9.9}')

            def log_message(self, *args):
                pass

        srv_b = http.server.HTTPServer(("127.0.0.1", 0), _Landing)
        port_b = srv_b.server_address[1]

        class _Redirect(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(302)
                self.send_header("Location", f"http://localhost:{port_b}/landing")
                self.end_headers()

            def log_message(self, *args):
                pass

        srv_a = http.server.HTTPServer(("127.0.0.1", 0), _Redirect)
        port_a = srv_a.server_address[1]
        ta = threading.Thread(target=srv_a.serve_forever, daemon=True)
        tb = threading.Thread(target=srv_b.serve_forever, daemon=True)
        ta.start()
        tb.start()
        try:
            redir_res = telemetry.load_observability_summary(
                cfg, endpoint_url=f"http://127.0.0.1:{port_a}/start", env={"AI_DEVKIT_OBSERVABILITY_TOKEN": tok}
            )
        finally:
            srv_a.shutdown()
            srv_b.shutdown()
            srv_a.server_close()
            srv_b.server_close()
        self.assertFalse(redir_res["available"])
        self.assertEqual(redir_res["status"], "unreachable (HTTPError)")
        self.assertEqual(seen_b, [])

        class _Resp(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *args):
                self.close()

        with mock.patch("urllib.request.OpenerDirector.open", return_value=_Resp(json.dumps({"total_cost_usd": 1.25}).encode("utf-8"))):
            live = telemetry.load_observability_summary(
                cfg, endpoint_url="https://lf.example.test/api/obs", env={"LANGFUSE_PUBLIC_KEY": "pk", "LANGFUSE_SECRET_KEY": "sk"}
            )
        self.assertTrue(live["available"])
        self.assertEqual(live["total_cost_usd"], 1.25)

    def test_northstar_offline_degrade_and_live_ci_trends(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ledger = root / "tools" / "evolution"
            ledger.mkdir(parents=True)
            now = dt.datetime.now(dt.timezone.utc).isoformat()
            (ledger / "ledger.jsonl").write_text(
                json.dumps({"id": "EVO-10", "date": now, "summary": "anchor-only KB mirror"}) + "\n",
                encoding="utf-8",
            )
            cfg = DevKitConfig(repo_root=root, project_name="demo", ledger_path="tools/evolution/ledger.jsonl")

            # Offline without observability -> N/A graceful degrade
            d_off = northstar.build_weekly_digest(cfg, offline=True, env={})
            md_off = northstar.render_weekly_markdown(d_off)
            self.assertIn("CI 耗时中位 / P95 | N/A", md_off)
            self.assertIn("CI 重试率 | N/A", md_off)
            self.assertNotIn("可观测摘要与模型成本分布", md_off)
            self.assertIn("EVO-10: anchor-only KB mirror", md_off)

            # Offline with inline observability -> renders cost table + CI trend fallbacks
            obs_json = json.dumps({
                "models": [{"model": "claude", "runs": 3, "tokens": 5000, "cost_usd": 0.75}],
                "ci": {"duration_median_s": 30.0, "duration_p95_s": 75.0, "retry_rate_pct": 10.0},
                "escape_rate_7d_pct": 1.5,
            })
            d_obs = northstar.build_weekly_digest(
                cfg, offline=True, env={"AI_DEVKIT_OBSERVABILITY_JSON": obs_json}
            )
            md_obs = northstar.render_weekly_markdown(d_obs)
            self.assertIn("**30.0 s / 75.0 s**", md_obs)
            self.assertIn("**10.0%**", md_obs)
            self.assertIn("## 可观测摘要与模型成本分布", md_obs)
            self.assertIn("`claude`", md_obs)
            self.assertIn("1.5%", md_obs)

            # 7 recent ledger entries with Markdown heading/list injection -> keeps 5 newest, sanitized single-line
            entries = [
                json.dumps({"id": f"EVO-{i}", "date": now, "summary": f"rule {i}\n## Injected heading\n- fake"})
                for i in range(1, 8)
            ]
            (ledger / "ledger.jsonl").write_text("\n".join(entries) + "\n", encoding="utf-8")
            d_inj = northstar.build_weekly_digest(
                cfg,
                offline=True,
                observability={"secret_k": "drop", "models": [{"model": "evil` | `x` | `y\n## bad", "runs": 1, "tokens": 1, "cost_usd": 1.0}]},
            )
            self.assertNotIn("secret_k", json.dumps(d_inj))
            self.assertEqual(len(d_inj["recent_evolution_rules"]), 5)
            self.assertTrue(d_inj["recent_evolution_rules"][0].startswith("EVO-3:"))
            self.assertTrue(d_inj["recent_evolution_rules"][-1].startswith("EVO-7:"))
            md_inj = northstar.render_weekly_markdown(d_inj)
            self.assertNotIn("\n## Injected heading", md_inj)
            self.assertNotIn("\n- fake", md_inj)
            model_line = next(ln for ln in md_inj.splitlines() if "evil" in ln)
            self.assertEqual(model_line.count("|"), 6)

            # Injected observability with available=True/False still strips secrets & guards partial shapes
            d_avail = northstar.build_weekly_digest(
                cfg, offline=True,
                observability={"available": True, "secret_k": "drop", "status": "ok` \n## evil", "models": [{"model": "x"}]},
            )
            self.assertNotIn("secret_k", json.dumps(d_avail))
            self.assertEqual(d_avail["observability"]["models"][0]["runs"], 0)
            self.assertIn("`x`", northstar.render_weekly_markdown(d_avail))

            d_nope = northstar.build_weekly_digest(cfg, offline=True, observability={"available": True, "models": "nope"})
            self.assertEqual(d_nope["observability"]["models"], [])
            northstar.render_weekly_markdown(d_nope)

            d_unavail = northstar.build_weekly_digest(
                cfg, offline=True, observability={"available": False, "secret_k": "drop", "status": "offline` \n## bad"}
            )
            self.assertFalse(d_unavail["observability"]["available"])
            self.assertNotIn("secret_k", json.dumps(d_unavail))
            self.assertNotIn("\n## bad", northstar.render_weekly_markdown(d_unavail))

            # Direct CI trends computation (median, nearest-rank P95, SHA retry rate, huge duration)
            huge_trends = northstar._compute_ci_run_trends(
                [{"head_sha": "aaa", "duration": 10**400}, {"head_sha": "bbb", "duration": 20.0}],
                sha_key="head_sha",
            )
            self.assertEqual(huge_trends["duration_median_s"], 20.0)
            t0 = dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=10)
            runs = [
                {"head_sha": "aaa", "run_started_at": t0.isoformat(), "updated_at": (t0 + dt.timedelta(seconds=10)).isoformat(), "run_attempt": 1},
                {"head_sha": "aaa", "run_started_at": t0.isoformat(), "updated_at": (t0 + dt.timedelta(seconds=20)).isoformat(), "run_attempt": 2},
                {"head_sha": "bbb", "run_started_at": t0.isoformat(), "updated_at": (t0 + dt.timedelta(seconds=30)).isoformat(), "run_attempt": 1},
                {"head_sha": "ccc", "duration": 100.0},
            ]
            trends = northstar._compute_ci_run_trends(runs, sha_key="head_sha")
            self.assertEqual(trends["duration_median_s"], 25.0)
            self.assertEqual(trends["duration_p95_s"], 100.0)
            self.assertEqual(trends["unique_shas"], 3)
            self.assertEqual(trends["retried_shas"], 1)
            self.assertEqual(trends["retry_rate_pct"], 33.3)


if __name__ == "__main__":
    unittest.main()
