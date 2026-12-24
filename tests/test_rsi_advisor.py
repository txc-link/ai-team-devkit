"""Tests for read-only RSI advisor (`ai_devkit.rsi_advisor` & `ai-devkit evolution advise`)."""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from ai_devkit import rsi_advisor
from ai_devkit.cli import main
from ai_devkit.config import DevKitConfig


def _snapshot_tree(root: Path) -> dict[str, tuple[int, str]]:
    out: dict[str, tuple[int, str]] = {}
    for fp in sorted(root.rglob("*")):
        if fp.is_file():
            data = fp.read_bytes()
            out[str(fp.relative_to(root))] = (fp.stat().st_mtime_ns, hashlib.sha256(data).hexdigest())
    return out


class TestRsiAdvisor(unittest.TestCase):
    def test_period_deltas_precision_and_edge_guards(self) -> None:
        prev = {
            "kpis": {
                "auto_merge_escape_rate_pct": 4.5,
                "two_team_avg_rework_rounds": 1.8,
                "ci_pipeline_pass_rate": 0.80,
                "observability_total_cost_usd": 12.0,
                "merged_mrs": 6,
                "ai_review_fpr_pct": 10.0,
            }
        }
        cur = {
            "auto_merge_escape": {"auto_merge_escape_rate_pct": 2.0},
            "two_team_metrics": {"avg_rework_rounds": 1.2},
            "kpis": {
                "first_pass_ci_rate_pct": 92.5,
                "observability_total_cost_usd": 10.0,
                "mrs_in_window": 10,
                "ai_review_fpr_pct": 5.5,
            },
        }
        deltas = rsi_advisor.compute_period_deltas(cur, prev)
        self.assertEqual(deltas["auto_merge_escape_rate_pct"], {"current": 2.0, "previous": 4.5, "delta": -2.5})
        self.assertEqual(deltas["avg_rework_rounds"], {"current": 1.2, "previous": 1.8, "delta": -0.6})
        self.assertEqual(deltas["ci_failure_rate_pct"], {"current": 7.5, "previous": 20.0, "delta": -12.5})
        self.assertEqual(deltas["cost_per_pr_usd"], {"current": 1.0, "previous": 2.0, "delta": -1.0})
        self.assertEqual(deltas["ai_review_fpr_pct"], {"current": 5.5, "previous": 10.0, "delta": -4.5})

        bad = {"kpis": {"auto_merge_escape_rate_pct": True, "ci_pipeline_pass_rate": float("inf"), "observability_total_cost_usd": float("nan"), "merged_mrs": 0}}
        empty_deltas = rsi_advisor.compute_period_deltas(bad, None)
        for v in empty_deltas.values():
            self.assertIsNone(v["current"])
            self.assertIsNone(v["previous"])
            self.assertIsNone(v["delta"])

        overflow = rsi_advisor.compute_period_deltas(
            {"kpis": {"observability_total_cost_usd": 1e308, "merged_mrs": 1e-308, "auto_merge_escape_rate_pct": 1e308}},
            {"kpis": {"auto_merge_escape_rate_pct": -1e308}},
        )
        self.assertIsNone(overflow["cost_per_pr_usd"]["current"])
        self.assertIsNone(overflow["auto_merge_escape_rate_pct"]["delta"])
        with self.assertRaises(ValueError):
            rsi_advisor.cluster_recurring_defects([], min_count=None)  # type: ignore[arg-type]

    def test_clustering_threshold_read_only_and_offline(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            skill_dir = root / ".agents" / "skills" / "two-team-delivery"
            skill_dir.mkdir(parents=True)
            (skill_dir / "SKILL.md").write_text("# skill\n", encoding="utf-8")
            ledger = root / "tools" / "evolution" / "ledger.jsonl"
            ledger.parent.mkdir(parents=True)
            rows = [
                {"id": "EVO-001", "defect_class": "missing_review_trailer", "level": "E2", "summary": "Missing <img src=x> [click](https://example.invalid) `boom`", "gate_paths": ["ai_devkit/gates/two_team_sod.py"]},
                {"id": "EVO-002", "defect_class": "missing-review-trailer", "level": "E3", "summary": "Bot review lacked Reviewed-SHA | pipe", "gate_paths": "abc"},
                {"id": "EVO-003", "defect_class": "one-off-typo", "level": "E1", "summary": "Single isolated typo", "gate_paths": 123},
                {"id": "EVO-004", "defect_class": "!!!invalid!!!", "summary": "Bad class"},
            ]
            # Direct clustering also skips non-mapping items cleanly
            cl_direct = rsi_advisor.cluster_recurring_defects(["not-a-dict", *rows])
            self.assertEqual(cl_direct["skipped_entries"], 2)
            self.assertEqual(cl_direct["recurring_clusters"][0]["gate_paths"], ["ai_devkit/gates/two_team_sod.py"])
            ledger.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
            cur_p = root / "cur.json"
            prev_p = root / "prev.json"
            cur_p.write_text(json.dumps({"kpis": {"auto_merge_escape_rate_pct": 1.5, "ci_pipeline_pass_rate": 0.9}}), encoding="utf-8")
            prev_p.write_text(json.dumps({"kpis": {"auto_merge_escape_rate_pct": 3.0, "ci_pipeline_pass_rate": 0.8}}), encoding="utf-8")

            before = _snapshot_tree(root)
            cfg = DevKitConfig(repo_root=root, project_name="demo")
            with mock.patch("urllib.request.urlopen", side_effect=AssertionError("network forbidden")):
                rep = rsi_advisor.build_rsi_advisory(
                    cfg,
                    current_snapshot=rsi_advisor.load_northstar_snapshot(cur_p),
                    previous_snapshot=rsi_advisor.load_northstar_snapshot(prev_p),
                )
                self.assertTrue(all(rep["guardrails"][k] is False for k in ("auto_modify_thresholds", "auto_relax_baselines", "auto_merge_tier3", "llm_judge_scoring")))
                self.assertTrue(rep["guardrails"]["read_only"])
                self.assertEqual(rep["stats"]["total_entries_scanned"], 3)
                self.assertEqual(rep["stats"]["skipped_entries"], 1)
                self.assertEqual(len(rep["recurring_clusters"]), 1)
                self.assertEqual(rep["recurring_clusters"][0]["defect_class"], "missing-review-trailer")
                self.assertEqual(len(rep["proposals"]), 2)
                self.assertEqual({p["kind"] for p in rep["proposals"]}, {"skill_revision", "e2_mechanical_gate"})
                self.assertEqual(rep["proposals"][0]["target_skill"], ".agents/skills/two-team-delivery/SKILL.md")
                md = rsi_advisor.render_rsi_advisory_markdown(rep)
                self.assertIn("Read-Only Guardrails", md)
                self.assertIn("RSI-SKILL-MISSING_REVIEW_TRAILER", md)
                self.assertIn("RSI-GATE-MISSING_REVIEW_TRAILER", md)
                self.assertNotIn("<img src=x>", md)
                self.assertNotIn("[click](", md)
                self.assertIn("\\<img src=x\\>", md)
                self.assertIn("\\[click\\](", md)
                self.assertNotIn("`boom`", md)

                # Out-of-repo skills_authority_dir is confined back to .agents/skills
                escaped_cfg = DevKitConfig(repo_root=root, project_name="demo", skills_authority_dir="../../outside")
                rep_esc = rsi_advisor.build_rsi_advisory(escaped_cfg)
                self.assertTrue(rep_esc["proposals"][0]["target_skill"].startswith(".agents/skills/"))

                # CLI JSON & MD modes (+ --top-n 1)
                buf_j = io.StringIO()
                with contextlib.redirect_stdout(buf_j):
                    rc_j = main(["--repo", str(root), "evolution", "advise", "--current", str(cur_p), "--previous", str(prev_p), "--top-n", "1", "--format", "json"])
                self.assertEqual(rc_j, 0)
                parsed_j = json.loads(buf_j.getvalue())
                self.assertEqual(parsed_j["stats"]["proposal_count"], 2)
                self.assertEqual(len(parsed_j["top_defect_classes"]), 1)

                buf_m = io.StringIO()
                with contextlib.redirect_stdout(buf_m):
                    rc_m = main(["--repo", str(root), "evolution", "advise", "--format", "md"])
                self.assertEqual(rc_m, 0)
                self.assertIn("# RSI Advisory Report", buf_m.getvalue())

            self.assertEqual(_snapshot_tree(root), before)

            # Error paths return exit 2 cleanly without tracebacks (including corrupt JSONL & invalid config)
            bad_p = root / "bad.bin"
            bad_p.write_bytes(b"\xff\xfe")
            bad_jsonl = root / "corrupt.jsonl"
            bad_jsonl.write_text("{not-json\n", encoding="utf-8")
            bad_cfg_dir = root / "badcfg"
            bad_cfg_dir.mkdir()
            (bad_cfg_dir / ".ai-devkit.json").write_text("{broken", encoding="utf-8")
            for argv in (
                ["--repo", str(root), "evolution", "advise", "--current", str(bad_p), "--format", "json"],
                ["--repo", str(root), "evolution", "advise", "--ledger", str(root / "missing.jsonl"), "--format", "json"],
                ["--repo", str(root), "evolution", "advise", "--ledger", str(bad_jsonl), "--format", "json"],
                ["--repo", str(bad_cfg_dir), "evolution", "advise", "--format", "json"],
                ["--repo", str(root), "evolution", "advise", "--min-count", "0", "--format", "json"],
            ):
                ebuf = io.StringIO()
                with contextlib.redirect_stdout(ebuf):
                    self.assertEqual(main(argv), 2)
                self.assertFalse(json.loads(ebuf.getvalue())["ok"])


if __name__ == "__main__":
    unittest.main()
