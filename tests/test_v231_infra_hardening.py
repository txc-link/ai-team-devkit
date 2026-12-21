"""Unit tests for v2.3.1 infrastructure hardening fixes (tier, diagnoser, retries, review, base ref)."""
from __future__ import annotations

import datetime as dt
import io
import os
from pathlib import Path
import ssl
import subprocess
import tempfile
import unittest
from unittest import mock
import urllib.error

from ai_devkit.ci import failure_diagnoser, github_merge_queue, mr_review, mr_review_context, mr_review_publish
from ai_devkit.config import DevKitConfig
from ai_devkit.forge import gitlab
from ai_devkit.forge.github import GitHubClient
from ai_devkit.gates import mr_hygiene

REPO_ROOT = Path(__file__).resolve().parents[1]


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True)
    return proc.stdout.strip()


class _FakeHTTPResp:
    def __init__(self, payload: bytes, headers: dict[str, str] | None = None):
        self._buf = io.BytesIO(payload)
        self.headers = headers or {}

    def read(self) -> bytes:
        return self._buf.read()

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


class V231InfraHardeningTests(unittest.TestCase):
    def test_bug1_label_sync_and_mr_review_never_downgrade_tier3(self) -> None:
        put_calls: list[list[str]] = []
        fake_gh = mock.Mock()
        fake_gh.repo = "acme/demo"
        fake_gh.get_pull_request.return_value = {"labels": [{"name": "tier:3"}]}
        fake_gh.req.side_effect = lambda m, p, body=None: put_calls.append(body["labels"]) if m == "PUT" else {}
        res = mr_review_publish.sync_github_pr_review_labels(fake_gh, 10, "Tier-2", [], "completed")
        self.assertFalse(res["updated"])
        self.assertEqual(put_calls, [])

        fake_gh.get_pull_request.return_value = {"labels": [{"name": "tier:1"}]}
        mr_review_publish.sync_github_pr_review_labels(fake_gh, 10, "Tier-2", [], "completed")
        self.assertEqual(put_calls[-1], ["tier:2"])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _git(root, "init", "-b", "main")
            _git(root, "config", "user.email", "t@example.org")
            _git(root, "config", "user.name", "Tester")
            (root / "src").mkdir()
            (root / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")
            _git(root, "add", ".")
            _git(root, "commit", "-m", "base")
            base_sha = _git(root, "rev-parse", "HEAD")
            (root / "src" / "app.py").write_text("x = 2\n", encoding="utf-8")
            _git(root, "commit", "-am", "fix: tweak\n\nAI-Author-Model: gemini\nWork-Item: DEMO-1")

            captured_prompt: list[str] = []

            def _fake_call(**kwargs):
                captured_prompt.append(kwargs["diff_chunk"])
                return {"status": "completed", "p1_findings": [], "tier3_questions": [], "summary": "ok"}

            with (
                mock.patch.object(
                    GitHubClient,
                    "get_pull_request",
                    return_value={
                        "title": "Harden fail-closed default",
                        "body": "Intent: enforce fail-closed defaults per roadmap.",
                        "labels": [{"name": "tier:3"}],
                    },
                ),
                mock.patch.object(GitHubClient, "list_pull_requests", return_value=[]),
                mock.patch.object(mr_review, "call_openai_compatible_reviewer", side_effect=_fake_call),
            ):
                md, meta = mr_review.run_mr_review(
                    DevKitConfig(repo_root=root, github_repo="acme/demo", forge_provider="github", tier2_prefixes=("src/",)),
                    base_ref=base_sha,
                    mr_iid=30,
                    forge="github",
                    write_artifact=False,
                    env={
                        "GITHUB_TOKEN": "tok-test",
                        "AI_REVIEW_API_BASE": "https://api.example.org/v1",
                        "AI_REVIEW_API_KEY": "k-test",
                        "AI_REVIEW_MODEL": "deepseek-chat",
                    },
                )
            self.assertEqual(meta["tier"], "Tier-3")
            self.assertIn("Tier-3", md)
            self.assertTrue(captured_prompt)
            self.assertIn("[PR/MR INTENT CONTEXT", captured_prompt[0])
            self.assertIn("Harden fail-closed default", captured_prompt[0])

    def test_bug2_failure_diagnoser_strips_gh_ts_skips_teardown_and_classifies_transient(self) -> None:
        pg_teardown = "\n".join(
            f"2026-12-20T14:15:{i % 60:02d}.1234567Z database system is shut down; background worker exiting"
            for i in range(600)
        )
        raw_log = (
            "2026-12-20T14:10:01.0000000Z ##[group]Run pytest\n"
            "2026-12-20T14:10:05.1234567Z === FAILURES ===\n"
            "2026-12-20T14:10:05.2345678Z >       assert resp.status_code == 200\n"
            "2026-12-20T14:10:05.3456789Z E       AssertionError: assert 403 == 200\n"
            "2026-12-20T14:10:05.4567890Z === short test summary info ===\n"
            "2026-12-20T14:10:05.5678901Z FAILED tests/unit/test_demo.py::test_auth - assert 403 == 200\n"
            "2026-12-20T14:10:05.6789012Z ##[endgroup]\n"
            "2026-12-20T14:10:06.0000000Z Post job cleanup.\n"
            + pg_teardown
        )
        self.assertGreater(len(raw_log), 40_000)
        diag = failure_diagnoser.classify_and_extract_job_failure("backend-unit-and-eval", raw_log)
        self.assertEqual(diag["category"], "Python 测试失败")
        self.assertIn("FAILED tests/unit/test_demo.py::test_auth", diag["excerpt"])
        self.assertIn("AssertionError: assert 403 == 200", diag["excerpt"])
        self.assertNotIn("2026-12-20T14:10", diag["excerpt"])

        net_log = (
            "2026-12-20T14:20:01.0000000Z ##[error]Failed to CreateArtifact: "
            "Unable to make request: ECONNRESET\n"
        )
        net_diag = failure_diagnoser.classify_and_extract_job_failure("mechanical-gates-and-secrets", net_log)
        self.assertIn("瞬态", net_diag["category"])
        self.assertIn("rerun", net_diag["suggestion"])

    def test_bug3_transient_retries_and_nonblocking_upload_artifact(self) -> None:
        sleeps: list[float] = []
        gh = GitHubClient("acme/demo", "tok-test", sleep_fn=sleeps.append)
        attempts = {"n": 0}

        def _flaky_open(_req, timeout=25):
            attempts["n"] += 1
            if attempts["n"] == 1:
                raise ssl.SSLError("SSL: UNEXPECTED_EOF_WHILE_READING")
            if attempts["n"] == 2:
                raise urllib.error.HTTPError("https://api.github.com/test", 502, "Bad Gateway", {}, None)
            return _FakeHTTPResp(b'{"ok": true}')

        with mock.patch.object(gh._opener, "open", side_effect=_flaky_open):
            out = gh.req("GET", "repos/acme/demo/pulls/1")
        self.assertEqual(out, {"ok": True})
        self.assertEqual(attempts["n"], 3)
        self.assertEqual(sleeps, [0.5, 1.0])

        gl_sleeps: list[float] = []
        gl_attempts = {"n": 0}

        def _flaky_gl(_req, timeout=25):
            gl_attempts["n"] += 1
            if gl_attempts["n"] == 1:
                raise ConnectionResetError("ECONNRESET")
            return _FakeHTTPResp(b'{"id": 7}')

        with mock.patch.object(gitlab.urllib.request, "urlopen", side_effect=_flaky_gl):
            gl_out = gitlab.gitlab_request(
                "https://gitlab.example.org/api/v4",
                "tok",
                "projects/1/merge_requests/7",
                method="GET",
                sleep_fn=gl_sleeps.append,
            )
        self.assertEqual(gl_out, {"id": 7})
        self.assertEqual(gl_attempts["n"], 2)
        self.assertEqual(gl_sleeps, [0.5])

        for rel in (".github/workflows/ci.yml", "ai_devkit/templates/github_ci.yml.tmpl"):
            txt = (REPO_ROOT / rel).read_text(encoding="utf-8")
            idx = txt.index("actions/upload-artifact@v4")
            snippet = txt[idx : idx + 120]
            self.assertIn("continue-on-error: true", snippet, msg=rel)

    def test_bug4_symbol_index_ast_demotion_and_etag_watchdog(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            py_file = root / "big_mod.py"
            body_lines = ["_CURRENT_VERIFIED_IDENTITY = None", "def verify_trusted_internal_auth():", "    return True"]
            body_lines.extend(f"def helper_{i}():\n    return {i}" for i in range(420))
            src_txt = "\n".join(body_lines) + "\n"
            self.assertGreater(len(src_txt), 12_000)
            py_file.write_text(src_txt, encoding="utf-8")

            fdiff = "@@ -700,2 +700,2 @@\n-    return 350\n+    return 999\n"
            ctx = mr_review_context.extract_enclosing_source_context(root, "big_mod.py", fdiff, max_chars=8_000)
            self.assertIn("[MODULE SYMBOL INDEX FOR big_mod.py]", ctx)
            self.assertIn("L1: _CURRENT_VERIFIED_IDENTITY", ctx)
            self.assertIn("L2: def verify_trusted_internal_auth", ctx)

            findings = [
                {
                    "file": "big_mod.py",
                    "line": 700,
                    "title": "未定义变量",
                    "issue": "`_CURRENT_VERIFIED_IDENTITY` 未定义，运行时会抛 `NameError`",
                },
                {
                    "file": "big_mod.py",
                    "line": 700,
                    "title": "未定义变量",
                    "issue": "`_REALLY_MISSING_SYMBOL` 未定义，运行时会抛 `NameError`",
                },
            ]
            kept, demoted = mr_review_publish.filter_false_undefined_symbol_p1s(findings, root)
            self.assertEqual(len(kept), 1)
            self.assertIn("_REALLY_MISSING_SYMBOL", kept[0]["issue"])
            self.assertEqual(len(demoted), 1)
            self.assertIn("_CURRENT_VERIFIED_IDENTITY", demoted[0])

        # Watchdog clears stale ai:fixing immediately (<30m) when HEAD moved past dispatch SHA.
        now = dt.datetime(2026, 12, 20, 4, 0, tzinfo=dt.timezone.utc)
        cfg = DevKitConfig(repo_root=Path("."), fixing_timeout_minutes=30)
        pr = {"number": 31, "sha": "bbbb2222cccc", "labels": ["ai:fixing"], "has_conflicts": False}
        fake_cli = mock.Mock()
        fake_cli.list_issue_comments.return_value = [{"body": "<!-- ai-devkit-fix-dispatch:31:aaaa1111 -->"}]
        fake_cli.list_issue_events.return_value = [
            {"event": "labeled", "label": {"name": "ai:fixing"}, "created_at": (now - dt.timedelta(minutes=2)).isoformat()}
        ]
        wd = github_merge_queue.check_fixing_watchdog(cfg, fake_cli, pr, now=now)
        self.assertIsNotNone(wd)
        self.assertEqual(wd["action"], "cleared_after_push")
        fake_cli.set_pr_labels.assert_called_once()

        # ETag 304 still triggers watchdog check for PRs carrying ai:fixing.
        etag_cli = mock.Mock()
        etag_cli.list_pull_requests_conditional.return_value = (
            [{"number": 31, "labels": [{"name": "ai:fixing"}]}],
            True,
        )
        etag_cli.get_pull_request.return_value = {
            "number": 31,
            "state": "open",
            "title": "PR 31",
            "head": {"ref": "feat/p31", "sha": "bbbb2222cccc"},
            "base": {"ref": "main", "sha": "base0000"},
            "labels": [{"name": "ai:fixing"}],
        }
        etag_cli.list_issue_comments.return_value = [{"body": "<!-- ai-devkit-fix-dispatch:31:aaaa1111 -->"}]
        etag_cli.list_issue_events.return_value = []
        radar_res = github_merge_queue.run_github_health_radar(cfg, etag_cli, use_etag=True)
        self.assertTrue(radar_res["not_modified"])
        self.assertEqual(len(radar_res["watchdog_recovered"]), 1)
        self.assertEqual(radar_res["watchdog_recovered"][0]["action"], "cleared_after_push")

    def test_bug5_mr_hygiene_prefers_origin_main_over_stale_local_main(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            remote = root / "remote.git"
            work = root / "work"
            _git(root, "init", "--bare", str(remote))
            _git(root, "init", "-b", "main", str(work))
            _git(work, "config", "user.email", "t@example.org")
            _git(work, "config", "user.name", "Tester")
            (work / ".gitlab" / "issue_templates").mkdir(parents=True)
            (work / ".gitlab" / "merge_request_templates").mkdir(parents=True)
            (work / ".gitlab" / "issue_templates" / "agent_ready.md").write_text("Tier-1 I/O\n", encoding="utf-8")
            (work / ".gitlab" / "merge_request_templates" / "Default.md").write_text(
                "Risk Tier Proof of Work Work-Item\n", encoding="utf-8"
            )
            (work / "a.py").write_text("x = 1\n", encoding="utf-8")
            _git(work, "add", ".")
            _git(work, "commit", "-m", "initial")
            _git(work, "remote", "add", "origin", str(remote))
            _git(work, "push", "-u", "origin", "main")
            stale_main_sha = _git(work, "rev-parse", "HEAD")

            # Advance origin/main ahead of stale local main.
            (work / "b.py").write_text("y = 2\n", encoding="utf-8")
            _git(work, "add", "b.py")
            _git(work, "commit", "-m", "upstream advance without trailers")
            _git(work, "push", "origin", "main")

            # Create ai/* branch on top of origin/main; leave local main stale behind.
            _git(work, "checkout", "-b", "ai/test-branch", "origin/main")
            _git(work, "branch", "-f", "main", stale_main_sha)
            (work / "c.py").write_text("z = 3\n", encoding="utf-8")
            _git(work, "add", "c.py")
            _git(work, "commit", "-m", "feat: valid\n\nAI-Author-Model: gemini\nWork-Item: DEMO-2")

            with mock.patch.dict(
                os.environ,
                {"PATH": os.environ.get("PATH", ""), "HOME": os.environ.get("HOME", "")},
                clear=True,
            ):
                self.assertEqual(mr_hygiene.resolve_preferred_base_ref(work, "main"), "refs/remotes/origin/main")
                self.assertEqual(
                    mr_hygiene.resolve_preferred_base_ref(work, "main", explicit="main"),
                    "refs/remotes/origin/main",
                )
                ok, msg = mr_hygiene.check(DevKitConfig(repo_root=work, forge_provider="gitlab"))
            self.assertTrue(ok, msg)


if __name__ == "__main__":
    unittest.main()
