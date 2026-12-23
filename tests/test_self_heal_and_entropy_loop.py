from __future__ import annotations

import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from ai_devkit.config import DevKitConfig
from ai_devkit.orchestration.contracts import EventEnvelope, verify_hmac_sha256
from ai_devkit.orchestration.entropy_loop import (
    EntropyGcPolicy,
    plan_entropy_gc_dispatch,
    verify_gc_enqueue_eligibility,
)
from ai_devkit.orchestration.leases import FileLeaseStore, PathLease
from ai_devkit.orchestration.self_heal import (
    MainRedFailure,
    build_signed_event_request,
    reflow_evolution_event,
    triage_main_red,
)


def _seed_debt_repo(root: Path) -> DevKitConfig:
    bdir = root / "tools" / "gates" / "baselines"
    bdir.mkdir(parents=True)
    (bdir / "file-sizes-baseline.json").write_text(
        json.dumps({"oversized_files": {"src/big.py": 920}}),
        encoding="utf-8",
    )
    (root / "AGENTS.md").write_text("# Repo\n", encoding="utf-8")
    (root / "src").mkdir()
    (root / "src" / "big.py").write_text("x = 1\n", encoding="utf-8")
    return DevKitConfig(repo_root=root, ledger_path="tools/evolution/ledger.jsonl")


