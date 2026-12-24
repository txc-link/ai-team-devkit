"""Tests for Multica 0.17.3 typed properties/workflow handoffs & GitLab 19.7 / OIDC / rtk docs."""
from __future__ import annotations

import io
from pathlib import Path
import re
import unittest
from unittest import mock
import urllib.error

from ai_devkit.ci import multica_notify
from ai_devkit.config import DevKitConfig
from ai_devkit.orchestration import (
    MulticaAdapter,
    TaskSpec,
    build_issue_properties,
    build_workflow_handoff,
    read_issue_properties,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


class MulticaTypedPropertiesTests(unittest.TestCase):
    def test_read_properties_prefers_structured_and_falls_back_to_markdown(self) -> None:
        legacy_issue = {
            "id": "iss-1",
            "identifier": "DEMO-12",
            "title": "[MR !45] feat: parser",
            "description": (
                "<!-- gitlab-mr-mirror:77:45 -->\n"
                "<!-- ai-devkit-contract allowed_paths=ai_devkit/ci/,tests/ -->\n"
                "- [x] `Tier-2`\n"
                "- **GitLab 状态**：流水线 `passed` | 目标看板态 `in_review`"
            ),
            "status": "in_review",
        }
        fb = read_issue_properties(legacy_issue, work_item_prefix="DEMO")
        self.assertEqual(fb["risk_tier"], "Tier-2")
        self.assertEqual(fb["mr_iid"], 45)
        self.assertEqual(fb["work_item"], "DEMO-12")
        self.assertEqual(fb["allowed_paths"], ["ai_devkit/ci/", "tests/"])
        self.assertEqual(fb["ci_status"], "passed")

        # Structured 0.17.3 properties (both dict and list-of-entries) win over Markdown fallback.
        typed_issue = {
            **legacy_issue,
            "properties": {
                "risk_tier": "Tier-3",
                "mr_iid": 99,
                "work_item": "DEMO-99",
                "allowed_paths": ["migrations/"],
                "ci_status": "failure",
            },
        }
        props = read_issue_properties(typed_issue, work_item_prefix="DEMO")
        self.assertEqual(props["risk_tier"], "Tier-3")
        self.assertEqual(props["mr_iid"], 99)
        self.assertEqual(props["work_item"], "DEMO-99")
        self.assertEqual(props["allowed_paths"], ["migrations/"])
        self.assertEqual(props["ci_status"], "failed")

        list_issue = {
            "description": "",
            "custom_properties": [{"key": "mr_iid", "value": "18"}, {"name": "ci_status", "value": "canceled"}],
        }
        self.assertEqual(read_issue_properties(list_issue), {"mr_iid": 18, "ci_status": "cancelled"})

    def test_workflow_handoff_blocks_done_downgrade_and_adapter_legacy_422_fallback(self) -> None:
        h_block = build_workflow_handoff("done", "blocked", ci_status="failed", risk_tier="Tier-2")
        self.assertTrue(h_block["blocked_by_terminal"])
        self.assertEqual(h_block["status"], "done")

        h_ok = build_workflow_handoff("in_progress", "in_review", ci_status="success", risk_tier="Tier-2")
        self.assertFalse(h_ok["blocked_by_terminal"])
        self.assertTrue(h_ok["changed"])
        self.assertEqual(h_ok["workflow"]["to"], "in_review")

        adapter = MulticaAdapter("https://mc.example", "tok", "ws-1", "demo")
        task = TaskSpec(
            task_id="t-1", kind="fix_review", repo="acme/demo", ref="ai/fix",
            title="[Fix] MR !7", description="fix", allowed_paths=("ai_devkit/ci/",),
            metadata={"mr_iid": 7, "risk_tier": "Tier-2", "work_item": "DEMO-7", "ci_status": "failed"},
        )
        seen_bodies: list[dict] = []

        def fake_req(url, tok, ws, method, path, body=None):
            seen_bodies.append(dict(body or {}))
            if len(seen_bodies) == 1:
                err = urllib.error.HTTPError(url, 422, "Unprocessable", {}, io.BytesIO(b"{}"))
                try:
                    raise err
                finally:
                    err.close()
            return {"id": "uuid-7", "identifier": "DEMO-7"}

        with mock.patch("ai_devkit.orchestration.dispatcher.multica_request", side_effect=fake_req):
            res = adapter.submit(task)
        self.assertTrue(res.ok)
        self.assertEqual(res.external_id, "DEMO-7")
        self.assertIn("properties", seen_bodies[0])
        self.assertEqual(seen_bodies[0]["properties"]["mr_iid"], 7)
        self.assertNotIn("properties", seen_bodies[1])

        # transition_workflow merges properties & guards terminal `done`.
        with mock.patch(
            "ai_devkit.orchestration.dispatcher.multica_request",
            side_effect=[{"id": "uuid-7", "title": "T", "status": "done", "properties": {"mr_iid": 7}}],
        ):
            t_done = adapter.transition_workflow("DEMO-7", "blocked")
        self.assertEqual(t_done.action, "skipped_terminal_done")

    def test_multica_notify_matches_and_writes_typed_properties_with_opt_out(self) -> None:
        cfg = DevKitConfig(
            repo_root=REPO_ROOT, project_name="demo", gitlab_project_id="77",
            forge_provider="gitlab", work_item_prefix="DEMO",
        )
        mc_env = {
            "CI_PROJECT_ID": "77",
            "AI_DEVKIT_MULTICA_URL": "https://mc.example",
            "AI_DEVKIT_MULTICA_WORKSPACE_ID": "ws-1",
            "AI_DEVKIT_MULTICA_TOKEN": "tok",
        }
        # Existing card matched purely via structured `properties.mr_iid` (zero HTML marker).
        issues = [
            {
                "id": "iss-55",
                "identifier": "DEMO-55",
                "title": "Typed card without HTML marker",
                "description": "Plain description",
                "status": "in_progress",
                "properties": build_issue_properties(mr_iid=55, risk_tier="Tier-2"),
            }
        ]
        sent: list[tuple[str, str, dict]] = []

        def fake_mc(url, tok, ws, method, path, body=None):
            sent.append((method, path, dict(body or {})))
            return {"id": "iss-55", "identifier": "DEMO-55"}

        with (
            mock.patch.object(multica_notify, "fetch_all_issues", return_value=issues),
            mock.patch.object(multica_notify, "multica_request", side_effect=fake_mc),
        ):
            res = multica_notify.sync_ci_event_to_multica(
                cfg,
                forge="gitlab",
                mr_iid=55,
                mr_title="feat: typed props",
                source_branch="feat/typed",
                pipeline_status="success",
                labels=["Tier-2"],
                changed_paths=["src/app.py"],
                env=mc_env,
            )
        self.assertEqual(res["action"], "updated")
        self.assertEqual(res["identifier"], "DEMO-55")
        put_payload = sent[0][2]
        self.assertEqual(put_payload["properties"]["mr_iid"], 55)
        self.assertEqual(put_payload["properties"]["ci_status"], "success")
        self.assertEqual(put_payload["properties"]["risk_tier"], "Tier-2")
        self.assertEqual(put_payload["workflow"]["to"], "in_review")

        # Opt-out env suppresses `properties`/`workflow` fields while keeping Markdown sync.
        sent.clear()
        with (
            mock.patch.object(multica_notify, "fetch_all_issues", return_value=issues),
            mock.patch.object(multica_notify, "multica_request", side_effect=fake_mc),
        ):
            multica_notify.sync_ci_event_to_multica(
                cfg,
                forge="gitlab",
                mr_iid=55,
                source_branch="feat/typed",
                pipeline_status="success",
                env={**mc_env, "AI_DEVKIT_MULTICA_TYPED_PROPERTIES": "0"},
            )
        self.assertNotIn("properties", sent[0][2])
        self.assertNotIn("workflow", sent[0][2])


class GitLab197DocsAndRuntimeRtkTests(unittest.TestCase):
    def test_gl197_docs_runner_values_and_rtk_dockerfile_hardening(self) -> None:
        setup_doc = (REPO_ROOT / "docs" / "GITLAB_CI_SETUP.md").read_text(encoding="utf-8")
        rancher_readme = (REPO_ROOT / "deploy" / "rancher" / "gitlab" / "README.md").read_text(encoding="utf-8")
        runner_vals = (REPO_ROOT / "deploy" / "rancher" / "gitlab" / "values-gitlab-runner.example.yaml").read_text(
            encoding="utf-8"
        )
        agent_df = (REPO_ROOT / "deploy" / "rancher" / "multica" / "Dockerfile.agent-runtime").read_text(
            encoding="utf-8"
        )

        for needle in (
            "gitlab_rails['nginx']",
            "18.7",
            "request_concurrency",
            "/api/v4/mcp",
            "mcp",
            "id_tokens",
            "magpie gateway-key oidc add",
            "MAGPIE_OIDC_TOKEN",
        ):
            self.assertIn(needle, setup_doc)
            self.assertIn(needle, rancher_readme)

        self.assertIn("request_concurrency = 2", runner_vals)
        for needle in ("ARG RTK_TARBALL_URL=", "ARG RTK_SHA256=", "sha256sum -c -", "rtk --version"):
            self.assertIn(needle, agent_df)
        self.assertIsNone(re.search(r"curl\b[^|\n]*\|\s*(?:ba)?sh", agent_df))


if __name__ == "__main__":
    unittest.main()
