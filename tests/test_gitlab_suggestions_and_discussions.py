"""Tests for native GitLab Code Suggestions, blocking_discussions_resolved gating & gitlab-mr-delivery skill."""
from __future__ import annotations

from pathlib import Path
import unittest
from unittest import mock

from ai_devkit.ci import gitlab_suggestions, merge_queue, mq_policy, mr_review_llm, mr_review_publish
from ai_devkit.config import DevKitConfig

REPO_ROOT = Path(__file__).resolve().parents[1]


class GitLabSuggestionsTests(unittest.TestCase):
    def test_extract_and_render_localized_suggestion_with_offsets_and_fence_safety(self) -> None:
        spec = gitlab_suggestions.extract_suggestion_spec(
            {
                "file": "src/auth.py",
                "line": 12,
                "issue": "Use constant-time comparison",
                "fix": "Use hmac.compare_digest",
                "suggestion": "    return hmac.compare_digest(expected, actual)",
                "suggestion_lines_above": 1,
                "suggestion_lines_below": 2,
            }
        )
        self.assertEqual(
            spec,
            {
                "code": "    return hmac.compare_digest(expected, actual)",
                "lines_above": 1,
                "lines_below": 2,
            },
        )
        block = gitlab_suggestions.render_gitlab_suggestion_block(
            spec["code"], lines_above=spec["lines_above"], lines_below=spec["lines_below"]
        )
        self.assertEqual(
            block,
            "```suggestion:-1+2\n    return hmac.compare_digest(expected, actual)\n```",
        )

        # Embedded backticks dynamically widen fence length to prevent fence breakout.
        tick_block = gitlab_suggestions.render_gitlab_suggestion_block('doc = """```yaml\nx: 1\n```"""')
        self.assertTrue(tick_block.startswith("````suggestion:-0+0\n"))
        self.assertTrue(tick_block.endswith("\n````"))

        # Extracts fenced suggestion embedded inside `fix` field.
        from_fix = gitlab_suggestions.extract_suggestion_spec(
            {"fix": "Replace line:\n```suggestion:-0+1\nx = 1\ny = 2\n```"}
        )
        self.assertEqual(from_fix, {"code": "x = 1\ny = 2", "lines_above": 0, "lines_below": 1})

        # Rejects multi-file diffs, negative offsets, and oversized replacements.
        self.assertIsNone(gitlab_suggestions.extract_suggestion_spec({"suggestion": "diff --git a/x b/x\n-1\n+2"}))
        self.assertIsNone(gitlab_suggestions.extract_suggestion_spec({"suggestion": "x = 1", "suggestion_lines_above": -1}))
        self.assertIsNone(gitlab_suggestions.extract_suggestion_spec({"suggestion": "\n".join(f"x={i}" for i in range(40))}))

    def test_post_gitlab_inline_p1_emits_suggestion_on_position_and_omits_on_fallback(self) -> None:
        cfg = DevKitConfig(repo_root=REPO_ROOT, gitlab_api_url="https://gl.example/api/v4", gitlab_project_id="77")
        posted_bodies: list[dict] = []

        def fake_req(api, tok, path, method="GET", body=None, **_kw):
            if method == "GET" and path == "projects/77/merge_requests/12":
                return {"diff_refs": {"base_sha": "aaa", "start_sha": "bbb", "head_sha": "ccc"}}
            if method == "POST" and path == "projects/77/merge_requests/12/discussions":
                posted_bodies.append(body)
                if body.get("position", {}).get("new_path") == "fallback.py":
                    raise RuntimeError("line not in diff")
                return {"id": "d-1"}
            return {}

        findings = [
            {
                "file": "app/service.py",
                "line": 42,
                "issue": "Nil dereference",
                "fix": "Guard None before dereference",
                "suggestion": "if user is not None:\n    return user.id",
            },
            {
                "file": "fallback.py",
                "line": 9,
                "issue": "Out-of-diff issue",
                "fix": "Check bounds",
                "suggestion": "val = min(val, 10)",
            },
        ]
        with (
            mock.patch.object(mr_review_publish, "gitlab_request", side_effect=fake_req),
            mock.patch.object(mr_review_publish, "gitlab_get_paginated", return_value=[]),
        ):
            count = mr_review_publish.post_gitlab_inline_p1_discussions(
                cfg, 12, findings, env={"GITLAB_TOKEN": "glpat-unit"}
            )

        self.assertEqual(count, 2)
        self.assertIn("```suggestion:-0+0\nif user is not None:\n    return user.id\n```", posted_bodies[0]["body"])
        self.assertIn("position", posted_bodies[0])
        # Failed positioned call retried as MR-level note without non-applicable suggestion fence.
        self.assertNotIn("position", posted_bodies[2])
        self.assertNotIn("```suggestion", posted_bodies[2]["body"])

        # Opt-out via env suppresses suggestion blocks cleanly (Expand-Contract).
        self.assertFalse(gitlab_suggestions.is_gitlab_suggestions_enabled(cfg, env={"AI_DEVKIT_GITLAB_SUGGESTIONS": "0"}))
        self.assertTrue(gitlab_suggestions.is_gitlab_suggestions_enabled(cfg, env={}))

    def test_normalize_p1_finding_preserves_suggestion_fields(self) -> None:
        norm = mr_review_llm._normalize_p1_finding(
            {
                "file": "a.py",
                "line": 5,
                "title": "Bug",
                "reason": "Wrong op",
                "fix": "Use ==",
                "suggested_code": "if a == b:",
                "suggestion_lines_above": "1",
            }
        )
        self.assertEqual(norm["suggestion"], "if a == b:")
        self.assertEqual(norm["suggestion_lines_above"], 1)


