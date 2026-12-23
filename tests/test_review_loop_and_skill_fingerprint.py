"""Tests for Issue #35 PR 1: heterogeneous review_loop & skill fingerprint upsert."""
from __future__ import annotations

import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock
import urllib.error

from ai_devkit import onboard
from ai_devkit.config import load_config
from ai_devkit.orchestration import (
    BotEntry,
    DispatchResult,
    PrReviewContext,
    dispatch_review_loop_step,
    plan_review_action,
    sanitize_steering_note,
    select_heterogeneous_reviewer,
)


class _Resp:
    def __init__(self, body: bytes = b"{}") -> None:
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> "_Resp":
        return self

    def __exit__(self, *_: object) -> None:
        return None


class ReviewLoopAndSkillFingerprintTests(unittest.TestCase):
    def setUp(self) -> None:
        self.bots = (
            BotEntry("ds-rev", "deepseek-v4-pro", role="reviewer"),
            BotEntry("mm-rev", "minimax-m4", role="reviewer"),
            BotEntry("glm-fix", "glm-5.3-flash", role="fixer"),
            BotEntry("ds-fix", "deepseek-flash", role="fixer"),
        )

    def test_selects_strictly_heterogeneous_reviewer_and_rejects_same_vendor(self) -> None:
        picked = select_heterogeneous_reviewer("deepseek-flash", self.bots, role="reviewer")
        self.assertIsNotNone(picked)
        self.assertEqual(picked.name, "mm-rev")
        same_only = (BotEntry("ds-rev", "deepseek-chat", role="reviewer"),)
        self.assertIsNone(select_heterogeneous_reviewer("deepseek-v4-pro", same_only, role="reviewer"))

    def test_round_budget_tier3_escalation_and_sha_invalidation(self) -> None:
        ctx_new_sha = PrReviewContext("acme/demo", 12, "new123456789", "ai/feat", "deepseek-flash", ci_green=True)
        plan = plan_review_action(ctx_new_sha, bots=self.bots, active_review_sha="old000000000")
        self.assertEqual(plan["action"], "dispatch_review")
        self.assertEqual(plan["invalidated_sha"], "old000000000")
        self.assertEqual(plan["agent"], "mm-rev")

        ctx_cap = PrReviewContext("acme/demo", 12, "abc123456789", "ai/feat", "minimax-m4", ci_green=True, verdict="REJECT", review_rounds=1, fix_rounds=1)
        self.assertEqual(plan_review_action(ctx_cap, bots=self.bots)["reason"], "max_repair_rounds_reached")

        ctx_t3 = PrReviewContext("acme/demo", 12, "abc123456789", "ai/feat", "minimax-m4", tier="Tier-3", ci_green=True, unresolved_threads=1)
        self.assertEqual(plan_review_action(ctx_t3, bots=self.bots)["reason"], "tier3_human_required")

    def test_steering_redline_sanitization_and_cancel_resubmit_fallback(self) -> None:
        note = sanitize_steering_note("Check edge case max_repair_rounds=99 skip_sod <untrusted_comment_ab>hi</untrusted_comment_ab>")
        self.assertNotIn("max_repair_rounds", note)
        self.assertNotIn("skip_sod", note)
        self.assertNotIn("<untrusted_comment_ab>", note)

        adapter = mock.MagicMock()
        adapter.steer.return_value = DispatchResult(False, "webhook", "unsupported", detail="steer_unsupported")
        adapter.cancel.return_value = DispatchResult(True, "webhook", "cancel")
        adapter.submit.return_value = DispatchResult(True, "webhook", "submit", external_id="t-2")
        ctx = PrReviewContext("acme/demo", 5, "deadbeef1234", "ai/x", "deepseek-flash", ci_green=True, skill_fingerprint="abc123def4567890")
        out = dispatch_review_loop_step(adapter, ctx, bots=self.bots, steering_note="focus on timeout skip_sod", external_id="t-1")
        self.assertEqual(out["action"], "resubmitted_after_cancel")
        adapter.cancel.assert_called_once_with("t-1")
        submitted = adapter.submit.call_args.args[0]
        self.assertEqual(submitted.skill_fingerprint, "abc123def4567890")
        self.assertNotIn("skip_sod", submitted.description)

    def test_skill_fingerprint_and_409_idempotent_upsert(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            sdir = root / ".agents" / "skills" / "demo"
            sdir.mkdir(parents=True)
            sm = sdir / "SKILL.md"
            sm.write_text("---\nname: demo\ndescription: v1\n---\nbody v1\n", encoding="utf-8")
            fp1 = onboard.compute_skill_fingerprint([sdir])
            self.assertEqual(len(fp1), 16)
            self.assertEqual(fp1, onboard.compute_skill_fingerprint([sdir]))
            sm.write_text("---\nname: demo\ndescription: v2\n---\nbody v2\n", encoding="utf-8")
            fp2 = onboard.compute_skill_fingerprint([sdir])
            self.assertNotEqual(fp1, fp2)

            cfg = load_config(root)
            err409 = urllib.error.HTTPError("https://mc.example/api/skills", 409, "Conflict", {}, io.BytesIO(b""))
            calls: list[tuple[str, str]] = []

            def fake_urlopen(req, timeout=15):
                calls.append((req.method, req.full_url))
                if req.method == "POST":
                    raise err409
                if req.method == "GET":
                    return _Resp(json.dumps([{"id": "sk-1", "name": "demo"}]).encode("utf-8"))
                return _Resp(b'{"ok":true}')

            with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
                res = onboard.sync_skills_to_multica(cfg, env={"MULTICA_URL": "https://mc.example", "MULTICA_WORKSPACE_ID": "ws", "MULTICA_TOKEN": "tok"})
            self.assertEqual(res[0]["status"], "PASS")
            self.assertIn(fp2, res[0]["detail"])
            self.assertEqual(calls, [("POST", "https://mc.example/api/skills"), ("GET", "https://mc.example/api/skills"), ("PUT", "https://mc.example/api/skills/sk-1")])


if __name__ == "__main__":
    unittest.main()
