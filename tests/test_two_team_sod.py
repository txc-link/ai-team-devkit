"""Unit & top-level engine integration tests for native cross-vendor two-team SoD & pr-hygiene workflow."""
from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest
from unittest import mock

from ai_devkit.cli import main as cli_main
from ai_devkit.config import DevKitConfig, load_config
from ai_devkit.gates import mr_hygiene, two_team_sod
from ai_devkit.gates.engine import run_gates
from ai_devkit.onboard import check_repo_ssot
from ai_devkit.scaffold import init_repository

REPO_ROOT = Path(__file__).resolve().parents[1]


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True)
    return proc.stdout.strip()


def _clean_env(**extra: str) -> dict[str, str]:
    base = {
        k: v
        for k, v in os.environ.items()
        if k != "CI" and not k.startswith(("GITHUB_", "GITLAB_", "CI_", "AI_DEVKIT_", "DEMO_", "UNI_"))
    }
    base.update(extra)
    return base


class TwoTeamSodUnitTests(unittest.TestCase):
    def test_valid_cross_vendor_and_template_defaults(self):
        good = "AI-Author-Model: gemini\nIndependent-Reviewer: Team-A (claude-opus-4)\nReview-Verdict: APPROVE\n"
        self.assertEqual(mr_hygiene.check_two_team_review_metadata(good, commit_authors=["gemini"]), [])

        # Markdown bullets with Chinese labels and consistent dual AI-Author-Model entries pass.
        dual_ok = (
            "- **作者模型（AI-Author-Model）**：`gemini`\n"
            "- **独立审阅（Independent-Reviewer）**：`<TBD>`\n"
            "- **审阅结论（Review-Verdict）**：`<APPROVE>`\n\n"
            "AI-Author-Model: gemini\n"
        )
        self.assertEqual(two_team_sod.check_two_team_review_metadata(dual_ok, commit_authors=["gemini"]), [])

        # Real PR/MR templates contain markers and pass unfilled in non-strict mode.
        for rel in (
            "ai_devkit/templates/github_pr_default.md.tmpl",
            "ai_devkit/templates/gitlab_mr_default.md.tmpl",
            ".github/PULL_REQUEST_TEMPLATE.md",
        ):
            tpl = (REPO_ROOT / rel).read_text(encoding="utf-8")
            self.assertIn("Independent-Reviewer", tpl, rel)
            self.assertIn("Review-Verdict", tpl, rel)
            self.assertEqual(two_team_sod.check_two_team_review_metadata(tpl, require_verdict=False), [], rel)

    def test_invalid_verdict_placeholders_duplicates_and_conflicts(self):
        self.assertTrue(
            any(
                "invalid" in e
                for e in two_team_sod.check_two_team_review_metadata(
                    "Independent-Reviewer: claude\nReview-Verdict: LGTM\n"
                )
            )
        )
        for ph in ("", "<TBD>", "TBD", "pending", "待评审", "待定", "无", "-", "..."):
            errs = two_team_sod.check_two_team_review_metadata(
                f"Independent-Reviewer: {ph}\nReview-Verdict: APPROVE\n"
            )
            self.assertTrue(any("Independent-Reviewer" in e for e in errs), f"placeholder={ph!r} errs={errs}")

        dup_rev = two_team_sod.check_two_team_review_metadata(
            "Independent-Reviewer: gemini\nIndependent-Reviewer: claude\nReview-Verdict: APPROVE\n"
        )
        self.assertTrue(any("duplicate Independent-Reviewer" in e for e in dup_rev))

        dup_ver = two_team_sod.check_two_team_review_metadata(
            "Independent-Reviewer: claude\nReview-Verdict: REJECT\nReview-Verdict: APPROVE\n"
        )
        self.assertTrue(any("duplicate Review-Verdict" in e for e in dup_ver))

        conflict_only = two_team_sod.check_two_team_review_metadata("AI-Author-Model: gemini\nAI-Author-Model: human\n")
        self.assertEqual(len(conflict_only), 1)
        self.assertIn("conflicting AI-Author-Model", conflict_only[0])

    def test_vendor_family_sod_and_commit_author_crosscheck(self):
        same_family_cases = (
            ("codex", "Team-A (openai gpt-4o)"),
            ("claude", "Team-A (opus-4.5)"),
            ("gemini", "gemini2.5-pro"),
            ("codex", "GPT4o"),
            ("openai", "chatgpt"),
            ("openai", "o3-mini"),
            ("openai", "o4-mini"),
            ("glm", "zhipu-max"),
        )
        for author, reviewer in same_family_cases:
            errs = two_team_sod.check_two_team_review_metadata(
                f"Independent-Reviewer: {reviewer}\nReview-Verdict: APPROVE\n",
                commit_authors=[author],
            )
            self.assertTrue(any("SoD" in e for e in errs), f"{author} vs {reviewer}: {errs}")

        # Spoofed PR body author model is rejected against authoritative commit trailer.
        mismatch = two_team_sod.check_two_team_review_metadata(
            "AI-Author-Model: deepseek\nIndependent-Reviewer: claude\nReview-Verdict: APPROVE\n",
            commit_authors=["gemini"],
        )
        self.assertTrue(any("mismatch" in e for e in mismatch), mismatch)

        # Cross-vendor reviewer passes.
        ok = two_team_sod.check_two_team_review_metadata(
            "AI-Author-Model: deepseek\nIndependent-Reviewer: zhipu glm-4.7\nReview-Verdict: APPROVE\n",
            commit_authors=["deepseek"],
        )
        self.assertEqual(ok, [])

    def test_strict_mode_requirements_and_truthy_env_parsing(self):
        # Missing author model & non-APPROVE verdict fail in strict mode.
        no_auth = two_team_sod.check_two_team_review_metadata(
            "Independent-Reviewer: claude\nReview-Verdict: APPROVE\n",
            require_verdict=True,
        )
        self.assertTrue(any("AI-Author-Model missing" in e for e in no_auth))

        for bad_verdict in ("MINOR_REVISION", "MAJOR_REVISION", "REJECT"):
            errs = two_team_sod.check_two_team_review_metadata(
                f"Independent-Reviewer: claude\nReview-Verdict: {bad_verdict}\n",
                commit_authors=["gemini"],
                require_verdict=True,
            )
            self.assertTrue(any("APPROVE" in e for e in errs), f"{bad_verdict}: {errs}")

        # Truthy values recognized for both AI_DEVKIT_ and <ENV_PREFIX>_.
        cfg = DevKitConfig(repo_root=Path("."), env_prefix="ACME_APP")
        for truthy in ("1", "true", "TRUE", " yes ", "On"):
            self.assertTrue(
                two_team_sod.is_two_team_review_required(cfg, env={"AI_DEVKIT_REQUIRE_TWO_TEAM_REVIEW": truthy}),
                truthy,
            )
            self.assertTrue(
                two_team_sod.is_two_team_review_required(cfg, env={"ACME_APP_REQUIRE_TWO_TEAM_REVIEW": truthy}),
                truthy,
            )
        for falsy in ("", "0", "false", "no", "off"):
            self.assertFalse(
                two_team_sod.is_two_team_review_required(cfg, env={"AI_DEVKIT_REQUIRE_TWO_TEAM_REVIEW": falsy}),
                falsy,
            )

        # Zero hardcoded UNI_ prefix support.
        self.assertFalse(
            two_team_sod.is_two_team_review_required(cfg, env={"UNI_REQUIRE_TWO_TEAM_REVIEW": "1"})
        )
        uni_cfg = DevKitConfig(repo_root=Path("."), env_prefix="UNI")
        self.assertTrue(
            two_team_sod.is_two_team_review_required(uni_cfg, env={"UNI_REQUIRE_TWO_TEAM_REVIEW": "1"})
        )

        # Monotonic fail-closed: falsy env cannot downgrade config true.
        strict_cfg = DevKitConfig(repo_root=Path("."), env_prefix="ACME_APP", require_two_team_review=True)
        self.assertTrue(
            two_team_sod.is_two_team_review_required(strict_cfg, env={"AI_DEVKIT_REQUIRE_TWO_TEAM_REVIEW": "0"})
        )

    def test_config_schema_variants_load_require_two_team_review(self):
        variants = (
            ("gates:\n  require_two_team_review: true\n", True),
            ("gates:\n  options:\n    mr_hygiene:\n      require_two_team_review: on\n", True),
            ("review:\n  require_two_team_review: yes\n", True),
            ("gates:\n  require_two_team_review: false\n", False),
        )
        for yaml_body, expected in variants:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                (root / ".ai-devkit.yml").write_text(yaml_body, encoding="utf-8")
                cfg = load_config(root)
                self.assertEqual(cfg.require_two_team_review, expected, yaml_body)
                self.assertEqual(two_team_sod.is_two_team_review_required(cfg, env={}), expected, yaml_body)


