"""Unit and integration tests for Issue #34: 4 Profiles, Schema v2.5, Cockpit v2, pr-hygiene loader & v2.5.0."""
from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from ai_devkit import __version__
from ai_devkit.ci.merge_queue import parse_ai_review_p1_count
from ai_devkit.ci.mr_review_render import render_review_cockpit
from ai_devkit.config import DevKitConfig, load_config
from ai_devkit.onboard import check_profile_readiness
from ai_devkit.scaffold import init_repository

REPO_ROOT = Path(__file__).resolve().parents[1]


class ProfilesSchemaAndCockpitV2Tests(unittest.TestCase):
    def test_four_profiles_and_l3_alias_and_stacks(self) -> None:
        cases = (
            ("l2", False, False, False, False, False, False, False),
            ("l3-lite", False, True, True, False, False, False, False),
            ("l3-full", True, True, True, True, True, True, False),
            ("l4-multica", True, True, True, True, True, True, True),
        )
        for profile, want_l3, two_team, rsha, strict_id, auto_t2, ti, ap in cases:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                res = init_repository(root, forge="github", profile=profile, stacks=["typescript", "python"])
                self.assertEqual(res["profile"], profile)
                self.assertEqual(res["stacks"], ["typescript", "python"])
                self.assertEqual(res["l3"], want_l3)
                cfg = load_config(root)
                self.assertEqual(cfg.project_profile, profile)
                self.assertEqual(cfg.project_stacks, ("typescript", "python"))
                self.assertEqual(cfg.ci_test_command, "npm test")
                self.assertEqual(cfg.require_two_team_review, two_team)
                self.assertEqual(cfg.require_reviewed_sha, rsha)
                self.assertEqual(cfg.strict_reviewer_identity, strict_id)
                self.assertEqual(cfg.auto_tier2_two_team, auto_t2)
                self.assertEqual(cfg.require_test_integrity, ti)
                self.assertEqual(cfg.require_allowed_paths, ap)
                self.assertEqual((root / ".github" / "workflows" / "two-team-review.yml").is_file(), want_l3)

                ready = check_profile_readiness(cfg, profile)
                fails = [r for r in ready if r["status"] == "FAIL"]
                if profile == "l4-multica":
                    # multica.url is intentionally unset in fresh scaffold
                    self.assertEqual([r["check"] for r in fails], ["profile_l4_multica_url"])
                else:
                    self.assertEqual(fails, [], f"{profile} readiness failed: {fails}")

        # Legacy --l3 alias maps cleanly to l3-full
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            res = init_repository(root, forge="github", l3=True, stacks=["go"])
            self.assertEqual(res["profile"], "l3-full")
            self.assertTrue(res["l3"])
            cfg = load_config(root)
            self.assertEqual(cfg.ci_test_command, "go test ./...")

    def test_schema_v25_web_smoke_legacy_normalization(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".ai-devkit.yml").write_text(
                "\n".join(
                    [
                        "ci:",
                        '  frontend_dir: "apps/web"',
                        '  frontend_routes: ["/", "/login"]',
                        '  qa_marker: "<!-- custom-qa -->"',
                        '  lint_command: "ruff check ."',
                        '  typecheck_command: "mypy ai_devkit"',
                        '  build_command: "python -m build"',
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            cfg = load_config(root)
            self.assertEqual(cfg.ci_lint_command, "ruff check .")
            self.assertEqual(cfg.ci_typecheck_command, "mypy ai_devkit")
            self.assertEqual(cfg.ci_build_command, "python -m build")
            self.assertEqual(cfg.ci_web_smoke["dir"], "apps/web")
            self.assertEqual(cfg.ci_web_smoke["routes"], ["/", "/login"])
            self.assertEqual(cfg.ci_web_smoke["marker"], "<!-- custom-qa -->")

    def test_cockpit_v2_compact_first_screen_and_parser_compat(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = DevKitConfig(repo_root=Path(tmp))
            md = render_review_cockpit(
                cfg,
                tier="Tier-2",
                work_item="DEVKIT-34",
                author_model="codex",
                reviewer_model="claude",
                logic=[{"path": f"src/m{i}.py", "added": 10, "deleted": 2} for i in range(6)],
                mechanical=[{"path": "tests/test_m.py", "added": 20, "deleted": 0}],
                area_counts={"src": 6, "tests": 1},
                p1_findings=[],
                tier3_questions=[],
                status="completed",
                commit_sha="a" * 40,
                coverage="1 chunk(s), 0 omitted",
                delta_summary="`+80/-12` (since `bbbbbbbb`)",
                scope_summary="OK",
                previous_p1_closed=2,
                forge="github",
            )
            self.assertIn("<details>", md)
            first_screen = md.split("<details>", 1)[0].splitlines()
            self.assertLessEqual(len(first_screen), 25, f"first screen too tall: {len(first_screen)} lines")
            self.assertIn("Delta & Scope", md)
            self.assertIn("since `bbbbbbbb`", md)
            self.assertIn("Scope: OK", md)
            self.assertIn("已闭环 **2** 项历史 P1", md)
            self.assertEqual(parse_ai_review_p1_count(cfg, [{"body": md}]), 0)

    def test_pr_hygiene_loader_exports_devkit_path_and_v250_clean(self) -> None:
        tmpl = (REPO_ROOT / "ai_devkit" / "templates" / "github_pr_hygiene.yml.tmpl").read_text(encoding="utf-8")
        live = (REPO_ROOT / ".github" / "workflows" / "pr-hygiene.yml").read_text(encoding="utf-8")
        for text in (tmpl, live):
            self.assertIn("tools/ci/_devkit_loader.py --ensure --print-path", text)
            self.assertIn('echo "AI_DEVKIT_PATH=', text)
            self.assertIn('echo "PYTHONPATH=', text)
        self.assertEqual(tmpl.format(default_branch="main", github_runner="ubuntu-latest"), live)
        self.assertEqual(__version__, "2.5.2")


if __name__ == "__main__":
    unittest.main()
