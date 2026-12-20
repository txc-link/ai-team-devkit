"""Tests for Wave 4: GitHub real FPR (GraphQL reactions + changed_after_note), Northstar & Telemetry."""
from __future__ import annotations

import json
from pathlib import Path
import unittest
from unittest.mock import patch

from ai_devkit.ci.northstar import build_weekly_digest, render_weekly_markdown
from ai_devkit.ci.review_feedback import collect_ai_review_feedback_github
from ai_devkit.config import DevKitConfig
from ai_devkit.telemetry import (
    backfill_review_scores,
    deterministic_trace_id,
    emit_otel_span,
    post_langfuse_score,
)


class _FakeGraphQLClient:
    repo = "org/repo"

    def __init__(self, threads: list[dict], commits: list[dict], commit_files: dict[str, list[str]]):
        self._threads = threads
        self._commits = commits
        self._commit_files = commit_files

    def graphql(self, query: str, variables: dict | None = None) -> dict:
        return {"data": {"repository": {"pullRequest": {"reviewThreads": {"nodes": self._threads}}}}}

    def list_review_threads(self, num: int) -> list[dict]:
        return self._threads

    def req_paginated(self, path: str, max_pages: int = 3) -> list[dict]:
        return self._commits

    def req(self, method: str, path: str) -> dict:
        sha = path.rsplit("/", 1)[-1]
        return {"files": [{"filename": f} for f in self._commit_files.get(sha, [])]}


class _FakeResp:
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False


class TestGitHubFPRCollection(unittest.TestCase):
    def test_graphql_reactions_changed_after_note_and_redline(self) -> None:
        threads = [
            {
                "isResolved": True,
                "comments": {"nodes": [{"body": "<!-- ai-devkit-inline:a.py:10 --> bug", "createdAt": "2026-12-20T01:00:00Z", "reactions": {"nodes": [{"content": "THUMBS_UP"}]}}]},
            },
            {
                "isResolved": True,
                "comments": {"nodes": [{"body": "<!-- ai-devkit-inline:b.py:20 --> noise", "createdAt": "2026-12-20T01:00:00Z", "reactions": {"nodes": [{"content": "THUMBS_DOWN"}]}}]},
            },
            {
                "isResolved": True,
                "comments": {"nodes": [{"body": "<!-- ai-devkit-inline:c.py:30 --> real fix", "createdAt": "2026-12-20T01:00:00Z", "reactions": {"nodes": []}}]},
            },
            {
                "isResolved": True,
                "comments": {"nodes": [
                    {"body": "<!-- ai-devkit-inline:b.py:40 --> false alarm", "createdAt": "2026-12-20T01:00:00Z", "reactions": {"nodes": []}},
                    {"body": "Not an issue here", "createdAt": "2026-12-20T01:05:00Z", "reactions": {"nodes": []}},
                ]},
            },
        ]
        commits = [{"sha": "c_later", "commit": {"committer": {"date": "2026-12-20T02:00:00Z"}}}]
        cli = _FakeGraphQLClient(threads, commits, {"c_later": ["c.py"]})
        pr = {"number": 42, "merged_at": "2026-12-20T03:00:00Z", "head": {"sha": "head1234"}}
        res = collect_ai_review_feedback_github(cli, [pr])

        self.assertEqual((res["tp"], res["fp"], res["pending"]), (2, 2, 0))
        self.assertEqual(res["fpr_pct"], 50.0)
        self.assertTrue(res["fpr_alert"])
        self.assertEqual(res["fp_hotspots"][0], {"file": "b.py", "fp_count": 2})
        self.assertEqual(len(res["items"]), 4)
        self.assertEqual(res["items"][2]["reason"], "file_modified_after_note")
        self.assertEqual(res["items"][3]["reason"], "resolved_without_code_change")

    def test_northstar_renders_fpr_redline_and_hotspots(self) -> None:
        digest = {
            "project": "demo", "forge": "github", "window_days": 7,
            "kpis": {
                "merged_mrs": 4, "ci_pipeline_total": 10, "ci_pipeline_pass_rate": 0.9,
                "ai_review_adoption_rate_pct": 80.0, "ai_review_fpr_pct": 20.0, "ai_review_fpr_alert": True,
                "ai_review_tp": 4, "ai_review_fp": 1, "ai_review_pending": 0,
                "escaped_incidents_recent": 0, "evolution_ledger_total": 3, "remaining_debt_classes": 0,
            },
            "review_feedback": {"fp_hotspots": [{"file": "pkg/x.py", "fp_count": 1}]},
            "debt_inventory": [],
        }
        md = render_weekly_markdown(digest)
        self.assertIn("20.0%", md)
        self.assertIn("超过 15% 红线", md)
        self.assertIn("`pkg/x.py`", md)

        cfg = DevKitConfig(repo_root=Path("."))
        offline = build_weekly_digest(cfg, forge="github", env={"AI_DEVKIT_TELEMETRY_DISABLED": "1"})
        self.assertFalse(offline["telemetry_scores"]["enabled"])


