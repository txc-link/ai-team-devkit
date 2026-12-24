"""Unit tests for GitLabPipelineAdapter, GitLab Northstar/escape issues, and --gitlab-scheme."""
from __future__ import annotations

import io
import json
from pathlib import Path
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest.mock import MagicMock, patch
import urllib.error

from ai_devkit.cli import main as cli_main
from ai_devkit.ci.northstar import post_northstar_gitlab_issue, post_risk_advisory_gitlab_issue
from ai_devkit.config import DevKitConfig, load_config
from ai_devkit.orchestration.budget_guard import BudgetGuardedAdapter
from ai_devkit.orchestration.contracts import TaskSpec
from ai_devkit.orchestration.dispatcher import GitLabPipelineAdapter, build_dispatcher
from ai_devkit.scaffold import init_repository


class _FakeResponse:
    def __init__(self, payload: dict, status: int = 201) -> None:
        self._raw = json.dumps(payload).encode("utf-8")
        self.status = status

    def read(self) -> bytes:
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *_a):
        return False


class _FakeGitLabIssueClient:
    def __init__(self) -> None:
        self.created: list[dict] = []

    def create_or_find_issue(self, *, title: str, body: str, labels=None, dedup_marker: str = "") -> dict:
        self.created.append({"title": title, "body": body, "labels": labels, "dedup_marker": dedup_marker})
        return {"number": 15, "iid": 15, "web_url": "https://gl.example/org/app/-/issues/15", "html_url": "https://gl.example/org/app/-/issues/15", "action": "created"}