class TestSelfHealAndEntropyLoop(unittest.TestCase):
    def test_triage_main_red_branches(self) -> None:
        cfg = DevKitConfig(repo_root=Path.cwd())
        # Tier-3 label must escalate without auto-fix/revert
        t3_label = triage_main_red(cfg, MainRedFailure("abcdef1", "ci", "boom", tier="Tier-3"))
        self.assertEqual(t3_label.action, "escalate_human")
        self.assertTrue(t3_label.freeze_non_hotfix)
        self.assertFalse(t3_label.draft_revert)

        # Tier-3 path must escalate even when label is Tier-2
        t3_path = triage_main_red(
            cfg,
            MainRedFailure("abcdef1", "ci", "boom", changed_paths=(".github/workflows/ci.yml",), tier="Tier-2"),
        )
        self.assertEqual(t3_path.action, "escalate_human")
        self.assertIn("tier3_path:", t3_path.detail)

        # Transient infra flake reruns once, then opens draft revert when rerun_count >= 1
        flake_first = triage_main_red(cfg, MainRedFailure("abcdef1", "ci", "HTTP 503 Service Unavailable", rerun_count=0))
        self.assertEqual(flake_first.action, "rerun_once")
        flake_second = triage_main_red(cfg, MainRedFailure("abcdef1", "ci", "HTTP 503 Service Unavailable", rerun_count=1))
        self.assertEqual(flake_second.action, "open_draft_revert")
        self.assertTrue(flake_second.draft_revert)
        self.assertEqual(flake_second.labels, ("revert",))

        # Preauthorized low-risk path dispatches hotfix capped at max_hotfix_rounds
        hotfix = triage_main_red(
            cfg,
            MainRedFailure("abcdef1", "ci", "AssertionError", changed_paths=("docs/guide.md",), hotfix_round=1),
            preauthorized_paths=("docs",),
            max_hotfix_rounds=2,
        )
        self.assertEqual(hotfix.action, "dispatch_hotfix")
        self.assertEqual(hotfix.labels, ("ci:hotfix",))
        capped = triage_main_red(
            cfg,
            MainRedFailure("abcdef1", "ci", "AssertionError", changed_paths=("docs/guide.md",), hotfix_round=2),
            preauthorized_paths=("docs",),
            max_hotfix_rounds=2,
        )
        self.assertEqual(capped.action, "open_draft_revert")
        self.assertTrue(capped.draft_revert)

        # Unknown failure without valid SHA escalates to human; env overrides freeze
        unknown = triage_main_red(
            cfg,
            MainRedFailure("not-a-sha", "ci", "weird"),
            env={"AI_DEVKIT_MQ_FREEZE_ON_MAIN_RED": "false"},
        )
        self.assertEqual(unknown.action, "escalate_human")
        self.assertFalse(unknown.freeze_non_hotfix)

    def test_build_signed_event_request_hmac(self) -> None:
        ev = EventEnvelope(kind="main_red", repo="acme/demo", head_sha="abcdef1234", payload={"job": "test"})
        headers, body = build_signed_event_request(ev, secret="top-secret", now=1700000000)
        self.assertEqual(headers["X-DevKit-Timestamp"], "1700000000")
        self.assertTrue(
            verify_hmac_sha256("top-secret", headers["X-DevKit-Timestamp"], body, headers["X-DevKit-Signature-256"], now=1700000010)
        )
        self.assertFalse(
            verify_hmac_sha256("wrong", headers["X-DevKit-Timestamp"], body, headers["X-DevKit-Signature-256"], now=1700000010)
        )

    def test_reflow_evolution_event_dedup_and_kb_skip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _seed_debt_repo(Path(tmp))
            first = reflow_evolution_event(
                cfg,
                defect_class="flaky-clock",
                summary="Avoid relative clock drift in unit tests",
                gate_paths=("src/big.py",),
                publish_kb=True,
                env={},
            )
            self.assertTrue(first["ok"])
            self.assertEqual(first["action"], "recorded")
            self.assertEqual(first["kb"]["reason"], "kb_skipped")
            self.assertIn("flaky-clock", (Path(tmp) / "AGENTS.md").read_text(encoding="utf-8"))

            second = reflow_evolution_event(
                cfg,
                defect_class="flaky-clock",
                summary="Avoid relative clock drift in unit tests",
                gate_paths=("src/big.py",),
            )
            self.assertTrue(second["ok"])
            self.assertEqual(second["action"], "deduplicated")

    def test_entropy_gc_dispatch_guards_and_enqueue(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = _seed_debt_repo(root)
            store = FileLeaseStore(root / "leases.json")

            paused = plan_entropy_gc_dispatch(cfg, store, env={"AI_DEVKIT_MQ_PAUSE": "1"}, now=100)
            self.assertEqual(paused["action"], "paused")

            exhausted = plan_entropy_gc_dispatch(cfg, store, policy=EntropyGcPolicy(weekly_quota=1), weekly_dispatched=1, now=100)
            self.assertEqual(exhausted["action"], "quota_exhausted")

            wip_conflict = plan_entropy_gc_dispatch(cfg, store, active_wip_paths=("src/big.py",), now=100)
            self.assertEqual(wip_conflict["action"], "deferred_external_conflict")

            dispatched = plan_entropy_gc_dispatch(cfg, store, now=100)
            self.assertTrue(dispatched["ok"])
            self.assertEqual(dispatched["action"], "dispatch")
            self.assertFalse(dispatched["auto_enqueue_tier1"])
            self.assertEqual(dispatched["task"].kind, "entropy_gc")

            # Re-dispatch while lease held is blocked to avoid duplicate GC PRs
            dup = plan_entropy_gc_dispatch(cfg, store, now=120)
            self.assertEqual(dup["action"], "deferred_lease_conflict")
            self.assertEqual(store.list_active(now=120)[0].owner, "entropy-gc-bot")

            # Verify strict shrink enqueue guard in a temp git repo
            subprocess.run(["git", "init", str(root)], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(root), "config", "user.email", "t@example.com"], check=True)
            subprocess.run(["git", "-C", str(root), "config", "user.name", "T"], check=True)
            subprocess.run(["git", "-C", str(root), "add", "."], check=True)
            subprocess.run(["git", "-C", str(root), "commit", "-m", "base"], check=True, capture_output=True)
            bpath = root / "tools" / "gates" / "baselines" / "file-sizes-baseline.json"
            bpath.write_text(json.dumps({"oversized_files": {}}), encoding="utf-8")
            subprocess.run(["git", "-C", str(root), "add", str(bpath)], check=True)
            subprocess.run(["git", "-C", str(root), "commit", "-m", "shrink"], check=True, capture_output=True)

            default_off = verify_gc_enqueue_eligibility(cfg, base_ref="HEAD~1")
            self.assertTrue(default_off["shrink_ok"])
            self.assertFalse(default_off["allow_tier1_enqueue"])

            opted_in = verify_gc_enqueue_eligibility(
                cfg,
                base_ref="HEAD~1",
                policy=EntropyGcPolicy(enabled_tier1_auto_enqueue=True),
            )
            self.assertTrue(opted_in["allow_tier1_enqueue"])

            kill_switch = verify_gc_enqueue_eligibility(
                cfg,
                base_ref="HEAD~1",
                policy=EntropyGcPolicy(enabled_tier1_auto_enqueue=True),
                env={"AI_DEVKIT_MQ_PAUSE": "true"},
            )
            self.assertFalse(kill_switch["allow_tier1_enqueue"])


if __name__ == "__main__":
    unittest.main()