class TestTelemetryFailOpen(unittest.TestCase):
    def test_deterministic_ids_and_otlp_payload(self) -> None:
        tid = deterministic_trace_id("org/repo", 12, "abcdef123456")
        self.assertEqual(len(tid), 32)
        self.assertEqual(tid, deterministic_trace_id("org/repo", 12, "abcdef129999"))

        captured: list[tuple[str, dict, str]] = []

        def _urlopen(req, timeout=5.0):
            captured.append((req.full_url, json.loads(req.data.decode("utf-8")), req.get_header("Authorization")))
            return _FakeResp()

        env = {"LANGFUSE_OTEL_HOST": "http://lf.local:3000", "LANGFUSE_PUBLIC_KEY": "pk", "LANGFUSE_SECRET_KEY": "sk"}
        with patch("urllib.request.urlopen", side_effect=_urlopen):
            r_span = emit_otel_span(name="ai_devkit.mr_review", trace_id=tid, attributes={"tier": "Tier-2", "p1_count": 0}, tags=["github"], env=env)
            r_score = post_langfuse_score(trace_id=tid, name="ai_review_verdict", value=1.0, comment="tp", score_id="s1", env=env)
            r_bf = backfill_review_scores(
                None,
                {"items": [{"pr_number": 12, "commit_sha": "abcdef12", "file": "a.py", "line": 3, "verdict": "fp", "reason": "thumbsdown_award"}]},
                repo="org/repo", env=env,
            )
        self.assertTrue(r_span["sent"])
        self.assertTrue(r_score["sent"])
        self.assertEqual(r_bf, {"enabled": True, "attempted": 1, "sent": 1, "failed": 0})
        self.assertTrue(captured[0][0].endswith("/api/public/otel/v1/traces"))
        self.assertTrue(captured[0][2].startswith("Basic "))
        self.assertTrue(captured[1][0].endswith("/api/public/scores"))
        self.assertEqual(captured[2][1]["value"], 0.0)

    def test_fail_open_on_error_or_disabled(self) -> None:
        tid = deterministic_trace_id("org/repo", 1, "deadbeef")
        self.assertTrue(emit_otel_span(name="x", trace_id=tid, attributes={}, env={"AI_DEVKIT_TELEMETRY_DISABLED": "1"})["skipped"])
        env = {"LANGFUSE_HOST": "http://127.0.0.1:1", "LANGFUSE_PUBLIC_KEY": "pk", "LANGFUSE_SECRET_KEY": "sk"}
        with patch("urllib.request.urlopen", side_effect=OSError("down")):
            res = emit_otel_span(name="x", trace_id=tid, attributes={}, env=env)
            res2 = post_langfuse_score(trace_id=tid, name="n", value=0.0, env=env)
        self.assertFalse(res["sent"])
        self.assertFalse(res2["sent"])


if __name__ == "__main__":
    unittest.main()
