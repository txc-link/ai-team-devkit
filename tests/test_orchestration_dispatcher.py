"""Tests for Issue #32: orchestration Dispatcher SPI & pluggable fix backends."""
from __future__ import annotations

import io
import json
from pathlib import Path
import re
import tempfile
import unittest
from unittest import mock
import urllib.error

from ai_devkit.ci import review_fix_dispatch
from ai_devkit.config import load_config
from ai_devkit.orchestration import (
    DispatchResult,
    GitHubWorkflowAdapter,
    MulticaAdapter,
    TaskSpec,
    WebhookAdapter,
    build_dispatcher,
    sign_hmac_sha256,
    verify_hmac_sha256,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


class _FakeResp:
    def __init__(self, status: int = 200, payload: bytes = b"{}") -> None:
        self.status = status
        self._payload = payload

    def read(self) -> bytes:
        return self._payload

    def __enter__(self) -> "_FakeResp":
        return self

    def __exit__(self, *_: object) -> None:
        return None


class OrchestrationDispatcherTests(unittest.TestCase):
    def _sample_task(self) -> TaskSpec:
        return TaskSpec(
            task_id="t-1", kind="fix_review", repo="acme/demo", ref="ai/fix-1",
            title="[Fix-review] PR #1", description="fix P1", agent="demo-bot",
            metadata={"pr_number": "1"},
        )

    def test_hmac_sign_and_verify(self) -> None:
        body = b'{"ok":true}'
        sig = sign_hmac_sha256("sec", "1700000000", body)
        self.assertTrue(verify_hmac_sha256("sec", "1700000000", body, sig, now=1700000060))
        self.assertFalse(verify_hmac_sha256("sec", "1700000000", b'{"ok":false}', sig, now=1700000060))
        self.assertFalse(verify_hmac_sha256("sec", "1700000000", body, sig, now=1700000900))
        self.assertFalse(verify_hmac_sha256("sec", "not-an-int", body, sig, now=1700000060))

    def test_multica_adapter_lifecycle(self) -> None:
        adapter = MulticaAdapter("https://mc.example", "tok", "ws-1", "demo")
        with (
            mock.patch("ai_devkit.orchestration.dispatcher.find_sandbox_agent_id", return_value="ag-1"),
            mock.patch("ai_devkit.orchestration.dispatcher.multica_request", side_effect=[
                {"id": "uuid-1", "identifier": "DEMO-1"},
                {"status": "in_progress"},
                {"ok": True},
                {"status": "cancelled"},
            ]) as p_req,
        ):
            self.assertEqual(adapter.submit(self._sample_task()).external_id, "DEMO-1")
            self.assertEqual(adapter.observe("DEMO-1").status, "in_progress")
            self.assertTrue(adapter.steer("DEMO-1", "recheck").ok)
            self.assertEqual(adapter.cancel("DEMO-1").status, "cancelled")
        self.assertEqual(p_req.call_args_list[0].args[4], "/api/issues")

    def test_github_workflow_and_webhook_adapters(self) -> None:
        wf = GitHubWorkflowAdapter("acme/demo", "gh-tok", workflow="agent-autofix.yml", ref="main")
        with mock.patch("urllib.request.urlopen", return_value=_FakeResp(204)) as p_open:
            res = wf.submit(self._sample_task())
        self.assertTrue(res.ok)
        req = p_open.call_args.args[0]
        self.assertIn("/actions/workflows/agent-autofix.yml/dispatches", req.full_url)
        self.assertFalse(GitHubWorkflowAdapter("", "").submit(self._sample_task()).ok)

        with self.assertRaises(ValueError):
            WebhookAdapter("file:///etc/passwd")
        wh = WebhookAdapter("https://hooks.example/secret-path", secret="my-secret")
        with mock.patch("urllib.request.urlopen", return_value=_FakeResp(202)) as p_open:
            res_wh = wh.submit(self._sample_task())
        self.assertTrue(res_wh.ok)
        req_wh = p_open.call_args.args[0]
        self.assertIn("x-devkit-signature-256", {k.lower(): v for k, v in req_wh.headers.items()})
        err = urllib.error.HTTPError(wh.url, 502, "Bad Gateway", {}, io.BytesIO(b""))
        with mock.patch("urllib.request.urlopen", side_effect=err):
            failed = wh.submit(self._sample_task())
        self.assertFalse(failed.ok)
        self.assertEqual(failed.detail, "http_502")
        self.assertNotIn("secret-path", failed.detail)

    def test_dispatch_fix_task_uses_webhook_without_multica(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / ".ai-devkit.yml").write_text(
                'project:\n  name: "demo"\nforge:\n  provider: "github"\nreview:\n  fix_backend: "webhook"\n  fix_webhook_url: "https://hooks.example/fix"\n',
                encoding="utf-8",
            )
            cfg = load_config(root)
            self.assertIsInstance(build_dispatcher(cfg, env={}), WebhookAdapter)
            fake_gh = mock.MagicMock()
            fake_gh.get_pull_request.return_value = {"head": {"sha": "abc123456789", "ref": "ai/fix-1"}, "base": {"ref": "main"}, "labels": [{"name": "ai:fix-review"}]}
            fake_gh.list_pr_files.return_value = ["src/app.py"]
            fake_gh.list_review_threads.return_value = [{"id": "th-1", "isResolved": False, "path": "src/app.py", "line": 3, "comments": {"nodes": [{"body": "P1 bug", "databaseId": 9}]}}]
            fake_gh.list_issue_comments.return_value = []
            fake_adapter = mock.MagicMock()
            fake_adapter.submit.return_value = DispatchResult(True, "webhook", "submit", external_id="t-1", status="202")
            with (
                mock.patch.object(review_fix_dispatch, "GitHubClient", return_value=fake_gh),
                mock.patch.object(review_fix_dispatch, "_verify_fix_trigger_actor_github", return_value=(True, "owner")),
                mock.patch.object(review_fix_dispatch, "build_dispatcher", return_value=fake_adapter),
            ):
                out = review_fix_dispatch.dispatch_fix_task(cfg, forge="github", number=7, mode="review", env={"GITHUB_TOKEN": "tok", "GITHUB_REPOSITORY": "acme/demo"})
            self.assertTrue(out["ok"])
            self.assertEqual(out["action"], "dispatched_webhook")
            fake_gh.set_pr_labels.assert_called_once()

    def test_autofix_template_has_no_expression_injection_in_run_blocks(self) -> None:
        raw = (REPO_ROOT / "ai_devkit" / "templates" / "github_agent_autofix.yml.tmpl").read_text(encoding="utf-8")
        rendered = raw.format(default_branch="main", github_runner="ubuntu-latest")
        self.assertIn("workflow_dispatch:", rendered)
        for run_block in re.findall(r"run:\s*\|?\n((?:[ ]{10,}.*\n)+)", rendered):
            self.assertNotIn("${{ inputs.", run_block)
            self.assertNotIn("${{ github.event.", run_block)


if __name__ == "__main__":
    unittest.main()
