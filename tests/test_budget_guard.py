"""Tests for pre-dispatch budget & call-rate circuit breaker (`orchestration.budget`)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest import mock

from ai_devkit.config import DevKitConfig, load_config
from ai_devkit.orchestration.budget_guard import (
    BudgetGuardedAdapter,
    evaluate_dispatch_budget,
    record_dispatch_usage,
)
from ai_devkit.orchestration.contracts import DispatchResult, TaskSpec
from ai_devkit.orchestration.dispatcher import WebhookAdapter, build_dispatcher


def _task(agent: str = "dev-bot", tid: str = "T-1") -> TaskSpec:
    return TaskSpec(task_id=tid, kind="fix_review", repo="acme/demo", ref="ai/x", title="t", description="d", agent=agent)


class TestBudgetGuard(unittest.TestCase):
    def test_unconfigured_and_disabled_zero_intrusion(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = DevKitConfig(repo_root=root, review_fix_webhook_url="https://example.invalid/hook")
            adapter = build_dispatcher(cfg, backend="webhook")
            self.assertIsInstance(adapter, WebhookAdapter)
            dec = evaluate_dispatch_budget(cfg, _task())
            self.assertEqual((dec.allowed, dec.reason), (True, "unconfigured"))
            self.assertEqual(record_dispatch_usage(cfg, _task())["action"], "skipped")
            self.assertFalse((root / ".ai-devkit").exists())

            cfg_off = DevKitConfig(repo_root=root, orchestration_budget={"enabled": False, "max_calls_per_hour": 0})
            self.assertEqual((evaluate_dispatch_budget(cfg_off, _task()).allowed, evaluate_dispatch_budget(cfg_off, _task()).reason), (True, "disabled"))

    def test_call_caps_pruning_atomic_mode_and_dispatcher_wrapping(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".ai-devkit.json").write_text(json.dumps({
                "review": {"fix_webhook_url": "https://example.invalid/hook"},
                "orchestration": {
                    "budget": {
                        "fallback_mode": "escalate_human",
                        "workspace": {"max_calls_per_hour": 2, "max_calls_per_day": 3},
                        "bots": {"dev-bot": {"max_calls_per_hour": 1}},
                    }
                },
            }), encoding="utf-8")
            cfg = load_config(root)
            wrapped = build_dispatcher(cfg, backend="webhook")
            self.assertIsInstance(wrapped, BudgetGuardedAdapter)

            inner = mock.Mock(backend_name="mock")
            inner.submit.return_value = DispatchResult(True, "mock", "submitted")
            guard = BudgetGuardedAdapter(inner, cfg)

            # Dry check creates zero files
            self.assertTrue(evaluate_dispatch_budget(cfg, _task(), now=10_000.0).allowed)
            self.assertFalse((root / ".ai-devkit").exists())

            # Failed inner submit does NOT record usage
            inner.submit.return_value = DispatchResult(False, "mock", "error")
            self.assertFalse(guard.submit(_task()).ok)
            self.assertFalse((root / ".ai-devkit" / "budget-state.json").exists())

            # Success records usage with 0o600 & blocks second hourly call for dev-bot
            record_dispatch_usage(cfg, _task("dev-bot"), now=10_000.0)
            st_path = root / ".ai-devkit" / "budget-state.json"
            self.assertEqual(stat.S_IMODE(st_path.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(st_path.with_suffix(".json.lock").stat().st_mode), 0o600)
            d_bot = evaluate_dispatch_budget(cfg, _task("dev-bot"), now=10_100.0)
            self.assertEqual((d_bot.allowed, d_bot.reason, d_bot.scope, d_bot.fallback_mode), (False, "budget_exceeded", "bot:dev-bot", "escalate_human"))

            # Other bot still allowed until workspace hourly cap (2) is hit
            self.assertTrue(evaluate_dispatch_budget(cfg, _task("other-bot"), now=10_100.0).allowed)
            record_dispatch_usage(cfg, _task("other-bot"), now=10_200.0)
            d_ws = evaluate_dispatch_budget(cfg, _task("third-bot"), now=10_300.0)
            self.assertEqual((d_ws.allowed, d_ws.reason, d_ws.scope), (False, "budget_exceeded", "workspace"))

            # Blocked submit through adapter never calls inner.submit
            inner.submit.reset_mock()
            with mock.patch("ai_devkit.orchestration.budget_guard.time.time", return_value=10_300.0):
                blk = guard.submit(_task("dev-bot"))
            self.assertEqual((blk.ok, blk.action, blk.status), (False, "blocked", "budget_exceeded"))
            inner.submit.assert_not_called()

            # >24h events pruned across workspace AND inactive bots on next record
            record_dispatch_usage(cfg, _task("dev-bot"), now=10_000.0 + 90_000.0)
            reloaded = json.loads(st_path.read_text(encoding="utf-8"))
            self.assertEqual(len(reloaded["workspace"]), 1)
            self.assertEqual(list(reloaded["bots"].keys()), ["dev-bot"])

    def test_usd_summary_and_fail_closed_edge_cases(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sum_file = root / "budget-summary.json"
            cfg = DevKitConfig(repo_root=root, orchestration_budget={
                "summary_path": "budget-summary.json",
                "workspace": {"max_usd_per_day": 5.0},
                "bots": {"dev-bot": {"max_usd_per_day": 2.0}},
            })
            # Missing summary fails closed
            self.assertEqual(evaluate_dispatch_budget(cfg, _task()).reason, "budget_summary_unavailable")

            # Bot USD cap exceeded while workspace still under cap; missing bot entry fails closed
            sum_file.write_text(json.dumps({"workspace_usd_today": 3.0, "bots": {"dev-bot": {"usd_today": 2.0}}}), encoding="utf-8")
            self.assertEqual((evaluate_dispatch_budget(cfg, _task("dev-bot")).allowed, evaluate_dispatch_budget(cfg, _task("dev-bot")).scope), (False, "bot:dev-bot"))
            self.assertTrue(evaluate_dispatch_budget(cfg, _task("other-bot")).allowed)
            sum_file.write_text(json.dumps({"workspace_usd_today": 1.0, "bots": {}}), encoding="utf-8")
            d_miss = evaluate_dispatch_budget(cfg, _task("dev-bot"))
            self.assertEqual((d_miss.allowed, d_miss.reason, d_miss.scope), (False, "budget_summary_unavailable", "bot:dev-bot"))

            # Env override works and rejects traversal
            ext_sum = root / "ext-summary.json"
            ext_sum.write_text(json.dumps({"total_cost_usd": 6.0}), encoding="utf-8")
            d_env = evaluate_dispatch_budget(cfg, _task("other-bot"), env={"AI_DEVKIT_BUDGET_SUMMARY_PATH": str(ext_sum)})
            self.assertEqual((d_env.allowed, d_env.reason, d_env.scope), (False, "budget_exceeded", "workspace"))
            self.assertEqual(evaluate_dispatch_budget(cfg, _task(), env={"AI_DEVKIT_BUDGET_SUMMARY_PATH": "../evil.json"}).reason, "budget_summary_unavailable")

            # Invalid config & corrupt state fail closed
            for bad_cfg in (
                {"_invalid_root": "bad"},
                {"enabled": "false"},
                {"fallback_mode": "ignore"},
                {"max_calls_per_hour": True},
                {"max_calls_per_hour": -1},
                {"max_usd_day": 1.0},
                {"workspace": {"max_usd_day": 1.0}},
                {"max_usd_per_day": float("inf")},
                {"state_path": "../escape.json"},
                {"summary_path": "/etc/passwd"},
            ):
                dec = evaluate_dispatch_budget(DevKitConfig(repo_root=root, orchestration_budget=bad_cfg), _task())
                self.assertEqual((dec.allowed, dec.reason), (False, "budget_config_invalid"), bad_cfg)

            st_dir = root / ".ai-devkit"
            st_dir.mkdir()
            (st_dir / "budget-state.json").write_bytes(b"\xff\xfe")
            self.assertEqual(evaluate_dispatch_budget(cfg, _task()).reason, "budget_state_corrupt")


if __name__ == "__main__":
    unittest.main()
