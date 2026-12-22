"""Tests for Wave 3: evolution ledger CLI, dual-team telemetry/northstar metrics & v2.4.0 release parity."""
from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from ai_devkit import __version__, evolution
from ai_devkit.ci import northstar
from ai_devkit.cli import main as cli_main
from ai_devkit.config import DevKitConfig, load_config
from ai_devkit.gates import evolution_sync
from ai_devkit.gates.engine import run_gates
from ai_devkit.scaffold import init_repository
from ai_devkit.telemetry import backfill_two_team_metrics, emit_two_team_review_telemetry

REPO_ROOT = Path(__file__).resolve().parents[1]


class _FakeResp:
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False


class EvolutionLedgerCliTests(unittest.TestCase):
    def test_record_syncs_agents_deduplicates_and_passes_evolution_sync_gate(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            init_repository(root, project_name="demo", forge="github")
            (root / "src").mkdir()
            (root / "src" / "guard.py").write_text("OK = True\n", encoding="utf-8")

            # Dry-run previews without modifying ledger.jsonl or AGENTS.md.
            ledger_file = root / "tools" / "evolution" / "ledger.jsonl"
            agents_file = root / "AGENTS.md"
            orig_ledger = ledger_file.read_text(encoding="utf-8")
            orig_agents = agents_file.read_text(encoding="utf-8")

            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc_dry = cli_main(
                    [
                        "--repo", str(root), "evolution", "record",
                        "--defect-class", "Missing_Auth_Guard",
                        "--summary", "Enforce fail-closed auth check on admin routes.",
                        "--level", "E3",
                        "--gate-path", "src/guard.py",
                        "--pr", "#42",
                        "--work-item", "DEMO-42",
                        "--author-model", "gemini",
                        "--reviewer", "claude-opus-4",
                        "--dry-run",
                    ]
                )
            self.assertEqual(rc_dry, 0)
            self.assertEqual(json.loads(buf.getvalue())["action"], "would_record")
            self.assertEqual(ledger_file.read_text(encoding="utf-8"), orig_ledger)
            self.assertEqual(agents_file.read_text(encoding="utf-8"), orig_agents)

            # Real record appends EVO-002 and syncs AGENTS.md rule table.
            buf_rec = io.StringIO()
            with contextlib.redirect_stdout(buf_rec):
                rc_rec = cli_main(
                    [
                        "--repo", str(root), "evolution", "record",
                        "--defect-class", "Missing_Auth_Guard",
                        "--summary", "Enforce fail-closed auth check on admin routes.",
                        "--level", "E3",
                        "--gate-path", "src/guard.py",
                        "--pr", "#42",
                        "--work-item", "DEMO-42",
                        "--author-model", "gemini",
                        "--reviewer", "claude-opus-4",
                    ]
                )
            self.assertEqual(rc_rec, 0)
            payload = json.loads(buf_rec.getvalue())
            self.assertEqual(payload["action"], "recorded")
            self.assertEqual(payload["entry"]["id"], "EVO-002")
            self.assertEqual(payload["entry"]["defect_class"], "missing-auth-guard")
            self.assertEqual(payload["agents_sync"]["status"], "synced")

            cfg = load_config(root)
            ok, msg = evolution_sync.check(cfg)
            self.assertTrue(ok, msg)
            self.assertTrue(run_gates(cfg, only=["evolution_sync"])["ok"])

            # Re-recording same defect (same PR + class, or identical payload) deduplicates cleanly.
            buf_dup = io.StringIO()
            with contextlib.redirect_stdout(buf_dup):
                rc_dup = cli_main(
                    [
                        "--repo", str(root), "evolution", "record",
                        "--defect-class", "missing-auth-guard",
                        "--summary", "Slightly reworded summary on same PR.",
                        "--gate-path", "src/guard.py",
                        "--pr", "#42",
                    ]
                )
            self.assertEqual(rc_dup, 0)
            self.assertEqual(json.loads(buf_dup.getvalue())["action"], "deduplicated")
            entries = evolution.load_ledger_entries(ledger_file)
            self.assertEqual(len(entries), 2)
            self.assertEqual(agents_file.read_text(encoding="utf-8").count("`missing-auth-guard`"), 1)

            # `--dedup-by class` deduplicates even with a different PR ref and summary.
            dup_cls = evolution.record_evolution_entry(
                cfg,
                defect_class="missing-auth-guard",
                summary="Another instance of same class.",
                gate_paths=["src/guard.py"],
                pr_ref="#99",
                dedup_by="class",
            )
            self.assertTrue(dup_cls["ok"])
            self.assertEqual(dup_cls["action"], "deduplicated")
            self.assertEqual(len(evolution.load_ledger_entries(ledger_file)), 2)

            # `evolution list` returns both entries.
            buf_list = io.StringIO()
            with contextlib.redirect_stdout(buf_list):
                self.assertEqual(cli_main(["--repo", str(root), "evolution", "list"]), 0)
            self.assertEqual(json.loads(buf_list.getvalue())["count"], 2)

    def test_missing_gate_path_and_agents_line_limit_fail_atomically(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            init_repository(root, project_name="demo", forge="github")
            cfg = load_config(root)
            ledger_file = root / cfg.ledger_path
            before_lines = len(evolution.load_ledger_entries(ledger_file))

            res_missing = evolution.record_evolution_entry(
                cfg,
                defect_class="bad-path-defect",
                summary="Missing gate path should fail.",
                gate_paths=["does/not/exist.py"],
            )
            self.assertFalse(res_missing["ok"])
            self.assertIn("missing gate_path", res_missing["error"])
            self.assertEqual(len(evolution.load_ledger_entries(ledger_file)), before_lines)

            # Force AGENTS.md line limit overflow -> aborts before appending to ledger.jsonl.
            cfg.max_root_agents_lines = len((root / "AGENTS.md").read_text(encoding="utf-8").splitlines())
            res_limit = evolution.record_evolution_entry(
                cfg,
                defect_class="overflow-defect",
                summary="Would overflow AGENTS.md.",
                gate_paths=["AGENTS.md"],
            )
            self.assertFalse(res_limit["ok"])
            self.assertEqual(res_limit["action"], "aborted")
            self.assertEqual(len(evolution.load_ledger_entries(ledger_file)), before_lines)


class TwoTeamTelemetryAndNorthstarTests(unittest.TestCase):
    def test_two_team_telemetry_emit_backfill_and_fail_open(self):
        captured: list[tuple[str, dict]] = []

        def _urlopen(req, timeout=5.0):
            captured.append((req.full_url, json.loads(req.data.decode("utf-8"))))
            return _FakeResp()

        env = {"LANGFUSE_OTEL_HOST": "http://lf.local:3000", "LANGFUSE_PUBLIC_KEY": "pk", "LANGFUSE_SECRET_KEY": "sk"}
        with patch("urllib.request.urlopen", side_effect=_urlopen):
            res = emit_two_team_review_telemetry(
                repo="org/repo",
                number=22,
                sha="abcdef123456",
                author_model="gemini",
                reviewer="claude-opus-4",
                verdict="APPROVE",
                sod_passed=True,
                rework_rounds=0,
                p1_intercepted=2,
                tier="Tier-2",
                env=env,
            )
            wk = backfill_two_team_metrics(
                None,
                {
                    "reviewed_prs": 4,
                    "first_pass_approval_rate_pct": 75.0,
                    "avg_rework_rounds": 0.5,
                    "p1_interception_rate_pct": 80.0,
                    "p1_intercepted": 4,
                    "p1_escaped": 1,
                },
                repo="org/repo",
                window_days=7,
                week_key="2026-12-22",
                env=env,
            )
        self.assertTrue(res["enabled"])
        self.assertTrue(res["span"]["sent"])
        self.assertEqual(set(res["scores"].keys()), {"two_team_first_pass", "two_team_rework_rounds", "two_team_p1_intercepted"})
        self.assertTrue(wk["enabled"])
        self.assertTrue(wk["span_sent"])
        self.assertEqual((wk["attempted"], wk["sent"], wk["failed"]), (3, 3, 0))
        self.assertTrue(any(u.endswith("/api/public/otel/v1/traces") for u, _ in captured))
        self.assertTrue(any(u.endswith("/api/public/scores") for u, _ in captured))

        # Fail-open when disabled or unreachable.
        disabled = emit_two_team_review_telemetry(
            repo="org/repo", number=22, env={"AI_DEVKIT_TELEMETRY_DISABLED": "1"}
        )
        self.assertFalse(disabled["enabled"])
        with patch("urllib.request.urlopen", side_effect=OSError("network down")):
            failed = backfill_two_team_metrics(
                None, {"reviewed_prs": 1, "first_pass_approval_rate_pct": 100.0}, repo="org/repo", env=env
            )
        self.assertTrue(failed["enabled"])
        self.assertFalse(failed["span_sent"])
        self.assertEqual(failed["failed"], 1)

    def test_compute_two_team_metrics_and_collectors(self):
        records = [
            {"pr_number": 1, "verdict": "APPROVE", "rework_rounds": 0, "p1_intercepted": 1},
            {"pr_number": 2, "verdict": "APPROVE", "rework_rounds": 1, "p1_intercepted": 2},
            {"pr_number": 3, "verdict": "MINOR_REVISION", "rework_rounds": 2, "p1_intercepted": 0},
            {"pr_number": 4, "verdict": "APPROVE", "rework_rounds": 0, "p1_intercepted": 1},
        ]
        m = northstar.compute_two_team_metrics(records, kpi3_tp=2, escaped_incidents=1)
        self.assertEqual(m["reviewed_prs"], 4)
        self.assertEqual(m["first_pass_approved"], 2)
        self.assertEqual(m["first_pass_approval_rate_pct"], 50.0)
        self.assertEqual(m["total_rework_rounds"], 3)
        self.assertEqual(m["avg_rework_rounds"], 0.75)
        self.assertEqual(m["p1_intercepted"], 4)
        self.assertEqual(m["p1_escaped"], 1)
        self.assertEqual(m["p1_interception_rate_pct"], 80.0)

        empty = northstar.compute_two_team_metrics([], kpi3_tp=0, escaped_incidents=0)
        self.assertIsNone(empty["first_pass_approval_rate_pct"])
        self.assertIsNone(empty["avg_rework_rounds"])
        self.assertIsNone(empty["p1_interception_rate_pct"])

        # GitHub collector.
        class _FakeGH:
            def list_pr_reviews(self, num: int):
                return [{"state": "CHANGES_REQUESTED", "body": ""}] if num == 10 else []

            def list_issue_comments(self, num: int):
                return [{"body": "<!-- ai-devkit-fix-review:repo:10:abc12345 -->"}] if num == 10 else []

        gh_prs = [
            {"number": 10, "body": "Independent-Reviewer: claude-opus-4\nReview-Verdict: APPROVE\n"},
            {"number": 11, "body": "Independent-Reviewer: <TBD>\nReview-Verdict: <APPROVE>\n"},
        ]
        gh_recs = northstar.collect_two_team_records_github(
            _FakeGH(), gh_prs, kpi3_items=[{"pr_number": 10, "verdict": "tp"}, {"pr_number": 10, "verdict": "fp"}]
        )
        self.assertEqual(len(gh_recs), 1)
        self.assertEqual(gh_recs[0]["rework_rounds"], 2)
        self.assertEqual(gh_recs[0]["p1_intercepted"], 1)

        # GitLab collector.
        def _fake_gl(path: str):
            if path.endswith("/notes?per_page=100"):
                return [{"system": False, "body": "Review-Verdict: MINOR_REVISION\n"}]
            return []

        gl_mrs = [{"iid": 5, "description": "Independent-Reviewer: claude\nReview-Verdict: APPROVE\n"}]
        gl_recs = northstar.collect_two_team_records_gitlab(
            _fake_gl, "42", gl_mrs, kpi3_items=[{"mr_iid": 5, "verdict": "tp"}]
        )
        self.assertEqual(len(gl_recs), 1)
        self.assertEqual(gl_recs[0]["rework_rounds"], 1)
        self.assertEqual(gl_recs[0]["p1_intercepted"], 1)

    def test_weekly_digest_and_markdown_render_two_team_metrics(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = DevKitConfig(repo_root=Path(tmp))
            digest = northstar.build_weekly_digest(
                cfg,
                offline=True,
                two_team_records=[
                    {"pr_number": 22, "verdict": "APPROVE", "rework_rounds": 0, "p1_intercepted": 1},
                    {"pr_number": 23, "verdict": "APPROVE", "rework_rounds": 1, "p1_intercepted": 1},
                ],
            )
            self.assertEqual(digest["kpis"]["two_team_first_pass_approval_rate_pct"], 50.0)
            self.assertEqual(digest["kpis"]["two_team_avg_rework_rounds"], 0.5)
            self.assertEqual(digest["kpis"]["two_team_p1_interception_rate_pct"], 100.0)
            md = northstar.render_weekly_markdown(digest)
            self.assertIn("双团队一次过审率", md)
            self.assertIn("双团队平均返工轮次", md)
            self.assertIn("双团队 P1 拦截率", md)
            self.assertIn("50.0%", md)
            self.assertIn("0.50", md)
            self.assertIn("100.0%", md)

            empty_digest = northstar.build_weekly_digest(cfg, offline=True)
            empty_md = northstar.render_weekly_markdown(empty_digest)
            self.assertIn("双团队一次过审率 | N/A", empty_md)


class Version240ReleaseParityTests(unittest.TestCase):
    def test_version_2_4_0_synced_across_package_and_rancher_recipes(self):
        self.assertEqual(__version__, "2.4.0")
        pyproject = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
        self.assertIn('version = "2.4.0"', pyproject)
        for rel in (
            "deploy/rancher/arc/Dockerfile.arc-runner",
            "deploy/rancher/multica/Dockerfile.agent-runtime",
        ):
            self.assertIn("ARG AI_DEVKIT_VERSION=2.4.0", (REPO_ROOT / rel).read_text(encoding="utf-8"), rel)
        self.assertIn(
            "arc-runner:2.339.1-devkit2.4.0",
            (REPO_ROOT / "deploy/rancher/arc/values-runner.example.yaml").read_text(encoding="utf-8"),
        )
        for rel in (
            "deploy/rancher/multica/github-pr-radar.example.yaml",
            "deploy/rancher/multica/multica-agent-runtime.example.yaml",
        ):
            self.assertIn("multica-agent-runtime:devkit2.4.0", (REPO_ROOT / rel).read_text(encoding="utf-8"), rel)


if __name__ == "__main__":
    unittest.main()