class TwoTeamSodEngineIntegrationTests(unittest.TestCase):
    def _make_repo(self, root: Path, *, forge: str = "github") -> tuple[str, Path]:
        _git(root, "init", "-b", "main")
        _git(root, "config", "user.email", "t@example.org")
        _git(root, "config", "user.name", "Tester")
        init_repository(root, project_name="demo", work_item_prefix="DEMO", forge=forge, with_loader=True)
        _git(root, "add", "-A")
        _git(root, "commit", "-m", "chore: init\n\nAI-Author-Model: gemini\nWork-Item: DEMO-0")
        base_sha = _git(root, "rev-parse", "HEAD")
        _git(root, "checkout", "-b", "feat/two-team")
        (root / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
        _git(root, "add", "app.py")
        _git(root, "commit", "-m", "feat: add value\n\nAI-Author-Model: gemini\nWork-Item: DEMO-1")
        return base_sha, root

    def test_top_level_run_gates_and_cli_enforce_two_team_sod_in_github_pr(self):
        with tempfile.TemporaryDirectory() as tmp:
            base_sha, root = self._make_repo(Path(tmp), forge="github")
            cfg = load_config(root)

            base_pr_env = _clean_env(
                GITHUB_EVENT_NAME="pull_request",
                GITHUB_PR_NUMBER="12",
                GITHUB_PR_BASE_SHA=base_sha,
                AI_DEVKIT_REQUIRE_TWO_TEAM_REVIEW="true",
            )

            negative_bodies = (
                ("Independent-Reviewer: <TBD>\nReview-Verdict: <APPROVE>\n", "placeholder"),
                ("AI-Author-Model: gemini\nIndependent-Reviewer: gemini-2.5-pro\nReview-Verdict: APPROVE\n", "SoD"),
                ("AI-Author-Model: gemini\nIndependent-Reviewer: claude-opus-4\nReview-Verdict: MINOR_REVISION\n", "APPROVE"),
                ("AI-Author-Model: deepseek\nIndependent-Reviewer: claude-opus-4\nReview-Verdict: APPROVE\n", "mismatch"),
            )
            for body, needle in negative_bodies:
                with mock.patch.dict(os.environ, {**base_pr_env, "GITHUB_PR_BODY": body}, clear=True):
                    report = run_gates(cfg, only=["mr_hygiene"])
                self.assertFalse(report["ok"], f"expected fail for {needle}: {report}")
                self.assertIn(needle, report["gates"][0]["why"])

            # CLI integration returns exit code 1 with [AGENT_REPAIR] block on violation.
            out_buf = io.StringIO()
            bad_body = "AI-Author-Model: gemini\nIndependent-Reviewer: gemini\nReview-Verdict: APPROVE\n"
            with (
                mock.patch.dict(os.environ, {**base_pr_env, "GITHUB_PR_BODY": bad_body}, clear=True),
                contextlib.redirect_stdout(out_buf),
            ):
                rc_bad = cli_main(["--repo", str(root), "gates", "--only", "mr_hygiene", "--format", "agent"])
            self.assertEqual(rc_bad, 1)
            self.assertIn("[AGENT_REPAIR]", out_buf.getvalue())
            self.assertIn("rule_id: mr_hygiene", out_buf.getvalue())

            # Positive via GITHUB_PR_BODY.
            good_body = "AI-Author-Model: gemini\nIndependent-Reviewer: Team-A (claude-opus-4)\nReview-Verdict: APPROVE\n"
            with mock.patch.dict(os.environ, {**base_pr_env, "GITHUB_PR_BODY": good_body}, clear=True):
                ok_report = run_gates(cfg, only=["mr_hygiene"])
                self.assertTrue(ok_report["ok"], ok_report)
                self.assertEqual(cli_main(["--repo", str(root), "gates", "--only", "mr_hygiene"]), 0)

            # Positive via GITHUB_EVENT_PATH payload.
            event_file = root / "event.json"
            event_file.write_text(
                json.dumps({"pull_request": {"number": 12, "base": {"sha": base_sha}, "body": good_body}}),
                encoding="utf-8",
            )
            ev_env = _clean_env(
                GITHUB_EVENT_NAME="pull_request",
                GITHUB_EVENT_PATH=str(event_file),
                AI_DEVKIT_REQUIRE_TWO_TEAM_REVIEW="yes",
            )
            with mock.patch.dict(os.environ, ev_env, clear=True):
                self.assertTrue(run_gates(cfg, only=["mr_hygiene"])["ok"])

            # Strict template marker enforcement inside PR context.
            pr_tpl_path = root / ".github" / "PULL_REQUEST_TEMPLATE.md"
            pr_tpl_path.write_text("Risk Tier Proof of Work Work-Item\n", encoding="utf-8")
            with mock.patch.dict(os.environ, {**base_pr_env, "GITHUB_PR_BODY": good_body}, clear=True):
                tpl_report = run_gates(cfg, only=["mr_hygiene"])
            self.assertFalse(tpl_report["ok"])
            self.assertIn("Independent-Reviewer", tpl_report["gates"][0]["why"])

    def test_top_level_run_gates_gitlab_mr_prefixed_env_and_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            base_sha, root = self._make_repo(Path(tmp), forge="gitlab")
            cfg = load_config(root)
            prefix = cfg.env_prefix

            gl_env = _clean_env(
                CI_MERGE_REQUEST_IID="7",
                CI_MERGE_REQUEST_DIFF_BASE_SHA=base_sha,
                **{f"{prefix}_REQUIRE_TWO_TEAM_REVIEW": "on"},
            )
            with mock.patch.dict(os.environ, {**gl_env, "CI_MERGE_REQUEST_DESCRIPTION": ""}, clear=True):
                fail_rep = run_gates(cfg, only=["mr_hygiene"])
            self.assertFalse(fail_rep["ok"])
            self.assertIn("Independent-Reviewer", fail_rep["gates"][0]["why"])

            good_desc = "AI-Author-Model: gemini\nIndependent-Reviewer: claude\nReview-Verdict: APPROVE\n"
            with mock.patch.dict(os.environ, {**gl_env, "CI_MERGE_REQUEST_DESCRIPTION": good_desc}, clear=True):
                pass_rep = run_gates(cfg, only=["mr_hygiene"])
            self.assertTrue(pass_rep["ok"], pass_rep)

            # Config-driven strict enforcement without env vars.
            cfg.require_two_team_review = True
            cfg_env = _clean_env(
                CI_MERGE_REQUEST_IID="7",
                CI_MERGE_REQUEST_DIFF_BASE_SHA=base_sha,
                CI_MERGE_REQUEST_DESCRIPTION="AI-Author-Model: gemini\nIndependent-Reviewer: gemini\nReview-Verdict: APPROVE\n",
            )
            with mock.patch.dict(os.environ, cfg_env, clear=True):
                cfg_fail = run_gates(cfg, only=["mr_hygiene"])
            self.assertFalse(cfg_fail["ok"])
            self.assertIn("SoD", cfg_fail["gates"][0]["why"])

    def test_strict_two_team_only_enforced_inside_pr_mr_context(self):
        with tempfile.TemporaryDirectory() as tmp:
            base_sha, root = self._make_repo(Path(tmp), forge="github")
            cfg = load_config(root)
            cfg.require_two_team_review = True
            prefix = cfg.env_prefix

            shared_strict = {
                "AI_DEVKIT_REQUIRE_TWO_TEAM_REVIEW": "1",
                f"{prefix}_REQUIRE_TWO_TEAM_REVIEW": "yes",
                "AI_DEVKIT_BASE_REF": base_sha,
            }
            for label, extra in (
                ("push_main", {"GITHUB_EVENT_NAME": "push", "GITHUB_REF_NAME": "main"}),
                ("workflow_dispatch", {"GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_REF_NAME": "main"}),
                ("merge_group", {"GITHUB_EVENT_NAME": "merge_group", "GITHUB_REF_NAME": "gh-readonly-queue/main/pr-12"}),
                ("local_clean", {}),
            ):
                with mock.patch.dict(os.environ, _clean_env(**shared_strict, **extra), clear=True):
                    rep = run_gates(cfg, only=["mr_hygiene"])
                self.assertTrue(rep["ok"], f"{label} should not fail strict two-team gate: {rep}")

    def test_non_strict_pr_expand_contract_behavior(self):
        with tempfile.TemporaryDirectory() as tmp:
            base_sha, root = self._make_repo(Path(tmp), forge="github")
            cfg = load_config(root)
            base_pr_env = _clean_env(
                GITHUB_EVENT_NAME="pull_request",
                GITHUB_PR_NUMBER="12",
                GITHUB_PR_BASE_SHA=base_sha,
            )

            # Unfilled template passes when strict mode is OFF.
            unfilled = (root / ".github" / "PULL_REQUEST_TEMPLATE.md").read_text(encoding="utf-8")
            with mock.patch.dict(os.environ, {**base_pr_env, "GITHUB_PR_BODY": unfilled}, clear=True):
                self.assertTrue(run_gates(cfg, only=["mr_hygiene"])["ok"])

            # Cross-vendor MINOR_REVISION passes when strict mode is OFF.
            minor = "AI-Author-Model: gemini\nIndependent-Reviewer: claude\nReview-Verdict: MINOR_REVISION\n"
            with mock.patch.dict(os.environ, {**base_pr_env, "GITHUB_PR_BODY": minor}, clear=True):
                self.assertTrue(run_gates(cfg, only=["mr_hygiene"])["ok"])

            # Same-vendor reviewer still fails SoD when populated.
            same = "AI-Author-Model: gemini\nIndependent-Reviewer: gemini\nReview-Verdict: APPROVE\n"
            with mock.patch.dict(os.environ, {**base_pr_env, "GITHUB_PR_BODY": same}, clear=True):
                rep = run_gates(cfg, only=["mr_hygiene"])
            self.assertFalse(rep["ok"])
            self.assertIn("SoD", rep["gates"][0]["why"])


class PrHygieneWorkflowAndOnboardTests(unittest.TestCase):
    def test_pr_hygiene_template_parity_and_security_guards(self):
        raw = (REPO_ROOT / "ai_devkit" / "templates" / "github_pr_hygiene.yml.tmpl").read_text(encoding="utf-8")
        rendered = raw.format(default_branch="main", github_runner="ubuntu-latest")
        live = (REPO_ROOT / ".github" / "workflows" / "pr-hygiene.yml").read_text(encoding="utf-8")
        self.assertEqual(rendered, live)
        for needle in (
            "pull_request:",
            "types: [edited]",
            "merge_group:",
            "github.event_name == 'merge_group' || github.event.pull_request.head.repo.full_name == github.repository",
            "ref: main",
            "fetch-depth: 0",
            "_assert_outside_ws",
            "PYTHONSAFEPATH=1",
            "trusted-ai-devkit",
            "rm -rf .ai-devkit.yml .ai-devkit.yaml .ai-devkit.json",
            "ai_devkit.__file__",
            "tools/ci/_devkit_loader.py --ensure",
            "AI_DEVKIT_ALLOW_DEV_VERSION",
            "AI_DEVKIT_REQUIRE_TWO_TEAM_REVIEW",
            "python -P -m ai_devkit gates --only mr_hygiene --format agent",
        ):
            self.assertIn(needle, live)
        self.assertNotIn("PYTHONPATH=${PWD}", live)
        self.assertNotIn("UNI_", live)
        for run_block in re.findall(r"run:\s*\|?\n((?:[ ]{10,}.*\n)+)", live):
            self.assertNotIn("${{ github.event.", run_block)

    def test_scaffold_and_onboard_check_for_github_dual_and_gitlab(self):
        with tempfile.TemporaryDirectory() as tmp:
            gh_root = Path(tmp) / "gh"
            init_repository(gh_root, project_name="gh-app", forge="github")
            wf = gh_root / ".github" / "workflows" / "pr-hygiene.yml"
            self.assertTrue(wf.is_file())
            self.assertIn("require_two_team_review: false", (gh_root / ".ai-devkit.yml").read_text(encoding="utf-8"))
            cfg_gh = load_config(gh_root)
            ssot = {item["check"]: item for item in check_repo_ssot(cfg_gh)}
            self.assertEqual(ssot["github_pr_hygiene_workflow"]["status"], "PASS")

            # Missing workflow -> WARN when non-strict, FAIL when strict.
            wf.unlink()
            ssot_warn = {item["check"]: item for item in check_repo_ssot(cfg_gh)}
            self.assertEqual(ssot_warn["github_pr_hygiene_workflow"]["status"], "WARN")
            cfg_gh.require_two_team_review = True
            ssot_fail = {item["check"]: item for item in check_repo_ssot(cfg_gh)}
            self.assertEqual(ssot_fail["github_pr_hygiene_workflow"]["status"], "FAIL")

            # Missing fetch-depth: 0 -> FAIL when strict.
            wf.write_text(
                "on:\n  pull_request:\n    types: [edited]\n  merge_group:\njobs:\n  x:\n    steps:\n      - run: mr_hygiene\n",
                encoding="utf-8",
            )
            ssot_shallow = {item["check"]: item for item in check_repo_ssot(cfg_gh)}
            self.assertEqual(ssot_shallow["github_pr_hygiene_workflow"]["status"], "FAIL")
            self.assertIn("fetch-depth: 0", ssot_shallow["github_pr_hygiene_workflow"]["detail"])

            # Dual forge scaffolds both templates & pr-hygiene workflow.
            dual_root = Path(tmp) / "dual"
            init_repository(dual_root, project_name="dual-app", forge="dual")
            self.assertTrue((dual_root / ".github" / "workflows" / "pr-hygiene.yml").is_file())
            self.assertIn("Independent-Reviewer", (dual_root / ".github" / "PULL_REQUEST_TEMPLATE.md").read_text(encoding="utf-8"))
            self.assertIn("Independent-Reviewer", (dual_root / ".gitlab" / "merge_request_templates" / "Default.md").read_text(encoding="utf-8"))

            # Pure GitLab repo does not scaffold pr-hygiene.yml and skips the GitHub workflow check.
            gl_root = Path(tmp) / "gl"
            init_repository(gl_root, project_name="gl-app", forge="gitlab")
            self.assertFalse((gl_root / ".github" / "workflows" / "pr-hygiene.yml").exists())
            ssot_gl = {item["check"]: item for item in check_repo_ssot(load_config(gl_root))}
            self.assertNotIn("github_pr_hygiene_workflow", ssot_gl)

    def test_zero_uni_prefix_hardcoding_in_upstream_package(self):
        hits: list[str] = []
        leak_re = re.compile(r"uni_|uni-ai-", re.I)
        for base in (REPO_ROOT / "ai_devkit", REPO_ROOT / "deploy"):
            if not base.is_dir():
                continue
            for fp in base.rglob("*"):
                if not fp.is_file() or "__pycache__" in fp.parts:
                    continue
                txt = fp.read_text(encoding="utf-8", errors="ignore")
                if leak_re.search(txt):
                    hits.append(str(fp.relative_to(REPO_ROOT)))
        self.assertEqual(hits, [], f"Found forbidden uni_/uni-ai- hardcoding in: {hits}")


if __name__ == "__main__":
    unittest.main()