class GitLabDispatcherNorthstarAndSchemeTests(unittest.TestCase):
    def test_gitlab_pipeline_adapter_api_trigger_observe_cancel_and_errors(self) -> None:
        task = TaskSpec(task_id="t-1", kind="fix_review", repo="org/app", ref="feat/x", title="Fix", description="d", agent="codex", metadata={"mr_iid": 7})

        # Unconfigured fails closed
        bad = GitLabPipelineAdapter("", api_url="", token="")
        self.assertFalse(bad.submit(task).ok)
        self.assertEqual(bad.submit(task).detail, "gitlab_pipeline_unconfigured")

        # API token submit + observe + cancel + unsupported steer
        api_ad = GitLabPipelineAdapter("org/sub/app", api_url="https://gl.example/api/v4", token="glpat-1")
        captured: list[tuple[str, str, dict, bytes]] = []

        def fake_urlopen(req, timeout=20):
            captured.append((req.get_method(), req.full_url, dict(req.header_items()), req.data or b""))
            if req.full_url.endswith("/cancel"):
                return _FakeResponse({"id": 88, "status": "canceled"}, status=200)
            return _FakeResponse({"id": 88, "status": "running", "web_url": "https://gl.example/p/88"}, status=201)

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            r_sub = api_ad.submit(task)
            r_obs = api_ad.observe("88")
            r_can = api_ad.cancel("88")
        self.assertTrue(r_sub.ok)
        self.assertEqual(r_sub.external_id, "88")
        self.assertIn("projects/org%2Fsub%2Fapp/pipeline", captured[0][1])
        self.assertEqual(captured[0][2]["Private-token"], "glpat-1")
        self.assertTrue(r_obs.ok)
        self.assertEqual(r_obs.status, "running")
        self.assertTrue(r_can.ok)
        self.assertEqual(r_can.status, "canceled")
        self.assertEqual(api_ad.steer("88", "hint").action, "unsupported")

        # Trigger token path uses form-encoded trigger/pipeline & observe requires API token
        trig_ad = GitLabPipelineAdapter("42", api_url="https://gl.example/api/v4", trigger_token="glptt-1")
        captured.clear()
        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            r_trig = trig_ad.submit(task)
        self.assertTrue(r_trig.ok)
        self.assertTrue(captured[0][1].endswith("/projects/42/trigger/pipeline"))
        self.assertIn(b"token=glptt-1", captured[0][3])
        self.assertEqual(trig_ad.observe("88").detail, "observe_requires_api_token")

        # HTTP error returns ok=False
        http_err = urllib.error.HTTPError("https://gl.example", 403, "Forbidden", {}, None)
        try:
            with patch("urllib.request.urlopen", side_effect=http_err):
                err_res = api_ad.submit(task)
            self.assertFalse(err_res.ok)
            self.assertEqual(err_res.detail, "http_403")
        finally:
            http_err.close()

    def test_build_dispatcher_gitlab_pipeline_and_budget_guard(self) -> None:
        cfg = DevKitConfig(
            repo_root=Path("."),
            gitlab_api_url="https://gl.example/api/v4",
            gitlab_project_id="42",
            orchestration_budget={"max_calls_per_day": 50},
        )
        ad = build_dispatcher(cfg, backend="gitlab_pipeline", env={"GITLAB_TOKEN": "glpat-2"})
        self.assertIsInstance(ad, BudgetGuardedAdapter)
        self.assertEqual(ad.backend_name, "gitlab_pipeline")

    def test_gitlab_northstar_and_risk_advisory_issues(self) -> None:
        cfg = DevKitConfig(repo_root=Path("."), project_name="demo", gitlab_api_url="https://gl.example/api/v4", gitlab_project_id="42")
        digest = {
            "forge": "gitlab",
            "generated_at": "2026-12-24T05:00:00Z",
            "window_days": 7,
            "kpis": {},
            "auto_merge_escape": {"downgrade_recommended": True, "downgrade_reasons": ["7-day auto-merge escape rate 12.5% > 5.0%"], "escaped_refs": ["!9->!4"]},
        }
        fake = _FakeGitLabIssueClient()
        r1 = post_northstar_gitlab_issue(cfg, digest, gitlab_client=fake)
        r2 = post_risk_advisory_gitlab_issue(cfg, digest, gitlab_client=fake)
        self.assertTrue(r1["posted"])
        self.assertEqual(r1["forge"], "gitlab")
        self.assertTrue(r2["posted"])
        self.assertEqual(r2["forge"], "gitlab")
        self.assertEqual(len(fake.created), 2)
        self.assertIn("ai-devkit-northstar:2026-12-24", fake.created[0]["dedup_marker"])
        self.assertIn("ai-devkit-northstar-downgrade:2026-12-24", fake.created[1]["dedup_marker"])

        # No-op when downgrade not recommended
        digest_ok = {**digest, "auto_merge_escape": {"downgrade_recommended": False}}
        self.assertFalse(post_risk_advisory_gitlab_issue(cfg, digest_ok, gitlab_client=fake)["posted"])

        # Fail-closed when missing token
        with patch.dict("os.environ", {}, clear=True):
            r_no_tok = post_northstar_gitlab_issue(cfg, digest, env={})
        self.assertFalse(r_no_tok["posted"])

        # CLI northstar --forge gitlab --post-issue dispatches both GitLab issue publishers
        buf = io.StringIO()
        with patch("ai_devkit.ci.northstar.build_weekly_digest", return_value=dict(digest)), \
             patch("ai_devkit.ci.northstar.post_northstar_gitlab_issue", return_value={"posted": True, "iid": 15}) as m_ns, \
             patch("ai_devkit.ci.northstar.post_risk_advisory_gitlab_issue", return_value={"posted": True, "iid": 16}) as m_adv:
            with redirect_stdout(buf):
                rc = cli_main(["ci", "northstar", "--forge", "gitlab", "--post-issue", "--json"])
        self.assertEqual(rc, 0)
        m_ns.assert_called_once()
        m_adv.assert_called_once()
        parsed = json.loads(buf.getvalue())
        self.assertEqual(parsed["posted_issue"]["iid"], 15)
        self.assertEqual(parsed["risk_advisory_issue"]["iid"], 16)

    def test_scaffold_and_cli_gitlab_scheme_http_and_normalization(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d1 = Path(tmp) / "repo-http"
            init_repository(d1, forge="gitlab", gitlab_host="gitlab.lan:8929", gitlab_scheme="http", gitlab_project_id="9")
            c1 = load_config(d1)
            self.assertEqual(c1.gitlab_api_url, "http://gitlab.lan:8929/api/v4")

            d2 = Path(tmp) / "repo-prefixed"
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli_main([
                    "init", str(d2), "--forge", "gitlab",
                    "--gitlab-host", "http://gitlab.internal:8929/",
                    "--gitlab-project-id", "12", "--no-ci",
                ])
            self.assertEqual(rc, 0)
            c2 = load_config(d2)
            self.assertEqual(c2.gitlab_api_url, "http://gitlab.internal:8929/api/v4")


if __name__ == "__main__":
    unittest.main()
