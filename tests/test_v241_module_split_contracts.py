"""Contract tests for Issue #21: zero-breakage Top-4 module split Facades, line budgets & 0 SCC."""
from __future__ import annotations

from pathlib import Path
import unittest

from ai_devkit import config, config_defaults, config_schema, config_yaml
from ai_devkit.ci import (
    github_health_radar,
    github_merge_queue,
    merge_queue,
    mq_policy,
    mr_review,
    mr_review_llm,
    mr_review_render,
)
from ai_devkit.forge import github, github_artifacts, github_models, github_transport
from ai_devkit.gates import py_cycles

REPO_ROOT = Path(__file__).resolve().parents[1]

SPLIT_MODULES = (
    "ai_devkit/config.py",
    "ai_devkit/config_defaults.py",
    "ai_devkit/config_yaml.py",
    "ai_devkit/config_schema.py",
    "ai_devkit/ci/mr_review.py",
    "ai_devkit/ci/mr_review_llm.py",
    "ai_devkit/ci/mr_review_render.py",
    "ai_devkit/forge/github.py",
    "ai_devkit/forge/github_models.py",
    "ai_devkit/forge/github_transport.py",
    "ai_devkit/forge/github_artifacts.py",
    "ai_devkit/ci/mq_policy.py",
    "ai_devkit/ci/merge_queue.py",
    "ai_devkit/ci/github_health_radar.py",
    "ai_devkit/ci/github_merge_queue.py",
)


class ModuleSplitContractsTests(unittest.TestCase):
    def test_all_split_modules_within_550_lines(self):
        over: list[str] = []
        for rel in SPLIT_MODULES:
            n = len((REPO_ROOT / rel).read_text(encoding="utf-8").splitlines())
            if n > 550:
                over.append(f"{rel}: {n}L > 550L")
        self.assertEqual(over, [], f"Split modules exceeded 550L budget: {over}")

    def test_zero_python_scc_cycles(self):
        cfg = config.load_config(REPO_ROOT)
        ok, msg = py_cycles.check(cfg)
        self.assertTrue(ok, msg)

    def test_facade_reexports_identity_preserved(self):
        # config facade
        for name in (
            "CONFIG_FILENAMES",
            "DEFAULT_TIER3_PATTERNS",
            "DEFAULT_TIER3_LOCKFILES",
            "DEFAULT_TIER3_TEXT_KEYWORDS",
            "DEFAULT_TIER2_PREFIXES",
            "DEFAULT_GATES",
            "DEFAULT_REQUIRED_SKILLS",
            "DEFAULT_IMMUTABLE_JUDGE_PATHS",
            "_parse_bool_flag",
        ):
            self.assertIs(getattr(config, name), getattr(config_defaults, name), f"config.{name}")
        for name in ("parse_simple_yaml", "get_env"):
            self.assertIs(getattr(config, name), getattr(config_yaml, name), f"config.{name}")
        self.assertIs(config.DevKitConfig, config_schema.DevKitConfig)
        self.assertTrue(callable(config.find_repo_root))
        self.assertTrue(callable(config.load_config))

        # mr_review facade
        for name in (
            "normalize_model_family",
            "select_heterogeneous_model",
            "select_reviewer_backend",
            "is_strict_cross_family_review",
            "call_openai_compatible_reviewer",
            "_strip_markdown_json_fence",
            "_reviewer_error",
            "_normalize_p1_finding",
        ):
            self.assertIs(getattr(mr_review, name), getattr(mr_review_llm, name), f"mr_review.{name}")
        for name in (
            "MECHANICAL_PREFIXES",
            "MECHANICAL_SUFFIXES",
            "SKIP_REVIEW_BASENAMES",
            "SKIP_REVIEW_SUFFIXES",
            "group_changes",
            "_should_skip_review",
            "_file_priority",
            "chunk_diff_by_file",
            "render_review_cockpit",
            "_write_review_artifact",
        ):
            self.assertIs(getattr(mr_review, name), getattr(mr_review_render, name), f"mr_review.{name}")

        # github facade
        for name in (
            "API_VERSION",
            "DEFAULT_GITHUB_API",
            "DEFAULT_IGNORE_CHECK_PREFIXES",
            "is_github_bot",
            "permission_to_access_level",
            "normalize_pr",
            "_aggregate_check_runs",
        ):
            self.assertIs(getattr(github, name), getattr(github_models, name), f"github.{name}")
        self.assertTrue(issubclass(github.GitHubClient, github_transport._GitHubTransportMixin))
        self.assertTrue(issubclass(github.GitHubClient, github_artifacts._GitHubArtifactsMixin))

        # merge_queue & github_merge_queue facades
        for name in (
            "classify_mr_tier",
            "env_truthy",
            "parse_ai_review_p1_count",
            "verify_human_upvote",
            "verify_human_label_actor",
            "verify_tier3_label_actor",
            "evaluate_mr_candidate",
        ):
            self.assertIs(getattr(merge_queue, name), getattr(mq_policy, name), f"merge_queue.{name}")
            self.assertIs(getattr(github_merge_queue, name), getattr(mq_policy, name), f"github_merge_queue.{name}")
        for name in (
            "SLASH_CMD_RE",
            "AI_CONFLICT_LABEL",
            "FIXING_LABEL",
            "FIX_FAILED_LABEL",
            "WATCHDOG_MARKER_PREFIX",
            "DISPATCH_MARKER_RE",
            "check_fixing_watchdog",
            "run_github_health_radar",
            "handle_slash_command",
        ):
            self.assertIs(getattr(github_merge_queue, name), getattr(github_health_radar, name), f"gh_mq.{name}")


if __name__ == "__main__":
    unittest.main()
