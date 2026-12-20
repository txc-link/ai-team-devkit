"""Tests for Wave 3: ETag 304, rate-limit backoff, Bot routing/escalation, watchdog & Anti-HoL MQ."""
from __future__ import annotations

import datetime as dt
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import urllib.error

from ai_devkit.ci.github_merge_queue import (
    AI_CONFLICT_LABEL,
    FIXING_LABEL,
    FIX_FAILED_LABEL,
    FIX_REVIEW_LABEL,
    WATCHDOG_MARKER_PREFIX,
    check_fixing_watchdog,
    process_github_queue,
    run_github_health_radar,
)
from ai_devkit.ci.review_fix_dispatch import (
    build_fix_task_description,
    dispatch_fix_task,
    extract_previous_dispatch_agents,
    resolve_bot_agent,
)
from ai_devkit.config import DevKitConfig, load_config
from ai_devkit.forge.github import GitHubClient


class _FakeResp:
    def __init__(self, body: bytes, headers: dict[str, str] | None = None):
        self._body = body
        self.headers = headers or {}

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False


def _http_err(code: int, headers: dict[str, str] | None = None, msg: str = "err") -> urllib.error.HTTPError:
    return urllib.error.HTTPError("https://api.github.com/x", code, msg, headers or {}, io.BytesIO(msg.encode()))


