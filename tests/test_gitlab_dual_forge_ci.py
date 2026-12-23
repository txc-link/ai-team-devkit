"""Tests for PR 1A GitLab dual-forge CI orchestration, CLI flags, diagnostics, northstar & entropy GC."""
from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from ai_devkit.ci import (
    entropy_gc,
    failure_diagnoser,
    merge_queue,
    mr_review,
    mr_review_publish,
    multica_notify,
    northstar,
    overlap_notifier,
    rebase_reuse,
    review_feedback,
    review_fix_dispatch,
)
from ai_devkit.cli import build_parser
from ai_devkit.config import DevKitConfig
from ai_devkit.forge import env as forge_env
from ai_devkit.forge import gitlab as gitlab_forge


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout.strip()


class _FakeGLClient:
    def __init__(self, responses: dict[str, object], raw_responses: dict[str, str] | None = None):
        self.responses = responses
        self.raw_responses = raw_responses or {}
        self.calls: list[tuple[str, str, dict | None]] = []

    def req(self, method: str, path: str, body: dict | None = None):
        self.calls.append((method, path, body))
        if method == "GET":
            if path in self.responses:
                return self.responses[path]
            stripped = path.replace("&per_page=100&page=1", "").replace("?per_page=100&page=1", "")
            if stripped in self.responses:
                return self.responses[stripped]
            base = path.split("?", 1)[0]
            if base in self.responses:
                return self.responses[base]
            if "per_page=" in path and "page=1" not in path:
                return []
            return {}
        return {"id": 99}

    def req_raw(self, path: str) -> str:
        if path in self.raw_responses:
            return self.raw_responses[path]
        raise FileNotFoundError(path)


