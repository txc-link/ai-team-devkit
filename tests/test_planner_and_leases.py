from __future__ import annotations

from pathlib import Path
import subprocess
import tempfile
import unittest

from ai_devkit.config import DevKitConfig
from ai_devkit.multica import format_agent_ready_description
from ai_devkit.orchestration.leases import (
    FileLeaseStore,
    GitRefLeaseStore,
    PathLease,
    normalize_lease_path,
    paths_overlap,
)
from ai_devkit.orchestration.planner import (
    SpecCard,
    format_devkit_contract_marker,
    parse_devkit_contract_marker,
    plan_dag_dispatch,
    release_merged_leases,
    validate_spec_dag,
)


def _init_temp_repo(root: Path) -> None:
    subprocess.run(["git", "init", str(root)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(root), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.name", "Test"], check=True)
    (root / "README.md").write_text("init\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(root), "add", "README.md"], check=True)
    subprocess.run(["git", "-C", str(root), "commit", "-m", "init"], check=True, capture_output=True)


class TestLeasesAndPlanner(unittest.TestCase):
    def test_normalize_and_overlap(self) -> None:
        self.assertEqual(normalize_lease_path("./src//foo/"), "src/foo")
        self.assertTrue(paths_overlap("src/foo", "src/foo/bar.py"))
        self.assertTrue(paths_overlap("src/foo/**", "src/foo/nested/a.py"))
        self.assertFalse(paths_overlap("src/foo", "src/foobar"))
        with self.assertRaises(ValueError):
            normalize_lease_path("../secret")
        with self.assertRaises(ValueError):
            normalize_lease_path("/etc/passwd")

    def test_file_lease_store_conflict_expiry_and_release(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = FileLeaseStore(Path(tmp) / "leases.json")
            ok1, c1 = store.acquire(PathLease("PA-1", ("src/a",), owner="bot-1", expires_at=100), now=50)
            self.assertTrue(ok1)
            self.assertEqual(c1, [])
            ok2, c2 = store.acquire(PathLease("PA-2", ("src/a/sub.ts",), owner="bot-2", expires_at=200), now=60)
            self.assertFalse(ok2)
            self.assertEqual(c2, ["PA-1"])
            # Disjoint path acquires concurrently
            ok3, c3 = store.acquire(PathLease("PA-3", ("src/b",), owner="bot-3", expires_at=200), now=60)
            self.assertTrue(ok3)
            self.assertEqual(c3, [])
            # After expiry of PA-1, PA-2 succeeds
            ok4, c4 = store.acquire(PathLease("PA-2", ("src/a/sub.ts",), owner="bot-2", expires_at=300), now=101)
            self.assertTrue(ok4)
            self.assertEqual(c4, [])
            self.assertTrue(store.release("PA-3"))
            self.assertFalse(store.release("PA-MISSING"))

    def test_git_ref_lease_store_atomic_cas(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            _init_temp_repo(repo)
            store = GitRefLeaseStore(repo)
            ok1, _ = store.acquire(PathLease("DEV-1", ("ai_devkit/a.py",), expires_at=500), now=100)
            self.assertTrue(ok1)
            ok2, conflicts = store.acquire(PathLease("DEV-2", ("ai_devkit/a.py",), expires_at=500), now=100)
            self.assertFalse(ok2)
            self.assertEqual(conflicts, ["DEV-1"])
            ok3, _ = store.acquire(PathLease("DEV-3", ("ai_devkit/b.py",), expires_at=500), now=100)
            self.assertTrue(ok3)
            # Simulate stale CAS oid contention: _cas_write rejects mismatched expected oid
            old_oid, state = store._read_state()
            self.assertTrue(store.release("DEV-1"))
            self.assertFalse(store._cas_write(old_oid, state))
            ok4, _ = store.acquire(PathLease("DEV-2", ("ai_devkit/a.py",), expires_at=500), now=101)
            self.assertTrue(ok4)
            self.assertEqual([item.work_item for item in store.list_active(now=101)], ["DEV-2", "DEV-3"])
            self.assertEqual(release_merged_leases(store, ["DEV-2", "NOPE"]), ["DEV-2"])
            self.assertEqual([item.work_item for item in store.list_active(now=101)], ["DEV-3"])

    def test_contract_marker_and_backward_compat_multica_description(self) -> None:
        cfg = DevKitConfig(repo_root=Path.cwd())
        plain = format_agent_ready_description(cfg, scope="src/a", io_contract="ok", assertions=["pytest"], tier="Tier-2")
        self.assertNotIn("devkit-contract:v1", plain)
        self.assertIsNone(parse_devkit_contract_marker(plain))

        rich = format_agent_ready_description(
            cfg,
            scope="src/a",
            io_contract="ok",
            assertions=["pytest"],
            tier="Tier-2",
            allowed_paths=("src/a/",),
            depends_on=("DEV-1",),
            spec_id="SPEC-42",
            skill_fingerprint="sha256:abc",
        )
        parsed = parse_devkit_contract_marker(rich)
        self.assertEqual(
            parsed,
            {
                "allowed_paths": ["src/a"],
                "depends_on": ["DEV-1"],
                "spec_id": "SPEC-42",
                "skill_fingerprint": "sha256:abc",
            },
        )
        self.assertEqual(format_devkit_contract_marker(), "")

    def test_validate_spec_dag_and_dispatch_serialization(self) -> None:
        cyclic = [
            SpecCard("A", "a", ("src/a",), depends_on=("B",)),
            SpecCard("B", "b", ("src/b",), depends_on=("A",)),
        ]
        self.assertTrue(any(e.startswith("cycle_detected:") for e in validate_spec_dag(cyclic)))

        deep = [SpecCard(f"N{i}", f"n{i}", (f"src/n{i}",), depends_on=((f"N{i-1}",) if i > 0 else ())) for i in range(6)]
        self.assertTrue(any(e.startswith("max_depth_exceeded:") for e in validate_spec_dag(deep, max_depth=4)))

        cards = [
            SpecCard("T1", "t1", ("src/shared",)),
            SpecCard("T2", "t2", ("src/shared/sub.py",)),
            SpecCard("T3", "t3", ("src/disjoint",)),
            SpecCard("T4", "t4", ("src/wip",)),
            SpecCard("T5", "t5", ("src/after",), depends_on=("T1",)),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            store = FileLeaseStore(Path(tmp) / "leases.json")
            unapproved = plan_dag_dispatch(cards, store, spec_approved=False, now=100)
            self.assertFalse(unapproved["ok"])
            self.assertEqual(unapproved["error"], "spec_not_approved")
            self.assertEqual(store.list_active(now=100), [])

            plan = plan_dag_dispatch(
                cards,
                store,
                spec_approved=True,
                active_wip_paths=("src/wip/file.py",),
                now=100,
            )
            self.assertTrue(plan["ok"])
            self.assertEqual(plan["dispatch"], ["T1", "T3"])
            self.assertEqual(plan["unlocked"], ["T1", "T2", "T3", "T4"])
            self.assertEqual([b["work_item"] for b in plan["blocked"]], ["T5"])
            self.assertEqual(
                {d["work_item"]: d["reason"] for d in plan["deferred"]},
                {"T2": "lease_conflict", "T4": "external_path_conflict"},
            )

            # Once T1 merges and its lease releases, T2 and T5 become ready
            self.assertEqual(release_merged_leases(store, ["T1"]), ["T1"])
            plan2 = plan_dag_dispatch(cards, store, completed_items=("T1", "T3"), spec_approved=True, now=120)
            self.assertEqual(plan2["dispatch"], ["T2", "T4", "T5"])


if __name__ == "__main__":
    unittest.main()