class TestGitHubClientETagAndBackoff(unittest.TestCase):
    def test_etag_304_uses_cache_and_persists_to_disk(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cache = Path(td) / "etag.json"
            gh = GitHubClient("org/repo", "tok", etag_cache_path=cache)
            calls: list[dict[str, str]] = []

            def _open(req, timeout=25):
                calls.append(dict(req.header_items()))
                if len(calls) == 1:
                    return _FakeResp(json.dumps([{"number": 7}]).encode(), {"ETag": '"v1"', "X-RateLimit-Remaining": "4999"})
                raise _http_err(304)

            with patch.object(gh._opener, "open", side_effect=_open):
                d1, mod1 = gh.list_pull_requests_conditional(state="open")
                d2, mod2 = gh.list_pull_requests_conditional(state="open")
            self.assertEqual((d1, mod1), ([{"number": 7}], False))
            self.assertEqual((d2, mod2), ([{"number": 7}], True))
            self.assertEqual(calls[1].get("If-none-match"), '"v1"')
            self.assertEqual(gh.last_rate_limit["remaining"], 4999)

            gh2 = GitHubClient("org/repo", "tok", etag_cache_path=cache)
            with patch.object(gh2._opener, "open", side_effect=_http_err(304)):
                d3, mod3 = gh2.list_pull_requests_conditional(state="open")
            self.assertEqual((d3, mod3), ([{"number": 7}], True))

    def test_rate_limit_backoff_retries_429_and_403_but_not_422(self) -> None:
        sleeps: list[float] = []
        gh = GitHubClient("org/repo", "tok", sleep_fn=sleeps.append, max_backoff_s=10.0)
        seq = [
            _http_err(429, {"Retry-After": "3"}),
            _http_err(403, {"X-RateLimit-Remaining": "0", "Retry-After": "2"}),
            _FakeResp(b'{"ok": true}'),
        ]
        with patch.object(gh._opener, "open", side_effect=seq):
            self.assertEqual(gh.req("GET", "repos/org/repo"), {"ok": True})
        self.assertEqual(sleeps, [3.0, 2.0])

        sleeps.clear()
        with patch.object(gh._opener, "open", side_effect=_http_err(422, msg="conflict")):
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                gh.req("PUT", "repos/org/repo/pulls/1/merge", {})
        self.assertEqual(ctx.exception.code, 422)
        self.assertEqual(sleeps, [])


class TestRoutingAndEscalation(unittest.TestCase):
    def test_declarative_rules_label_precedence_and_round2_escalation(self) -> None:
        rules = [
            {"paths": ["docs/"], "agent": "uni-ai-pi-bot"},
            {"tier": "Tier-3", "agent": "uni-ai-claude-bot"},
            {"mode": "conflict", "agent": "uni-ai-codex-worker"},
        ]
        # Label overrides declarative rules
        self.assertEqual(
            resolve_bot_agent(["bot:pi"], "default", changed_files=["migrations/001.sql"], tier="Tier-3", routing_rules=rules),
            "uni-ai-pi-bot",
        )
        # Path rule
        self.assertEqual(resolve_bot_agent([], "default", changed_files=["docs/a.md"], tier="Tier-1", routing_rules=rules), "uni-ai-pi-bot")
        # Tier rule
        self.assertEqual(resolve_bot_agent([], "default", changed_files=["a.py"], tier="Tier-3", routing_rules=rules), "uni-ai-claude-bot")
        # Round 2 cross-bot escalation skips prior agent
        esc = resolve_bot_agent(
            [], "default", changed_files=["a.py"], tier="Tier-3", routing_rules=rules,
            previous_agents=["uni-ai-claude-bot"], escalation_order=("uni-ai-codex-worker", "uni-ai-claude-bot", "uni-ai-pi-bot"),
        )
        self.assertEqual(esc, "uni-ai-codex-worker")

        now = dt.datetime.now(dt.timezone.utc)
        desc = build_fix_task_description(
            marker="<!-- ai-devkit-fix-review:org/repo:11:deadbeef -->",
            ref_label="PR #11", source_branch="ai/feat", target_branch="main", mode="review",
            unresolved=[], cockpit_p1s=[], agent_name="uni-ai-claude-bot", round_num=2, escalated_from="uni-ai-codex-worker",
        )
        self.assertIn("<!-- ai-devkit-fix-agent:uni-ai-claude-bot -->", desc)
        prev = extract_previous_dispatch_agents(
            [
                {"description": desc, "created_at": now.isoformat(), "status": "todo"},
                {"description": desc.replace("uni-ai-claude-bot", "evil-bot"), "created_at": now.isoformat(), "status": "todo"},
                {"description": desc.replace("uni-ai-claude-bot", "uni-ai-pi-bot"), "created_at": now.isoformat(), "status": "cancelled"},
            ],
            "org/repo", 11, allowed_agents={"uni-ai-claude-bot", "uni-ai-pi-bot"}, now=now,
        )
        self.assertEqual(prev, ["uni-ai-claude-bot"])

    def test_dispatch_round2_escalation_after_timeout_updates_title_and_marker(self) -> None:
        stale_ts = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=45)).isoformat()
        fresh_ts = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=5)).isoformat()
        prior_desc = "<!-- ai-devkit-fix-review:org/repo:7:aaaa1111 -->\n<!-- ai-devkit-fix-agent:uni-ai-codex-worker -->"
        created_payloads: list[dict] = []

        class _GH:
            def __init__(self, *_a, **_kw):
                pass
            def get_pull_request(self, _n):
                return {"number": 7, "head": {"sha": "aaaa1111bbbb", "ref": "ai/feat"}, "base": {"ref": "main"}, "labels": [{"name": "ai:fix-review"}]}
            def list_pr_files(self, _n):
                return ["src/app.py"]
            def list_review_threads(self, _n):
                return [{"id": "t1", "isResolved": False, "path": "src/app.py", "line": 1, "comments": {"nodes": [{"databaseId": 9, "body": "fix"}]}}]
            def list_issue_comments(self, _n):
                return []
            def upsert_pr_comment(self, *_a, **_kw):
                return "ok"
            def set_pr_labels(self, *_a, **_kw):
                return True

        cfg = DevKitConfig(repo_root=Path("."), review_fix_agent="uni-ai-codex-worker", fixing_timeout_minutes=30)
        with (
            patch.object(DevKitConfig, "resolve_github_auth", return_value=("https://api.github.com", "org/repo", "tok")),
            patch.object(DevKitConfig, "resolve_multica_auth", return_value=("http://mc", "ws", "tok")),
            patch("ai_devkit.ci.review_fix_dispatch.GitHubClient", _GH),
            patch("ai_devkit.ci.review_fix_dispatch.find_sandbox_agent_id", return_value="agent-id"),
            patch("ai_devkit.ci.review_fix_dispatch.multica_request", side_effect=lambda *a: created_payloads.append(a[5]) or {"identifier": "UNIA-99"}),
        ):
            # Fresh card dedups
            with patch("ai_devkit.ci.review_fix_dispatch.fetch_all_issues", return_value=[{"status": "in_progress", "created_at": fresh_ts, "description": prior_desc}]):
                r_dedup = dispatch_fix_task(cfg, forge="github", number=7, mode="review")
            self.assertEqual(r_dedup["action"], "dedup_existing_multica_card")
            # Stale card escalates to Round 2 with updated title/marker
            with patch("ai_devkit.ci.review_fix_dispatch.fetch_all_issues", return_value=[{"status": "in_progress", "created_at": stale_ts, "description": prior_desc}]):
                r_esc = dispatch_fix_task(cfg, forge="github", number=7, mode="review")
        self.assertEqual(r_esc["agent"], "uni-ai-claude-bot")
        self.assertIn("[Fix-review R2]", created_payloads[0]["title"])
        self.assertIn(":r2 -->", created_payloads[0]["description"])

    def test_config_loads_routing_and_watchdog_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / ".ai-devkit.yml").write_text(
                "review:\n  fixing_timeout_minutes: 45\n  bot_escalation_order: [bot-a, bot-b]\n"
                "  bot_routing_rules:\n    - paths: [src/]\n      agent: bot-a\n",
                encoding="utf-8",
            )
            cfg = load_config(root)
            self.assertEqual(cfg.fixing_timeout_minutes, 45)
            self.assertEqual(cfg.review_bot_escalation_order, ("bot-a", "bot-b"))
            self.assertEqual(cfg.review_bot_routing_rules, [{"paths": ["src/"], "agent": "bot-a"}])