class GitLabDualForgeCiTests(unittest.TestCase):
    def setUp(self):
        self.cfg = DevKitConfig(
            repo_root=Path("."),
            project_name="demo",
            work_item_prefix="DEMO",
            default_branch="main",
            gitlab_api_url="https://gitlab.example.local/api/v4",
            gitlab_project_id="42",
            multica_url="https://mc.example.local",
            multica_workspace_slug="demo-ws",
            multica_workspace_id="ws-1",
            multica_ignore_work_items=("DEMO-1",),
            review_marker="<!-- custom-ai-review -->",
            inline_marker_prefix="custom-ai-inline",
            diag_marker="<!-- custom-ci-diag -->",
            mq_status_marker="<!-- custom-mq-status -->",
            fix_marker_prefix="custom-fix-review",
        )

    def test_forge_env_gitlab_mr_web_url(self):
        ctx = forge_env.resolve_change_context(
            env={
                "GITLAB_CI": "true",
                "CI_MERGE_REQUEST_IID": "17",
                "CI_MERGE_REQUEST_PROJECT_URL": "https://gitlab.example.local/org/demo",
                "CI_MERGE_REQUEST_TITLE": "feat: add x",
            }
        )
        self.assertEqual(ctx["web_url"], "https://gitlab.example.local/org/demo/-/merge_requests/17")

        ctx_explicit = forge_env.resolve_change_context(
            env={
                "GITLAB_CI": "true",
                "CI_MERGE_REQUEST_IID": "18",
                "CI_MERGE_REQUEST_URL": "https://gitlab.example.local/org/demo/-/merge_requests/18",
            }
        )
        self.assertEqual(ctx_explicit["web_url"], "https://gitlab.example.local/org/demo/-/merge_requests/18")

    def test_gitlab_auth_headers_job_token_and_get_text(self):
        self.assertEqual(gitlab_forge._auth_headers("", "jt-123"), {"JOB-TOKEN": "jt-123"})
        self.assertEqual(gitlab_forge._auth_headers("pt-123", "jt-123"), {"PRIVATE-TOKEN": "pt-123"})
        fake_resp = mock.MagicMock()
        fake_resp.__enter__.return_value = fake_resp
        fake_resp.read.return_value = b"line1\nline2\nline3"
        with mock.patch("urllib.request.urlopen", return_value=fake_resp) as m_open:
            txt = gitlab_forge.gitlab_get_text(
                "https://gitlab.example.local/api/v4", "", "projects/42/jobs/7/trace", job_token="jt-1", tail_chars=5
            )
        self.assertEqual(txt, "line3")
        req_obj = m_open.call_args.args[0]
        self.assertEqual(req_obj.get_header("Job-token"), "jt-1")

    def test_multica_notify_gitlab_ff_merge_diagnostics_and_cascade(self):
        # Umbrella multi-line Work-Item trailer is ignored instead of falling back to inline prose.
        self.assertIsNone(
            multica_notify.extract_work_item(
                ["Summary mentions DEMO-12\n\nWork-Item: DEMO-1"],
                prefix="DEMO",
                ignore={"DEMO-1"},
            )
        )
        self.assertEqual(
            multica_notify.extract_mr_iid_from_commit(["See merge request org/demo!23"]),
            23,
        )

        # Retry deduplication & allow_failure filtering.
        jobs = [
            {"id": 1, "name": "unit-tests", "status": "failed", "allow_failure": False},
            {"id": 2, "name": "unit-tests", "status": "success", "allow_failure": False},
            {"id": 3, "name": "mr-ai-review", "status": "failed", "allow_failure": True},
            {"id": 4, "name": "multica-notify", "status": "running", "allow_failure": False},
        ]
        with mock.patch.object(multica_notify, "gitlab_request", return_value=jobs):
            verdict, detail, failed_objs = multica_notify.resolve_gitlab_pipeline_outcome(
                "https://gitlab.example.local/api/v4", "42", "100", token="tok"
            )
        self.assertEqual((verdict, detail, failed_objs), ("passed", [], []))

        # Failed pipeline -> diagnostic comment posted + Multica addon included.
        mc_calls: list[tuple[str, str, dict | None]] = []
        issues = [
            {
                "id": "iss-mr",
                "identifier": "DEMO-10",
                "title": "[MR !23] feat: x",
                "status": "in_review",
                "description": "<!-- gitlab-mr-mirror:42:23 -->",
            },
            {
                "id": "iss-fix",
                "identifier": "DEMO-11",
                "title": "[Fix-review] MR !23",
                "status": "todo",
                "description": "<!-- custom-fix-review:42:23:abcd1234 -->",
            },
        ]
        failed_jobs = [{"id": 9, "name": "gates", "status": "failed", "allow_failure": False, "web_url": "https://gl/j/9"}]
        env_fail = {
            "GITLAB_CI": "true",
            "CI_PROJECT_ID": "42",
            "CI_API_V4_URL": "https://gitlab.example.local/api/v4",
            "CI_PROJECT_URL": "https://gitlab.example.local/org/demo",
            "CI_MERGE_REQUEST_IID": "23",
            "CI_MERGE_REQUEST_TITLE": "feat: x",
            "CI_COMMIT_SHA": "abcd12345678",
            "CI_PIPELINE_ID": "200",
            "GITLAB_REVIEW_TOKEN": "gl-tok",
            "MULTICA_URL": "https://mc.example.local",
            "MULTICA_WORKSPACE_ID": "ws-1",
            "MULTICA_TOKEN": "mc-tok",
        }
        with (
            mock.patch.object(multica_notify, "gitlab_request", return_value={"description": ""}),
            mock.patch.object(multica_notify, "resolve_gitlab_pipeline_outcome", return_value=("failed", ["gates"], failed_jobs)),
            mock.patch.object(failure_diagnoser, "diagnose_failed_jobs_gitlab", return_value=[{"job": "gates", "job_url": "", "category": "门禁", "summary": "bad", "excerpt": "e", "suggestion": "fix"}]),
            mock.patch.object(failure_diagnoser, "upsert_gitlab_diagnostic_note", return_value="created:1") as m_diag_note,
            mock.patch.object(multica_notify, "fetch_all_issues", return_value=issues),
            mock.patch.object(multica_notify, "multica_request", side_effect=lambda u, t, w, m, p, b=None: mc_calls.append((m, p, b)) or {}),
        ):
            res_fail = multica_notify.sync_ci_event_to_multica(self.cfg, forge="gitlab", pipeline_status="auto", env=env_fail)
        self.assertEqual(res_fail["status"], "blocked")
        m_diag_note.assert_called_once()
        self.assertIn("CI 失败原因与修复建议", mc_calls[0][2]["description"])

        # FF merge to main -> API lookup MR IID, green recovery only_if_exists=True, cascade fix sub-card to done.
        mc_calls.clear()
        env_merge = {
            "GITLAB_CI": "true",
            "CI_PROJECT_ID": "42",
            "CI_API_V4_URL": "https://gitlab.example.local/api/v4",
            "CI_COMMIT_BRANCH": "main",
            "CI_DEFAULT_BRANCH": "main",
            "CI_COMMIT_SHA": "deadbeef1234",
            "CI_COMMIT_MESSAGE": "feat: merged cleanly",
            "CI_PIPELINE_ID": "201",
            "GITLAB_REVIEW_TOKEN": "gl-tok",
            "MULTICA_URL": "https://mc.example.local",
            "MULTICA_WORKSPACE_ID": "ws-1",
            "MULTICA_TOKEN": "mc-tok",
        }
        with (
            mock.patch.object(multica_notify, "gitlab_request", return_value={"description": ""}),
            mock.patch.object(multica_notify, "lookup_mr_iid_by_commit", return_value=23),
            mock.patch.object(multica_notify, "resolve_gitlab_pipeline_outcome", return_value=("passed", [], [])),
            mock.patch.object(failure_diagnoser, "upsert_gitlab_diagnostic_note", return_value="noop_clean") as m_green,
            mock.patch.object(multica_notify, "fetch_all_issues", return_value=issues),
            mock.patch.object(multica_notify, "multica_request", side_effect=lambda u, t, w, m, p, b=None: mc_calls.append((m, p, b)) or {}),
        ):
            res_done = multica_notify.sync_ci_event_to_multica(
                self.cfg, forge="gitlab", pipeline_status="auto", mode="comment", auto_mirror=False, env=env_merge
            )
        self.assertEqual(res_done["status"], "done")
        self.assertEqual(res_done["cascaded_fix_cards"], ["DEMO-11"])
        self.assertTrue(m_green.call_args.kwargs["only_if_exists"])
        self.assertTrue(any(m == "POST" and p.endswith("/comments") for m, p, _ in mc_calls))

    def test_merge_queue_gitlab_injected_client_tier2_gate_and_watch(self):
        cfg_t2 = DevKitConfig(
            repo_root=Path("."),
            project_name="demo",
            gitlab_api_url="https://gitlab.example.local/api/v4",
            gitlab_project_id="42",
            mq_require_ai_zero_p1_tiers=("Tier-1", "Tier-2"),
            mq_status_marker="<!-- custom-mq-status -->",
        )
        mr_detail = {
            "iid": 5, "title": "feat: api", "sha": "aaa11122", "labels": ["mq:ready"], "upvotes": 0,
            "author": {"id": 1}, "draft": False, "blocking_discussions_resolved": True, "has_conflicts": False,
            "diverged_commits_count": 0, "head_pipeline": {"id": 77, "status": "success", "sha": "aaa11122"},
        }
        mr_conflict = {
            "iid": 6, "title": "feat: conflict", "sha": "bbb22233", "labels": [], "upvotes": 1,
            "author": {"id": 1}, "draft": False, "blocking_discussions_resolved": True, "has_conflicts": True,
        }
        client = _FakeGLClient(
            {
                "projects/42": {"merge_method": "ff"},
                "projects/42/members/all": [{"id": 1, "username": "dev", "access_level": 30}, {"id": 2, "username": "lead", "access_level": 40}],
                "projects/42/merge_requests?state=opened&labels=mq%3Aready&order_by=created_at&sort=asc": [mr_detail],
                "projects/42/merge_requests?state=opened&order_by=created_at&sort=asc": [mr_conflict, mr_detail],
                "projects/42/merge_requests/5/diffs": [{"new_path": "src/service.py"}],
                "projects/42/merge_requests/6/diffs": [{"new_path": "src/conflict.py"}],
                "projects/42/merge_requests/5": mr_detail,
                "projects/42/merge_requests/5/resource_label_events": [{"action": "add", "label": {"name": "mq:ready"}, "user": {"id": 2}}],
                "projects/42/pipelines/77/jobs": [{"id": 88, "name": "mr-ai-review", "status": "success"}],
                "projects/42/merge_requests/5/notes": [],
                "projects/42/merge_requests/6/notes": [],
            },
            raw_responses={
                "projects/42/jobs/88/artifacts/artifacts/mr-review.json": json.dumps(
                    {"commit_sha": "aaa11122", "p1_count": 2, "review": {"status": "completed", "p1_findings": [{}, {}]}}
                )
            },
        )
        # Fast path label-only dequeue due to Tier-2 zero-P1 gate.
        res = merge_queue.process_gitlab_queue(
            cfg_t2, client=client, accept_upvotes=False, auto_tier1=False, dry_run=True
        )
        self.assertEqual(res["decision"], "dequeue")
        self.assertIn("2 P1 blocker", res["reason"])

        # Conflicted upvote triggers notify_skipped_upvote with custom marker.
        client_up = _FakeGLClient(
            {
                "projects/42": {"merge_method": "ff"},
                "projects/42/members/all": [{"id": 2, "username": "lead", "access_level": 40}],
                "projects/42/merge_requests?state=opened&order_by=created_at&sort=asc": [mr_conflict],
                "projects/42/merge_requests/6/diffs": [{"new_path": "src/conflict.py"}],
                "projects/42/merge_requests/6/notes": [],
            }
        )
        merge_queue.process_gitlab_queue(cfg_t2, client=client_up, accept_upvotes=True, auto_tier1=False, dry_run=False)
        note_posts = [b for m, p, b in client_up.calls if m == "POST" and p.endswith("/6/notes")]
        self.assertEqual(len(note_posts), 1)
        self.assertIn("<!-- custom-mq-status -->", note_posts[0]["body"])

        # Bounded watch_merge_queue executes radar + fix_dispatcher_fn once and exits cleanly.
        dispatched: list[tuple[int, str]] = []
        with (
            mock.patch.object(merge_queue, "process_gitlab_queue", return_value={"queue_length": 0, "action": "idle"}),
            mock.patch.object(merge_queue, "run_health_radar_tick", return_value={"conflicts_flagged": [6], "fix_dispatches": [{"mr_iid": 6}]}) as m_rad,
        ):
            merge_queue.watch_merge_queue(
                self.cfg,
                poll_seconds=5,
                fix_dispatcher_fn=lambda iid, mode: dispatched.append((iid, mode)) or {"ok": True},
                max_iterations=1,
                env={"GITLAB_MQ_TOKEN": "tok"},
            )
        m_rad.assert_called_once()
        self.assertIsNotNone(m_rad.call_args.kwargs["fix_dispatcher_fn"])

    def test_mr_review_publish_inline_overlap_merge_and_feedback_markers(self):
        real_p1, checks = mr_review_publish.filter_truncated_p1_findings(
            [
                {"file": "src/ok.py", "line": 10, "issue": "real bug"},
                {"file": "src/missing.py", "line": 1, "issue": "maybe bug"},
                {"file": "src/ok.py", "line": 2, "issue": "diff truncated here"},
            ],
            {"src/ok.py"},
            True,
        )
        self.assertEqual(len(real_p1), 1)
        self.assertEqual(len(checks), 2)

        merged = mr_review_publish.merge_chunk_reviews(
            [
                {"status": "completed", "p1_findings": [{"file": "a.py", "line": 1, "issue": "dup"}], "spot_checks": ["s1"], "reverse_questions": ["q1"], "summary": "ok"},
                {"status": "completed", "p1_findings": [{"file": "a.py", "line": 1, "issue": "dup"}], "spot_checks": ["s1", "s2"], "reverse_questions": ["q2"]},
            ],
            reviewed_files=["a.py"],
            omitted_files=["z.py"],
            contracts=[("Guard", "check")],
            max_chunks=2,
        )
        self.assertEqual(len(merged["p1_findings"]), 1)
        self.assertIn("z.py", " ".join(merged["spot_checks"]))
        self.assertIn("Contracts: Guard", merged["coverage"])

        # GitLab inline P1 discussion: positional fails -> falls back to MR-level discussion; second run dedupes.
        posted: list[dict] = []
        existing_disc: list[dict] = []

        def _fake_gl_req(api, tok, path, *, method="GET", body=None, job_token="", timeout=25):
            if method == "GET":
                return {"diff_refs": {"base_sha": "a", "start_sha": "b", "head_sha": "c"}}
            if "position" in (body or {}):
                raise RuntimeError("400 out of hunk")
            posted.append(body)
            existing_disc.append({"notes": [{"body": body["body"]}]})
            return {"id": 1}

        with (
            mock.patch.object(mr_review_publish, "gitlab_request", side_effect=_fake_gl_req),
            mock.patch.object(mr_review_publish, "gitlab_get_paginated", side_effect=lambda *a, **kw: list(existing_disc)),
        ):
            cnt1 = mr_review_publish.post_gitlab_inline_p1_discussions(
                self.cfg, 12, [{"file": "src/a.py", "line": 5, "issue": "boom", "fix": "guard"}], env={"GITLAB_TOKEN": "tok"}
            )
            cnt2 = mr_review_publish.post_gitlab_inline_p1_discussions(
                self.cfg, 12, [{"file": "src/a.py", "line": 5, "issue": "boom", "fix": "guard"}], env={"GITLAB_TOKEN": "tok"}
            )
        self.assertEqual((cnt1, cnt2), (1, 0))
        self.assertIn("<!-- custom-ai-inline:src/a.py:5 -->", posted[0]["body"])

        # Overlap detector skips stacked parent/child branch.
        def _fake_pag(api, tok, path, **kw):
            if "state=opened" in path:
                return [
                    {"iid": 12, "source_branch": "feat/b", "target_branch": "main"},
                    {"iid": 11, "source_branch": "feat/parent", "target_branch": "main"},
                    {"iid": 13, "source_branch": "feat/sibling", "target_branch": "main", "web_url": "https://gl/13"},
                ]
            if "/13/diffs" in path:
                return [{"new_path": "src/shared.py"}]
            return [{"new_path": "src/shared.py"}]

        with mock.patch.object(mr_review_publish, "gitlab_get_paginated", side_effect=_fake_pag):
            ovs = mr_review_publish.detect_active_mr_overlaps(
                "https://gitlab.example.local/api/v4", "42", 12, "tok", ["src/shared.py"], current_target_branch="feat/parent"
            )
        self.assertEqual(len(ovs), 1)
        self.assertIn("MR !13", ovs[0]["mr"])

        # Generalized feedback markers match custom `*-ai-inline` and `*-verdict:fp`.
        disc = {
            "notes": [
                {"body": "<!-- custom-ai-inline:src/a.py:3 --> P1", "resolved": True, "created_at": "2026-12-19T00:00:00Z"},
                {"body": "<!-- custom-verdict:fp --> not a bug"},
            ]
        }
        self.assertEqual(review_feedback.classify_inline_thread(disc)["verdict"], "fp")  # type: ignore[index]

    def test_review_fix_dispatch_gitlab_auto_conflict_routing_cb_and_note(self):
        mr_conflict = {
            "sha": "112233445566",
            "source_branch": "feat/human",
            "target_branch": "main",
            "labels": ["ai:fix-conflict", "bot:claude"],
            "has_conflicts": True,
        }
        env_gl = {
            "GITLAB_CI": "true",
            "GITLAB_API_URL": "https://gitlab.example.local/api/v4",
            "GITLAB_PROJECT_ID": "42",
            "GITLAB_TOKEN": "gl-tok",
            "MULTICA_URL": "https://mc.example.local",
            "MULTICA_WORKSPACE_ID": "ws-1",
            "MULTICA_TOKEN": "mc-tok",
        }
        gl_calls: list[tuple[str, str, dict | None]] = []
        mc_payloads: list[dict] = []

        def _fake_gl_req(api, tok, path, *, method="GET", body=None, job_token="", timeout=25):
            gl_calls.append((method, path, body))
            if method == "GET":
                return mr_conflict
            return {"id": 55}

        with (
            mock.patch.object(review_fix_dispatch, "gitlab_request", side_effect=_fake_gl_req),
            mock.patch.object(review_fix_dispatch, "gitlab_get_paginated", return_value=[]),
            mock.patch.object(review_fix_dispatch, "fetch_all_issues", return_value=[]),
            mock.patch.object(review_fix_dispatch, "find_sandbox_agent_id", return_value="agent-1"),
            mock.patch.object(review_fix_dispatch, "multica_request", side_effect=lambda u, t, w, m, p, b=None: mc_payloads.append(b) or {"id": "mc-1", "identifier": "DEMO-77"}),
        ):
            res = review_fix_dispatch.dispatch_fix_task(self.cfg, forge="gitlab", number=9, mode="auto", env=env_gl)
        self.assertTrue(res["ok"])
        self.assertEqual(res["agent"], "ai-claude-bot")
        self.assertEqual(res["identifier"], "DEMO-77")
        self.assertEqual(mc_payloads[0]["priority"], "urgent")
        self.assertIn("<!-- custom-fix-review:42:9:11223344:conflict -->", mc_payloads[0]["description"])
        self.assertIn("glab mr create", mc_payloads[0]["description"])
        self.assertIn("2,700", mc_payloads[0]["description"])
        self.assertTrue(any(m == "POST" and p.endswith("/9/notes") for m, p, _ in gl_calls))
        self.assertTrue(any(m == "PUT" and "ai:fixing" in str((b or {}).get("labels")) for m, p, b in gl_calls))

        # Circuit breaker posts GitLab rate-limit note.
        gl_calls.clear()
        now = dt.datetime.now(dt.timezone.utc)
        existing_cb = [
            {"description": "<!-- custom-fix-review:42:9:aaaa1111 -->", "created_at": now.isoformat()},
            {"description": "<!-- custom-fix-review:42:9:bbbb2222 -->", "created_at": now.isoformat()},
        ]
        with (
            mock.patch.object(review_fix_dispatch, "gitlab_request", side_effect=_fake_gl_req),
            mock.patch.object(review_fix_dispatch, "gitlab_get_paginated", return_value=[]),
            mock.patch.object(review_fix_dispatch, "fetch_all_issues", return_value=existing_cb),
        ):
            blocked = review_fix_dispatch.dispatch_fix_task(self.cfg, forge="gitlab", number=9, mode="auto", env=env_gl)
        self.assertFalse(blocked["ok"])
        self.assertEqual(blocked["action"], "blocked")
        self.assertTrue(any(m == "POST" and "熔断" in str((b or {}).get("body")) for m, _, b in gl_calls))

    def test_diagnose_auto_verdict_and_rebase_reuse_glob_emit(self):
        # Golden contract drift classification.
        diag = failure_diagnoser.classify_and_extract_job_failure("gates", "freeze_golden_contracts FAIL: route removed")
        self.assertEqual(diag["category"], "黄金契约漂移")

        # Upsert note branches: created -> unchanged -> updated -> noop_clean.
        notes_store: list[dict] = []

        def _fake_note_req(api, tok, path, *, method="GET", body=None, job_token="", timeout=25):
            if method == "POST":
                notes_store.append({"id": 7, "body": body["body"]})
                return {"id": 7}
            if method == "PUT":
                notes_store[0]["body"] = body["body"]
                return {"id": 7}
            return {}

        with (
            mock.patch.object(failure_diagnoser, "gitlab_get_paginated", side_effect=lambda *a, **kw: list(notes_store)),
            mock.patch.object(failure_diagnoser, "gitlab_request", side_effect=_fake_note_req),
        ):
            self.assertEqual(failure_diagnoser.upsert_gitlab_diagnostic_note("https://gl/api/v4", "42", 3, "tok", "<!-- m -->\npass", marker="<!-- m -->", only_if_exists=True), "noop_clean")
            self.assertEqual(failure_diagnoser.upsert_gitlab_diagnostic_note("https://gl/api/v4", "42", 3, "tok", "<!-- m -->\nfail", marker="<!-- m -->"), "created:7")
            self.assertEqual(failure_diagnoser.upsert_gitlab_diagnostic_note("https://gl/api/v4", "42", 3, "tok", "<!-- m -->\nfail", marker="<!-- m -->"), "unchanged")
            self.assertEqual(failure_diagnoser.upsert_gitlab_diagnostic_note("https://gl/api/v4", "42", 3, "tok", "<!-- m -->\npass", marker="<!-- m -->", only_if_exists=True), "updated:7")

        # fnmatch glob support in path_impacts_job + emit_job_verdict roundtrip.
        self.assertTrue(rebase_reuse.path_impacts_job("be", "requirements-dev.txt", {"be": ["requirements*.txt", "src/**/*.py"]}))
        self.assertTrue(rebase_reuse.path_impacts_job("be", "src/pkg/mod.py", {"be": ["requirements*.txt", "src/**/*.py"]}))
        self.assertFalse(rebase_reuse.path_impacts_job("be", "docs/readme.md", {"be": ["requirements*.txt", "src/**/*.py"]}))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _git(root, "init", "-b", "main")
            _git(root, "config", "user.email", "t@example.com")
            _git(root, "config", "user.name", "T")
            (root / "a.py").write_text("x = 1\n", encoding="utf-8")
            _git(root, "add", "-A")
            _git(root, "commit", "-m", "base")
            base_sha = _git(root, "rev-parse", "HEAD")
            (root / "a.py").write_text("x = 2\n", encoding="utf-8")
            _git(root, "commit", "-am", "change")
            verdict_out = root / "artifacts" / "v.json"
            emitted = rebase_reuse.emit_job_verdict(root, root / "missing.json", "unit-tests", verdict_out, base_ref=base_sha, project_id="42", mr_iid="3")
            self.assertTrue(emitted["emitted"])
            self.assertTrue(verdict_out.is_file())

    def test_northstar_gitlab_5kpi_offline_langfuse_and_entropy_gc_shrink(self):
        self.assertEqual(northstar.probe_langfuse_health(""), "not_configured")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _git(root, "init", "-b", "main")
            _git(root, "config", "user.email", "t@example.com")
            _git(root, "config", "user.name", "T")
            bdir = root / "tools" / "gates" / "baselines"
            bdir.mkdir(parents=True)
            bfile = bdir / "file-sizes-baseline.json"
            bfile.write_text(json.dumps({"files": {"a.py": 900, "b.py": 950}}), encoding="utf-8")
            _git(root, "add", "-A")
            _git(root, "commit", "-m", "base")
            base_sha = _git(root, "rev-parse", "HEAD")

            cfg = DevKitConfig(repo_root=root, max_gc_diff_lines=200, gitlab_api_url="https://gl/api/v4", gitlab_project_id="42")
            off = northstar.build_weekly_digest(cfg, forge="gitlab", offline=True)
            self.assertEqual(off["forge_status"], "offline-mode")
            self.assertEqual(off["langfuse_status"], "offline-skipped")
            self.assertEqual(off["baselines"]["oversized_files"], 2)

            now = dt.datetime.now(dt.timezone.utc)
            mrs = [
                {"iid": 1, "state": "merged", "created_at": (now - dt.timedelta(hours=4)).isoformat(), "merged_at": (now - dt.timedelta(hours=2)).isoformat()},
                {"iid": 2, "state": "opened", "created_at": (now - dt.timedelta(hours=6)).isoformat()},
            ]
            pipes = [
                {"id": 10, "sha": "s1", "status": "failed", "created_at": now.isoformat()},
                {"id": 11, "sha": "s1", "status": "success", "created_at": now.isoformat()},
                {"id": 12, "sha": "s2", "status": "success", "created_at": now.isoformat()},
            ]
            with (
                mock.patch.object(northstar, "gitlab_get_paginated", side_effect=[mrs, pipes]),
                mock.patch.object(northstar, "collect_ai_review_feedback", return_value={"adoption_rate_pct": 100.0, "fpr_pct": 0.0, "fpr_alert": False, "tp": 1, "fp": 0, "pending": 0, "fp_hotspots": [], "items": []}),
            ):
                live = northstar.build_weekly_digest(cfg, forge="gitlab", sync_telemetry=False, env={"GITLAB_TOKEN": "tok"})
            self.assertEqual(live["kpis"]["first_pass_ci_rate_pct"], 50.0)
            self.assertEqual(live["kpis"]["first_pass_sample_shas"], 2)
            self.assertEqual(live["kpis"]["mrs_in_window"], 2)
            self.assertEqual(live["kpis"]["merged_mrs"], 1)
            self.assertEqual(live["kpis"]["merge_rate_pct"], 50.0)
            self.assertEqual(live["kpis"]["median_review_wait_hours"], 4.0)
            md = northstar.render_weekly_markdown(live)
            self.assertIn("历史棘轮基线水位", md)

            # entropy_gc.verify_strict_shrink: fail when unchanged, pass when strictly shrunk.
            ok_no, _ = entropy_gc.verify_strict_shrink(cfg, base_ref=base_sha)
            self.assertFalse(ok_no)
            bfile.write_text(json.dumps({"files": {"a.py": 900}}), encoding="utf-8")
            _git(root, "commit", "-am", "shrink")
            ok_yes, rep = entropy_gc.verify_strict_shrink(cfg, base_ref=base_sha)
            self.assertTrue(ok_yes, rep)
            self.assertEqual(rep["deltas"][0]["delta"], -950)

    def test_cli_parser_dual_forge_flags(self):
        parser = build_parser()
        cases = [
            ["ci", "mr-review", "--forge", "gitlab", "--base", "origin/main", "--output", "out.json", "--no-inline", "--fail-on-p1", "--dry-run"],
            ["ci", "multica-notify", "--forge", "gitlab", "--status", "auto", "--work-item", "DEMO-9", "--mode", "comment", "--no-auto-mirror"],
            ["ci", "merge-queue", "--forge", "gitlab", "--api-url", "https://gl/api/v4", "--project-id", "42", "--interval", "15", "--queue-only", "--no-dispatch-fixes"],
            ["ci", "health-radar", "--forge", "gitlab", "--api-url", "https://gl/api/v4", "--project-id", "42", "--no-dispatch-fixes"],
            ["ci", "overlap-notify", "--forge", "gitlab", "--mr", "12", "--api-url", "https://gl/api/v4", "--project-id", "42"],
            ["ci", "rebase-reuse", "--forge", "gitlab", "--plan", "--mr", "12", "--emit-verdict", "unit-tests", "--output", "v.json"],
            ["ci", "diagnose", "--forge", "gitlab", "--mr", "12", "--run-id", "99", "--always-post"],
            ["ci", "fix-dispatch", "--forge", "gitlab", "--mr", "12", "--agent", "worker-a", "--mode", "auto"],
            ["ci", "entropy-gc", "--verify-shrink", "--base", "origin/main", "--output", "gc.json"],
            ["ci", "northstar", "--forge", "gitlab", "--offline", "--output-json", "n.json", "--output-md", "n.md", "--langfuse-url", "https://lf.example.local"],
        ]
        for argv in cases:
            ns = parser.parse_args(argv)
            self.assertTrue(callable(ns.func), argv)

    def test_pr19_regression_fixes_reachability_overlap_prefix_error_status_and_fake_gh(self):
        # 1. northstar reachability baseline reads unreachable_count instead of recursive sum.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bdir = root / "tools" / "gates" / "baselines"
            bdir.mkdir(parents=True)
            (bdir / "reachability-baseline.json").write_text(
                json.dumps(
                    {
                        "entrypoints": ["a", "b"],
                        "static_reachable_count": 500,
                        "combined_reachable_count": 520,
                        "unreachable_count": 75,
                        "static_reachable": ["x"] * 500,
                        "dynamic_only_reachable": ["y"] * 20,
                        "unreachable": ["z"] * 75,
                    }
                ),
                encoding="utf-8",
            )
            cfg = DevKitConfig(repo_root=root)
            snap = northstar._baseline_snapshot(cfg)
            self.assertEqual(snap["reachability"], 75)

        # 2. overlap_notifier forwards cfg.overlap_note_prefix to both GitHub and GitLab markers.
        class _FakeGHNoReq:
            def __init__(self):
                self.labels_calls: list[tuple[str, str]] = []
                self.comments: list[tuple[str, str]] = []

            def set_pr_labels(self, number, *, current_labels=None, add="", remove=""):
                self.labels_calls.append((add, remove))
                return True

            def upsert_pr_comment(self, number, marker, body):
                self.comments.append((marker, body))
                return "created"

            def get_pull_request(self, number):
                return {"labels": [{"name": "tier:2"}]}

            def list_review_threads(self, number):
                return []

        gh_fake = _FakeGHNoReq()
        overlap_notifier.notify_bidirectional_overlaps_github(
            gh_fake,  # type: ignore[arg-type]
            10,
            [{"iid": 11, "files": ["a.py"]}],
            note_prefix="custom-overlap",
        )
        self.assertEqual(gh_fake.comments[0][0], "<!-- custom-overlap:10 -->")
        self.assertIn("<!-- custom-overlap:10 -->", gh_fake.comments[0][1])

        with (
            mock.patch.object(overlap_notifier, "gitlab_get_paginated", return_value=[]),
            mock.patch.object(overlap_notifier, "gitlab_request", return_value={"id": 1}) as m_gl,
        ):
            overlap_notifier._upsert_gitlab_sibling_note(
                "https://gl/api/v4", "42", 11, "tok",
                current_iid=10, current_url="", current_branch="feat/a",
                shared_files=["a.py"], default_branch="main", note_prefix="custom-overlap",
            )
        self.assertIn("<!-- custom-overlap:10 -->", m_gl.call_args.kwargs["body"]["body"])

        # 3. merge_chunk_reviews returns "error" when all chunks fail, "partial_llm_error" on mixed.
        all_err = mr_review_publish.merge_chunk_reviews(
            [{"status": "error", "error": "boom"}],
            reviewed_files=[],
            omitted_files=[],
        )
        self.assertEqual(all_err["status"], "error")
        mixed = mr_review_publish.merge_chunk_reviews(
            [{"status": "completed", "p1_findings": []}, {"status": "error", "error": "timeout"}],
            reviewed_files=["a.py"],
            omitted_files=[],
        )
        self.assertEqual(mixed["status"], "partial_llm_error")

        # 4. sync_github_pr_review_labels falls back to set_pr_labels when client lacks .req() (upgrade only, never downgrade).
        res_lbl = mr_review_publish.sync_github_pr_review_labels(
            gh_fake,  # type: ignore[arg-type]
            10,
            "Tier-3",
            [{"file": "a.py", "line": 1, "issue": "bug"}],
            "completed",
        )
        self.assertTrue(res_lbl["updated"])
        self.assertIn(("", "tier:2"), gh_fake.labels_calls)
        self.assertIn(("tier:3", ""), gh_fake.labels_calls)
        self.assertIn(("ai:fix-review", ""), gh_fake.labels_calls)


if __name__ == "__main__":
    unittest.main()