class BlockingDiscussionsResolvedTests(unittest.TestCase):
    def setUp(self) -> None:
        self.cfg = DevKitConfig(repo_root=REPO_ROOT, project_name="demo", default_branch="main")
        self.base_mr = {
            "iid": 5,
            "sha": "abc12345",
            "title": "fix: demo",
            "draft": False,
            "labels": ["mq:ready"],
            "upvotes": 1,
            "has_conflicts": False,
            "rebase_in_progress": False,
            "diverged_commits_count": 0,
            "head_pipeline": {"id": 99, "status": "success"},
            "author": {"id": 1, "username": "dev1"},
        }

    def test_blocking_discussions_default_strict_and_expand_contract_opt_out(self) -> None:
        mr_blocked = {**self.base_mr, "blocking_discussions_resolved": False}
        dec_block, reason = mq_policy.evaluate_mr_candidate(self.cfg, mr_blocked, changed_files=["docs/a.md"])
        self.assertEqual(dec_block, "dequeue")
        self.assertIn("blocking_discussions_resolved=false", reason)

        # Expand-Contract opt-out allows legacy transition when explicitly disabled.
        dec_optout, _ = mq_policy.evaluate_mr_candidate(
            self.cfg, mr_blocked, changed_files=["docs/a.md"], require_blocking_discussions_resolved=False
        )
        self.assertEqual(dec_optout, "merge")

        # Unknown status fails closed when strict_discussions_unknown=True and no discussions fetched.
        dec_unk, unk_reason = mq_policy.evaluate_mr_candidate(
            self.cfg,
            dict(self.base_mr),
            changed_files=["docs/a.md"],
            strict_discussions_unknown=True,
        )
        self.assertEqual(dec_unk, "dequeue")
        self.assertIn("unknown", unk_reason)

        # Unresolved resolvable threads count blocks merge even if blocking_discussions_resolved is True.
        discussions = [
            {"notes": [{"resolvable": True, "resolved": True}]},
            {"notes": [{"resolvable": True, "resolved": False}]},
            {"notes": [{"resolvable": False, "resolved": False}]},
        ]
        self.assertEqual(mq_policy.count_unresolved_resolvable_discussions(discussions), 1)
        ok, msg = mq_policy.check_blocking_discussions_resolved(
            {**self.base_mr, "blocking_discussions_resolved": True}, discussions=discussions
        )
        self.assertFalse(ok)
        self.assertIn("1 unresolved", msg)

        # Env toggle check
        self.assertFalse(
            mq_policy.is_blocking_discussions_check_enabled(self.cfg, env={"MQ_REQUIRE_BLOCKING_DISCUSSIONS_RESOLVED": "0"})
        )
        self.assertTrue(mq_policy.is_blocking_discussions_check_enabled(self.cfg, env={}))

    def test_process_gitlab_queue_fetches_discussions_when_flag_absent(self) -> None:
        fake_client = mock.MagicMock()

        def fake_req(method, path, body=None):
            if path.startswith("projects/42/pipelines?ref="):
                return [{"id": 1, "status": "success"}]
            if path.startswith("projects/42/members/all"):
                return [{"id": 1, "username": "dev1", "access_level": 40, "bot": False}]
            if path == "projects/42":
                return {"merge_method": "ff"}
            if path.startswith("projects/42/merge_requests?state=opened"):
                return [dict(self.base_mr)]
            if path.startswith("projects/42/merge_requests/5/diffs"):
                return [{"new_path": "docs/guide.md", "old_path": "docs/guide.md"}]
            if path.startswith("projects/42/merge_requests/5?include_diverged"):
                return dict(self.base_mr)  # blocking_discussions_resolved intentionally omitted
            if path.startswith("projects/42/merge_requests/5/discussions"):
                return [{"notes": [{"resolvable": True, "resolved": False}]}]
            return []

        fake_client.req.side_effect = fake_req
        res = merge_queue.process_gitlab_queue(
            self.cfg,
            client=fake_client,
            project_id="42",
            api_url="https://gl.example/api/v4",
            dry_run=True,
            env={},
        )
        self.assertEqual(res["decision"], "dequeue")
        self.assertIn("unresolved resolvable discussion", res["reason"])

        # Same MR passes dry-run when Expand-Contract opt-out is set.
        res_optout = merge_queue.process_gitlab_queue(
            self.cfg,
            client=fake_client,
            project_id="42",
            api_url="https://gl.example/api/v4",
            require_blocking_discussions_resolved=False,
            dry_run=True,
            env={},
        )
        self.assertEqual(res_optout["decision"], "merge")

    def test_gitlab_mr_delivery_skill_documents_gl197_mcp_tools(self) -> None:
        skill = (REPO_ROOT / "ai_devkit" / "templates" / "skills" / "gitlab-mr-delivery" / "SKILL.md").read_text(
            encoding="utf-8"
        )
        for needle in (
            "/api/v4/mcp",
            "validate_ci_file",
            "apply_suggestion",
            "save_merge_request_review",
            "Work Items",
            "blocking_discussions_resolved",
            "```suggestion",
        ):
            self.assertIn(needle, skill)


if __name__ == "__main__":
    unittest.main()