class _FakeMQClient:
    def __init__(self, prs: dict[int, dict], files: dict[int, list[str]], checks: dict[str, str], merge_errors: dict[int, int] | None = None):
        self.prs = prs
        self.files = files
        self.checks = checks
        self.merge_errors = merge_errors or {}
        self.events: dict[int, list[dict]] = {}
        self.comments: dict[int, list[dict]] = {}
        self.label_calls: list[tuple[int, str, str]] = []
        self.merged: list[int] = []
        self.deleted_branches: list[str] = []

    def list_pull_requests(self, **_) -> list[dict]:
        return list(self.prs.values())

    def list_pull_requests_conditional(self, **_) -> tuple[list[dict], bool]:
        return [], True

    def get_pull_request(self, num: int) -> dict:
        return self.prs[int(num)]

    def list_pr_files(self, num: int) -> list[str]:
        return self.files[int(num)]

    def list_review_threads(self, num: int) -> list[dict]:
        return []

    def get_commit_check_status(self, sha: str, **_) -> dict:
        return {"id": sha[:8], "status": self.checks[sha], "sha": sha}

    def list_issue_events(self, num: int) -> list[dict]:
        return self.events.get(int(num), [])

    def list_issue_comments(self, num: int) -> list[dict]:
        return self.comments.get(int(num), [])

    def list_pr_reviews(self, num: int) -> list[dict]:
        return []

    def list_pr_reactions(self, num: int) -> list[dict]:
        return []

    def compare_commits(self, base: str, head: str) -> dict:
        return {"behind_by": 0}

    def get_collaborator_role(self, login: str, user_obj=None) -> dict:
        return {"username": login, "access_level": 40, "bot": False}

    def set_pr_labels(self, num: int, *, current_labels=None, add: str = "", remove: str = "") -> bool:
        self.label_calls.append((int(num), add, remove))
        return True

    def upsert_pr_comment(self, num: int, marker: str, body: str) -> str:
        self.comments.setdefault(int(num), []).append({"body": body})
        return "created:1"

    def merge_pr(self, num: int, sha: str, method: str = "rebase") -> dict:
        if int(num) in self.merge_errors:
            raise _http_err(self.merge_errors[int(num)], msg="merge conflict")
        self.merged.append(int(num))
        return {"merged": True}

    def delete_branch(self, branch: str) -> bool:
        self.deleted_branches.append(branch)
        return True


def _mk_pr(num: int, sha: str, labels: list[str], *, state: str = "clean") -> dict:
    return {
        "number": num, "title": f"PR {num}", "state": "open", "draft": False,
        "head": {"ref": f"feat/p{num}", "sha": sha}, "base": {"ref": "main", "sha": "base0000"},
        "user": {"id": 1, "login": "dev", "type": "User"},
        "labels": [{"name": lb} for lb in labels],
        "mergeable": True, "mergeable_state": state,
    }


