"""Unit & integration tests for configurable `review.skip_paths` (build-artifact exclusion + Tier-3 guard)."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from ai_devkit.ci import mr_review, mr_review_context, mr_review_render
from ai_devkit.config import DevKitConfig, load_config


class ReviewSkipPathsTests(unittest.TestCase):
    def test_load_config_parses_review_skip_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".ai-devkit.yml").write_text(
                "\n".join(
                    [
                        "project:",
                        '  name: "demo"',
                        "review:",
                        '  skip_paths: ["src/ui/assets/", "web/dist", "**/*.generated.ts"]',
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            cfg = load_config(root)
            self.assertEqual(cfg.review_skip_paths, ("src/ui/assets/", "web/dist", "**/*.generated.ts"))

    def test_pattern_matching_boundaries_and_overly_broad_rejection(self) -> None:
        skips = ("src/ui/assets/", "dist", "src/gen/schema.ts", "web/**/*.bundle.js", "*", "**", "..", "src/../etc")
        self.assertTrue(mr_review_render._should_skip_review("src/ui/assets/os-chunk-IntelView.js", skips))
        self.assertTrue(mr_review_render._should_skip_review("src/ui/assets/sub/os.css", skips))
        self.assertFalse(mr_review_render._should_skip_review("src/ui/assets2/foo.js", skips))
        self.assertTrue(mr_review_render._should_skip_review("dist/app.js", skips))
        self.assertFalse(mr_review_render._should_skip_review("dist2/app.js", skips))
        self.assertTrue(mr_review_render._should_skip_review("src/gen/schema.ts", skips))
        self.assertTrue(mr_review_render._should_skip_review("web/pkg/vendor.bundle.js", skips))
        # Overly broad patterns (`*`, `**`) and traversal (`..`) are rejected fail-closed.
        self.assertFalse(mr_review_render._should_skip_review("src/core/engine.ts", skips))
        self.assertFalse(mr_review_render._should_skip_review("src/ui/assets/../broker.ts", skips))

    def test_build_skip_review_fn_never_blinds_tier3_or_immutable_judge_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = DevKitConfig(
                repo_root=Path(tmp),
                tier3_patterns=("src/broker.ts", "src/security/", ".github/workflows/"),
                immutable_judge_paths=("tools/gates/", "scripts/check-ratchet.ts"),
                review_skip_paths=("src/", "tools/", "scripts/", ".github/", "*"),
            )
            skip_fn = mr_review_render.build_skip_review_fn(cfg)
            # Non-Tier-3 build assets under src/ ARE skipped
            self.assertTrue(skip_fn("src/ui/assets/os.js"))
            # Tier-3 kernel/security/workflow/auth paths are NEVER blinded by review.skip_paths
            self.assertFalse(skip_fn("src/broker.ts"))
            self.assertFalse(skip_fn("src/security/proxy.ts"))
            self.assertFalse(skip_fn("src/auth/login.ts"))
            self.assertFalse(skip_fn(".github/workflows/ci.yml"))
            # Immutable judge paths are NEVER blinded by review.skip_paths
            self.assertFalse(skip_fn("tools/gates/check.py"))
            self.assertFalse(skip_fn("scripts/check-ratchet.ts"))
            # Built-in lockfiles remain skipped from LLM diff chunks
            self.assertTrue(skip_fn("package-lock.json"))

    def test_group_changes_and_pack_review_chunks_reclassify_and_prevent_omission(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = DevKitConfig(
                repo_root=Path(tmp),
                review_skip_paths=("src/ui/assets/",),
            )
            skip_fn = mr_review_render.build_skip_review_fn(cfg)
            numstat = [
                "10\t2\tsrc/app.ts",
                "1200\t800\tsrc/ui/assets/os-chunk-vendor-deckgl.js",
                "300\t100\tsrc/ui/assets/os.css",
            ]
            logic, mechanical, area_counts = mr_review_render.group_changes(numstat, skip_fn=skip_fn)
            self.assertEqual([x["path"] for x in logic], ["src/app.ts"])
            self.assertEqual(
                [x["path"] for x in mechanical],
                ["src/ui/assets/os-chunk-vendor-deckgl.js", "src/ui/assets/os.css"],
            )
            self.assertEqual(area_counts, {"src": 3})

            big_bundle = "diff --git a/src/ui/assets/os-chunk-vendor-deckgl.js b/src/ui/assets/os-chunk-vendor-deckgl.js\n+" + ("x" * 20000) + "\n"
            small_src_1 = "diff --git a/src/a.ts b/src/a.ts\n+export const a = 1;\n"
            small_src_2 = "diff --git a/src/b.ts b/src/b.ts\n+export const b = 2;\n"
            file_diffs = [
                ("src/ui/assets/os-chunk-vendor-deckgl.js", big_bundle),
                ("src/a.ts", small_src_1),
                ("src/b.ts", small_src_2),
            ]
            # Without skip_paths, huge bundle eats the 1-chunk budget and omits real source files.
            _, omitted_without = mr_review_context.pack_review_chunks(
                file_diffs, chunk_limit=8000, max_chunks=1, skip_fn=mr_review_render._should_skip_review
            )
            self.assertEqual(omitted_without, ["src/a.ts", "src/b.ts"])
            # With skip_paths, bundle is excluded and both source files pack cleanly with 0 omitted.
            packed_with, omitted_with = mr_review_context.pack_review_chunks(
                file_diffs, chunk_limit=8000, max_chunks=1, skip_fn=skip_fn
            )
            self.assertEqual(omitted_with, [])
            self.assertEqual(len(packed_with), 1)
            self.assertEqual(packed_with[0]["files"], ["src/a.ts", "src/b.ts"])

            # chunk_diff_by_file also respects skip_paths
            legacy_chunks = mr_review_render.chunk_diff_by_file(
                big_bundle + "\n" + small_src_1, chunk_limit=8000, max_chunks=2, skip_paths=("src/ui/assets/",)
            )
            self.assertEqual(len(legacy_chunks), 1)
            self.assertNotIn("os-chunk-vendor-deckgl.js", legacy_chunks[0])
            self.assertIn("src/a.ts", legacy_chunks[0])

    def test_run_mr_review_skips_configured_build_artifacts_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subprocess.run(["git", "init", "-b", "main"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "Dev"], cwd=root, check=True, capture_output=True)
            (root / ".ai-devkit.yml").write_text(
                "project:\n  name: demo\nreview:\n  skip_paths: ['src/ui/assets/']\n",
                encoding="utf-8",
            )
            (root / "src").mkdir()
            (root / "src" / "app.ts").write_text("export const x = 1;\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=root, check=True, capture_output=True)
            base_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()

            (root / "src" / "ui" / "assets").mkdir(parents=True)
            (root / "src" / "ui" / "assets" / "os.js").write_text("minified=" + ("z" * 60000) + "\n", encoding="utf-8")
            (root / "src" / "app.ts").write_text("export const x = 2;\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=root, check=True, capture_output=True)
            subprocess.run(
                ["git", "commit", "-m", "feat: update app and bundle\n\nAI-Author-Model: gemini\nWork-Item: DEMO-1"],
                cwd=root,
                check=True,
                capture_output=True,
            )

            cfg = load_config(root)
            seen_chunks: list[str] = []

            def _fake_reviewer(**kwargs: object) -> dict[str, object]:
                seen_chunks.append(str(kwargs.get("diff_chunk") or ""))
                return {
                    "status": "completed",
                    "p1_findings": [],
                    "spot_checks": [],
                    "reverse_questions": [],
                    "tier3_questions": [],
                    "summary": "clean",
                }

            art_file = root / "out" / "review.json"
            with mock.patch.object(mr_review, "call_openai_compatible_reviewer", side_effect=_fake_reviewer):
                md, meta = mr_review.run_mr_review(
                    cfg,
                    base_ref=base_sha,
                    forge="github",
                    artifact_path=str(art_file),
                    env={
                        "AI_REVIEW_API_BASE": "https://reviewer.example/v1",
                        "AI_REVIEW_API_KEY": "sk-test",
                        "AI_REVIEW_MODEL": "deepseek-flash",
                        "AI_REVIEW_MAX_CHUNKS": "1",
                        "AI_REVIEW_CHUNK_CHARS": "12000",
                    },
                )
            self.assertEqual(meta["status"], "completed")
            self.assertEqual(meta["omitted_files_count"], 0)
            self.assertEqual(meta["skipped_files_count"], 1)
            self.assertIn("1 chunk(s), 0 omitted, 1 skipped", meta["coverage"])
            self.assertEqual(len(seen_chunks), 1)
            self.assertIn("src/app.ts", seen_chunks[0])
            self.assertNotIn("src/ui/assets/os.js", seen_chunks[0])
            self.assertIn("逻辑 1 / 机械 1", md)
            art = json.loads(art_file.read_text(encoding="utf-8"))
            self.assertEqual(art["review"]["skipped_files_count"], 1)
            self.assertEqual(art["review"]["omitted_files_count"], 0)

    def test_resolve_review_budgets_honors_config_headroom_and_env_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            small_cfg = DevKitConfig(repo_root=Path(tmp), chunk_char_limit=18000, max_chunks=6)
            # Legacy small defaults never shrink large-context model headroom.
            self.assertEqual(
                mr_review_context.resolve_review_budgets("deepseek-flash", cfg=small_cfg, env={}),
                (45_000, 8),
            )
            # Larger explicit config values scale up within safety clamps.
            large_cfg = DevKitConfig(repo_root=Path(tmp), chunk_char_limit=60000, max_chunks=12)
            self.assertEqual(
                mr_review_context.resolve_review_budgets("deepseek-flash", cfg=large_cfg, env={}),
                (60_000, 12),
            )
            # Explicit env vars still take precedence and remain clamped.
            self.assertEqual(
                mr_review_context.resolve_review_budgets(
                    "deepseek-flash",
                    cfg=large_cfg,
                    env={"AI_REVIEW_CHUNK_CHARS": "200000", "AI_REVIEW_MAX_CHUNKS": "99"},
                ),
                (120_000, 16),
            )


if __name__ == "__main__":
    unittest.main()
