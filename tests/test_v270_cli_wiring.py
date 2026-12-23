"""Tests for PR 1 CLI subcommand wiring (`ci diff-mutation/holdout-run` & `orchestration ...`)."""
from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from ai_devkit.cli import main as cli_main
from ai_devkit.orchestration.contracts import verify_hmac_sha256


def _init_git_repo(root: Path, files: dict[str, str] | None = None) -> None:
    root.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", str(root)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(root), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.name", "T"], check=True)
    for rel, content in (files or {"README.md": "init\n"}).items():
        fp = root / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(content, encoding="utf-8")
    subprocess.run(["git", "-C", str(root), "add", "."], check=True)
    subprocess.run(["git", "-C", str(root), "commit", "-m", "init"], check=True, capture_output=True)


def _run_cli(args: list[str]) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = cli_main(args)
    return rc, out.getvalue(), err.getvalue()


class TestV270CliWiring(unittest.TestCase):
    def test_ci_diff_mutation_dry_run_strong_and_weak_agent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
            diff = repo / "change.diff"
            diff.write_text("+++ b/calc.py\n@@ -1,2 +2,1 @@\n+    return a + b\n", encoding="utf-8")

            rc, out, _ = _run_cli(["--repo", str(repo), "ci", "diff-mutation", "--diff-file", str(diff), "--dry-run"])
            self.assertEqual(rc, 0)
            data = json.loads(out)
            self.assertTrue(data["dry_run"])
            self.assertGreaterEqual(data["total_mutants"], 2)

            strong_cmd = f"{sys.executable} -c 'import calc; assert calc.add(2, 3) == 5'"
            rc_ok, out_ok, _ = _run_cli(["--repo", str(repo), "ci", "diff-mutation", "--diff-file", str(diff), "--test-cmd", strong_cmd, "--format", "agent"])
            self.assertEqual(rc_ok, 0)
            self.assertIn("[ai-devkit diff_mutation] PASS:", out_ok)

            weak_cmd = f"{sys.executable} -c 'import calc; calc.add(2, 3)'"
            rc_bad, out_bad, _ = _run_cli(["--repo", str(repo), "ci", "diff-mutation", "--diff-file", str(diff), "--test-cmd", weak_cmd, "--format", "agent"])
            self.assertEqual(rc_bad, 1)
            self.assertIn("[AGENT_REPAIR]", out_bad)
            self.assertIn("calc.py:", out_bad)

            # Traversal & absolute diff paths fail closed without touching outside files
            outside = repo.parent / "outside_target.py"
            outside.write_text("def f():\n    return 1\n", encoding="utf-8")
            bad_diff = repo / "bad.diff"
            for bad_hdr in (f"+++ b/../{outside.name}\n", f"+++ {outside}\n"):
                bad_diff.write_text(bad_hdr + "@@ -1,1 +2,1 @@\n+    return 1\n", encoding="utf-8")
                rc_trav, out_trav, _ = _run_cli(["--repo", str(repo), "ci", "diff-mutation", "--diff-file", str(bad_diff), "--dry-run"])
                self.assertEqual(rc_trav, 2)
                self.assertIn("unsafe_diff_path", out_trav)
            self.assertEqual(outside.read_text(encoding="utf-8"), "def f():\n    return 1\n")

            rc_sh, out_sh, _ = _run_cli(["--repo", str(repo), "ci", "diff-mutation", "--diff-file", str(diff), "--test-cmd", "echo 'unterminated"])
            self.assertEqual(rc_sh, 2)
            self.assertIn("invalid_test_cmd", out_sh)

    def test_ci_holdout_run_disabled_local_and_invalid_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "target"
            holdout = root / "holdout"
            _init_git_repo(target, {"app.py": "VAL = 1\n"})
            _init_git_repo(
                holdout,
                {
                    "test_c.py": (
                        "import os, pathlib, unittest\n"
                        "class C(unittest.TestCase):\n"
                        "    def test_v(self):\n"
                        "        self.assertIn('VAL = 7', (pathlib.Path(os.environ['HOLDOUT_TARGET_ROOT']) / 'app.py').read_text())\n"
                    )
                },
            )
            rc_off, out_off, _ = _run_cli(["--repo", str(target), "ci", "holdout-run"])
            self.assertEqual(rc_off, 0)
            self.assertEqual(json.loads(out_off)["status"], "disabled")

            rc_bad_json, out_bad_json, _ = _run_cli(["--repo", str(target), "ci", "holdout-run", "--config-json", "{"])
            self.assertEqual(rc_bad_json, 2)
            self.assertIn("invalid_config_json", out_bad_json)

            rc_bad_type, out_bad_type, _ = _run_cli(["--repo", str(target), "ci", "holdout-run", "--config-json", '{"enabled":true,"timeout_seconds":"abc"}'])
            self.assertEqual(rc_bad_type, 2)
            self.assertIn("invalid_holdout_config", out_bad_type)

            # Existing non-empty unmanaged dir and symlink must never be deleted
            (target / "src").mkdir()
            (target / "src" / "keep.py").write_text("KEEP = 1\n", encoding="utf-8")
            rc_rm, out_rm, _ = _run_cli([
                "--repo", str(target), "ci", "holdout-run", "--enable",
                "--holdout-repo", str(holdout), "--ref", "HEAD", "--mount-path", "src",
                "--runner", "unittest", "--allow-local-repo",
            ])
            self.assertEqual(rc_rm, 1)
            self.assertIn("mount_path_not_empty_or_unmanaged", out_rm)
            self.assertTrue((target / "src" / "keep.py").is_file())

            # Checkout failure scrubs secret token
            fake_tok = "dummy-" + "holdout-token"
            with mock.patch.dict("os.environ", {"HOLDOUT_READ_TOKEN": fake_tok}, clear=False):
                rc_tok, out_tok, _ = _run_cli([
                    "--repo", str(target), "ci", "holdout-run", "--enable",
                    "--holdout-repo", "file:///nonexistent/h.git", "--ref", "main",
                    "--runner", "unittest", "--allow-local-repo",
                ])
            self.assertEqual(rc_tok, 1)
            self.assertNotIn(fake_tok, out_tok)

            rc_fail, out_fail, _ = _run_cli([
                "--repo", str(target), "ci", "holdout-run", "--enable",
                "--holdout-repo", str(holdout), "--ref", "HEAD", "--runner", "unittest",
                "--allow-local-repo", "--format", "agent",
            ])
            self.assertEqual(rc_fail, 1)
            self.assertIn("[AGENT_REPAIR]", out_fail)

            (target / "app.py").write_text("VAL = 7\n", encoding="utf-8")
            rc_pass, out_pass, _ = _run_cli([
                "--repo", str(target), "ci", "holdout-run", "--enable",
                "--holdout-repo", str(holdout), "--ref", "HEAD", "--runner", "unittest",
                "--allow-local-repo", "--format", "agent",
            ])
            self.assertEqual(rc_pass, 0)
            self.assertIn("PASS: status=passed", out_pass)

    def test_orchestration_plan_dag_and_leases_file_and_git(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_git_repo(repo)
            spec = repo / "spec.json"
            lease_file = repo / "leases.json"
            spec.write_text(json.dumps([
                {"work_item": "T1", "title": "one", "allowed_paths": ["src/shared"]},
                {"work_item": "T2", "title": "two", "allowed_paths": ["src/shared/sub.py"]},
                {"work_item": "T3", "title": "three", "allowed_paths": ["src/other"]},
            ]), encoding="utf-8")

            cyclic = repo / "cyclic.json"
            cyclic.write_text(json.dumps([
                {"work_item": "A", "title": "a", "allowed_paths": ["a"], "depends_on": ["B"]},
                {"work_item": "B", "title": "b", "allowed_paths": ["b"], "depends_on": ["A"]},
            ]), encoding="utf-8")
            rc_cyc, out_cyc, _ = _run_cli(["--repo", str(repo), "orchestration", "plan-dag", "--spec-file", str(cyclic), "--validate-only"])
            self.assertEqual(rc_cyc, 1)
            self.assertTrue(any("cycle_detected" in e for e in json.loads(out_cyc)["errors"]))

            rc_un, out_un, _ = _run_cli(["--repo", str(repo), "orchestration", "plan-dag", "--spec-file", str(spec), "--lease-store", "file", "--lease-file", str(lease_file)])
            self.assertEqual(rc_un, 1)
            self.assertEqual(json.loads(out_un)["error"], "spec_not_approved")

            dry_lease = repo / "dry" / "leases.json"
            rc_dry, out_dry, _ = _run_cli(["--repo", str(repo), "orchestration", "plan-dag", "--spec-file", str(spec), "--spec-approved", "--dry-run", "--lease-store", "file", "--lease-file", str(dry_lease)])
            self.assertEqual(rc_dry, 0)
            self.assertEqual(json.loads(out_dry)["dispatch"], ["T1", "T3"])
            self.assertFalse(dry_lease.parent.exists())

            # Strict boolean spec_approved, malformed cards, invalid lease-ref & agent reverify_cmd
            bad_bool = repo / "bad_bool.json"
            bad_bool.write_text(json.dumps({"cards": [{"work_item": "T1", "title": "one", "allowed_paths": ["src"]}], "spec_approved": "false"}), encoding="utf-8")
            rc_bb, out_bb, _ = _run_cli(["--repo", str(repo), "orchestration", "plan-dag", "--spec-file", str(bad_bool), "--format", "agent"])
            self.assertEqual(rc_bb, 2)
            self.assertIn("spec_approved_must_be_boolean", out_bb)
            self.assertIn("orchestration plan-dag --spec-file <spec.json> --format agent", out_bb)

            bin_spec = repo / "bin.json"
            bin_spec.write_bytes(b"\xff\xfe")
            rc_bin, out_bin, _ = _run_cli(["--repo", str(repo), "orchestration", "plan-dag", "--spec-file", str(bin_spec)])
            self.assertEqual(rc_bin, 2)
            self.assertIn("invalid_spec_file", out_bin)

            bad_lease = repo / "bad_leases.json"
            bad_lease.write_text(json.dumps({"X": {"work_item": "X", "paths": ["../evil"]}}), encoding="utf-8")
            rc_bl, out_bl, _ = _run_cli(["--repo", str(repo), "orchestration", "plan-dag", "--spec-file", str(spec), "--spec-approved", "--dry-run", "--lease-store", "file", "--lease-file", str(bad_lease)])
            self.assertEqual(rc_bl, 2)
            self.assertIn("lease_path_traversal", out_bl)

            bad_card = repo / "bad_card.json"
            bad_card.write_text(json.dumps(["not-a-dict"]), encoding="utf-8")
            rc_bc, out_bc, _ = _run_cli(["--repo", str(repo), "orchestration", "plan-dag", "--spec-file", str(bad_card)])
            self.assertEqual(rc_bc, 2)
            self.assertIn("card_0_must_be_object", out_bc)

            bad_paths = repo / "bad_paths.json"
            bad_paths.write_text(json.dumps([{"work_item": "T1", "title": "x", "allowed_paths": "src"}]), encoding="utf-8")
            rc_bp, out_bp, _ = _run_cli(["--repo", str(repo), "orchestration", "plan-dag", "--spec-file", str(bad_paths)])
            self.assertEqual(rc_bp, 2)
            self.assertIn("allowed_paths_must_be_string_list", out_bp)

            rc_lr, _, _ = _run_cli(["--repo", str(repo), "orchestration", "plan-dag", "--spec-file", str(spec), "--spec-approved", "--lease-ref", "../bad"])
            self.assertEqual(rc_lr, 2)

            rc_live, out_live, _ = _run_cli(["--repo", str(repo), "orchestration", "plan-dag", "--spec-file", str(spec), "--spec-approved", "--lease-store", "file", "--lease-file", str(lease_file), "--format", "agent"])
            self.assertEqual(rc_live, 0)
            self.assertIn("PASS: dispatch=2", out_live)

            # Conflict & release via git ref lease store
            rc_a1, _, _ = _run_cli(["--repo", str(repo), "orchestration", "leases", "acquire", "--work-item", "G1", "--path", "ai_devkit/a.py"])
            self.assertEqual(rc_a1, 0)
            rc_a2, out_a2, _ = _run_cli(["--repo", str(repo), "orchestration", "leases", "acquire", "--work-item", "G2", "--path", "ai_devkit/a.py"])
            self.assertEqual(rc_a2, 1)
            self.assertEqual(json.loads(out_a2)["conflicts"], ["G1"])
            rc_ls, out_ls, _ = _run_cli(["--repo", str(repo), "orchestration", "leases", "list"])
            self.assertEqual(rc_ls, 0)
            self.assertEqual([x["work_item"] for x in json.loads(out_ls)["leases"]], ["G1"])
            rc_rel, out_rel, _ = _run_cli(["--repo", str(repo), "orchestration", "leases", "release", "--work-item", "G1"])
            self.assertEqual(rc_rel, 0)
            self.assertEqual(json.loads(out_rel)["released"], ["G1"])
            rc_empty, out_empty, _ = _run_cli(["--repo", str(repo), "orchestration", "leases", "list"])
            self.assertEqual(rc_empty, 0)
            self.assertEqual(json.loads(out_empty)["count"], 0)

    def test_orchestration_self_heal_entropy_gc_and_emit_event(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bdir = root / "tools" / "gates" / "baselines"
            bdir.mkdir(parents=True)
            (bdir / "file-sizes-baseline.json").write_text(json.dumps({"oversized_files": {"src/big.py": 920}}), encoding="utf-8")
            (root / "src").mkdir()
            (root / "src" / "big.py").write_text("x = 1\n", encoding="utf-8")
            _init_git_repo(root, {"AGENTS.md": "# Demo\n"})

            rc_t3, out_t3, _ = _run_cli(["--repo", str(root), "orchestration", "self-heal", "--commit-sha", "abcdef1", "--changed-path", ".github/workflows/ci.yml"])
            self.assertEqual(rc_t3, 0)
            self.assertEqual(json.loads(out_t3)["action"], "escalate_human")

            rc_flk, out_flk, _ = _run_cli(["--repo", str(root), "orchestration", "self-heal", "--commit-sha", "abcdef1", "--trace", "HTTP 503", "--format", "agent"])
            self.assertEqual(rc_flk, 0)
            self.assertIn("action=rerun_once", out_flk)

            rc_rev, out_rev, _ = _run_cli(["--repo", str(root), "orchestration", "self-heal", "--commit-sha", "abcdef1", "--trace", "AssertionError"])
            self.assertEqual(rc_rev, 0)
            self.assertTrue(json.loads(out_rev)["draft_revert"])

            rc_mtf, out_mtf, _ = _run_cli(["--repo", str(root), "orchestration", "self-heal", "--trace-file", str(root / "missing.log")])
            self.assertEqual(rc_mtf, 2)
            self.assertIn("missing.log", out_mtf)

            dry_gc = root / "gc_dry" / "leases.json"
            rc_gd, out_gd, _ = _run_cli(["--repo", str(root), "orchestration", "entropy-gc", "--dry-run", "--lease-store", "file", "--lease-file", str(dry_gc)])
            self.assertEqual(rc_gd, 0)
            self.assertEqual(json.loads(out_gd)["action"], "dispatch")
            self.assertFalse(dry_gc.parent.exists())
            lf = root / "gc-leases.json"

            rc_g1, out_g1, _ = _run_cli(["--repo", str(root), "orchestration", "entropy-gc", "--lease-store", "file", "--lease-file", str(lf)])
            self.assertEqual(rc_g1, 0)
            self.assertIsInstance(json.loads(out_g1)["task"], dict)
            rc_g2, out_g2, _ = _run_cli(["--repo", str(root), "orchestration", "entropy-gc", "--lease-store", "file", "--lease-file", str(lf)])
            self.assertEqual(rc_g2, 1)
            self.assertEqual(json.loads(out_g2)["action"], "deferred_lease_conflict")

            bpath = bdir / "file-sizes-baseline.json"
            bpath.write_text(json.dumps({"oversized_files": {}}), encoding="utf-8")
            subprocess.run(["git", "-C", str(root), "add", str(bpath)], check=True)
            subprocess.run(["git", "-C", str(root), "commit", "-m", "shrink"], check=True, capture_output=True)
            rc_ve0, _, _ = _run_cli(["--repo", str(root), "orchestration", "entropy-gc", "--verify-enqueue", "--base", "HEAD~1"])
            self.assertEqual(rc_ve0, 1)
            rc_ve1, out_ve1, _ = _run_cli(["--repo", str(root), "orchestration", "entropy-gc", "--verify-enqueue", "--base", "HEAD~1", "--enable-tier1-auto-enqueue", "--format", "agent"])
            self.assertEqual(rc_ve1, 0)
            self.assertIn("allow_tier1_enqueue=True", out_ve1)

            # Invalid webhook URL under --dry-run fails before writing artifacts
            no_body = root / "nope-body.json"
            no_hdr = root / "nope-hdr.txt"
            rc_wu, out_wu, _ = _run_cli([
                "--repo", str(root), "orchestration", "emit-event",
                "--kind", "main_red", "--dry-run", "--webhook-url", "file:///etc/passwd",
                "--output-body", str(no_body), "--output-headers", str(no_hdr),
            ])
            self.assertEqual(rc_wu, 2)
            self.assertIn("webhook_url_must_be_http_or_https", out_wu)
            self.assertFalse(no_body.exists())
            self.assertFalse(no_hdr.exists())

            rc_mpf, _, _ = _run_cli(["--repo", str(root), "orchestration", "emit-event", "--kind", "main_red", "--payload-file", str(root / "no.json")])
            self.assertEqual(rc_mpf, 2)

            out_dir = root / "is_a_dir"
            out_dir.mkdir()
            rc_od, out_od, _ = _run_cli(["--repo", str(root), "orchestration", "emit-event", "--kind", "main_red", "--output-body", str(out_dir)])
            self.assertEqual(rc_od, 2)
            self.assertIn("output_write_error", out_od)

            # Pre-existing 0o644 headers file is tightened to 0o600
            body_file = root / "event-body.json"
            hdr_file = root / "event-headers.txt"
            hdr_file.write_text("old: 1\n", encoding="utf-8")
            os.chmod(hdr_file, 0o644)
            hmac_key = "demo-hmac-" + "key"
            with mock.patch.dict("os.environ", {"MULTICA_TRIAGE_WEBHOOK_SECRET": hmac_key}, clear=False):
                rc_ev, out_ev, _ = _run_cli([
                    "--repo", str(root), "orchestration", "emit-event",
                    "--kind", "main_red", "--repo", "acme/demo", "--head-sha", "deadbeef1234",
                    "--payload-json", '{"issue": 9}', "--output-body", str(body_file),
                    "--output-headers", str(hdr_file),
                ])
            self.assertEqual(rc_ev, 0)
            self.assertNotIn(hmac_key, out_ev)
            self.assertEqual(stat.S_IMODE(hdr_file.stat().st_mode), 0o600)
            ev_meta = json.loads(out_ev)
            self.assertTrue(ev_meta["signed"])
            self.assertEqual(ev_meta["schema"], "devkit.event/v1")
            raw_body = body_file.read_bytes()
            hdrs = ev_meta["headers"]
            self.assertTrue(verify_hmac_sha256(hmac_key, hdrs["X-DevKit-Timestamp"], raw_body, hdrs["X-DevKit-Signature-256"]))
            self.assertIn("X-DevKit-Signature-256:", hdr_file.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