class TestWatchdogAndAntiHoLMQ(unittest.TestCase):
    def test_fixing_watchdog_branches(self) -> None:
        cfg = DevKitConfig(repo_root=Path("."), fixing_timeout_minutes=30)
        now = dt.datetime(2026, 12, 20, 4, 0, tzinfo=dt.timezone.utc)
        pr = {"number": 5, "sha": "aaaa1111bbbb", "labels": [FIXING_LABEL], "has_conflicts": False}
        cli = _FakeMQClient({}, {}, {})

        # <30m => noop
        cli.events[5] = [{"event": "labeled", "label": {"name": FIXING_LABEL}, "created_at": (now - dt.timedelta(minutes=10)).isoformat()}]
        self.assertIsNone(check_fixing_watchdog(cfg, cli, pr, now=now))

        # >=30m unchanged SHA in dry_run does NOT mutate pr['labels']
        cli.events[5] = [{"event": "labeled", "label": {"name": FIXING_LABEL}, "created_at": (now - dt.timedelta(minutes=35)).isoformat()}]
        r_dry = check_fixing_watchdog(cfg, cli, pr, dry_run=True, now=now)
        self.assertEqual(r_dry["action"], "requeued_round2")
        self.assertEqual(pr["labels"], [FIXING_LABEL])

        # >=30m unchanged SHA => requeued_round2 and syncs pr['labels'] in place
        r1 = check_fixing_watchdog(cfg, cli, pr, now=now)
        self.assertEqual(r1["action"], "requeued_round2")
        self.assertEqual(cli.label_calls[-1], (5, FIX_REVIEW_LABEL, FIXING_LABEL))
        self.assertEqual(pr["labels"], [FIX_REVIEW_LABEL])
        pr["labels"] = [FIXING_LABEL]

        # 2nd timeout on same SHA => escalated_fix_failed
        cli.comments[5] = [{"body": f"<!-- {WATCHDOG_MARKER_PREFIX}:5:aaaa1111 -->"}]
        r2 = check_fixing_watchdog(cfg, cli, pr, now=now)
        self.assertEqual(r2["action"], "escalated_fix_failed")
        self.assertEqual(cli.label_calls[-1], (5, FIX_FAILED_LABEL, FIXING_LABEL))

        # Pushed new SHA => cleared_after_push
        pr["labels"] = [FIXING_LABEL]
        cli.comments[5] = [{"body": "<!-- ai-devkit-fix-dispatch:5:00001111 -->"}]
        r3 = check_fixing_watchdog(cfg, cli, pr, now=now)
        self.assertEqual(r3["action"], "cleared_after_push")
        self.assertEqual(cli.label_calls[-1], (5, "", FIXING_LABEL))

    def test_anti_hol_422_conflict_skips_and_merges_next_pr(self) -> None:
        cfg = DevKitConfig(repo_root=Path("."))
        cli = _FakeMQClient(
            prs={1: _mk_pr(1, "s1", ["mq:ready"]), 2: _mk_pr(2, "s2", ["mq:ready"])},
            files={1: ["src/a.py"], 2: ["src/b.py"]},
            checks={"s1": "success", "s2": "success"},
            merge_errors={1: 422},
        )
        ev = [{"event": "labeled", "label": {"name": "mq:ready"}, "actor": {"id": 1, "login": "dev", "type": "User"}}]
        cli.events = {1: ev, 2: ev}
        res = process_github_queue(cfg, cli, auto_tier1=False)
        self.assertEqual(cli.merged, [2])
        self.assertEqual(res["head_pr_number"], 2)
        self.assertEqual(res["skipped_conflicts"][0]["pr"], 1)
        self.assertIn((1, AI_CONFLICT_LABEL, "mq:ready"), cli.label_calls)

    def test_disjoint_files_fast_lane_bypasses_waiting_head(self) -> None:
        cfg = DevKitConfig(repo_root=Path("."))
        cli = _FakeMQClient(
            prs={
                1: _mk_pr(1, "s1", ["mq:ready"]),
                2: _mk_pr(2, "s2", ["mq:ready"]),
                3: _mk_pr(3, "s3", ["mq:ready"]),
            },
            files={1: ["src/shared.py"], 2: ["src/shared.py"], 3: ["src/independent.py"]},
            checks={"s1": "running", "s2": "success", "s3": "success"},
        )
        ev = [{"event": "labeled", "label": {"name": "mq:ready"}, "actor": {"id": 1, "login": "dev", "type": "User"}}]
        cli.events = {1: ev, 2: ev, 3: ev}
        res = process_github_queue(cfg, cli, auto_tier1=False)
        self.assertEqual(cli.merged, [3])
        self.assertTrue(res["fast_lane"])
        self.assertEqual(res["bypassed_prs"], [1, 2])

    def test_radar_etag_304_short_circuits(self) -> None:
        cfg = DevKitConfig(repo_root=Path("."))
        res = run_github_health_radar(cfg, _FakeMQClient({}, {}, {}), use_etag=True)
        self.assertFalse(res["scanned"])
        self.assertTrue(res["not_modified"])


if __name__ == "__main__":
    unittest.main()
