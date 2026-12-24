"""Validation tests for self-hosted GitLab CI/CD Components Catalog (`deploy/gitlab-components/`)."""
from __future__ import annotations

from pathlib import Path
import re
import unittest

from ai_devkit.config_yaml import parse_simple_yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
CATALOG_DIR = REPO_ROOT / "deploy" / "gitlab-components"
TEMPLATES_DIR = CATALOG_DIR / "templates"
EXAMPLES_DIR = CATALOG_DIR / "examples"

EXPECTED_COMPONENTS = (
    "conflict-fast-fail",
    "mechanical-gates-and-secrets",
    "two-team-independent-review",
    "multica-notify",
)
VALID_INPUT_TYPES = frozenset({"string", "boolean", "number", "array"})
EXPECTED_GITLEAKS_SHA = "fa0500f6b7e41d28791ebc680f5dd9899cd42b58629218a5f041efa899151a8e"


def _split_component_doc(text: str) -> tuple[str, str]:
    parts = re.split(r"(?m)^---\s*$", text, maxsplit=1)
    if len(parts) != 2:
        return "", ""
    return parts[0].strip(), parts[1].strip()


class GitLabCiComponentsCatalogTests(unittest.TestCase):
    def test_all_four_components_exist_with_typed_spec_inputs_and_valid_interpolation(self) -> None:
        for name in EXPECTED_COMPONENTS:
            fp = TEMPLATES_DIR / f"{name}.yml"
            self.assertTrue(fp.is_file(), f"Missing component template: {fp}")
            raw = fp.read_text(encoding="utf-8")
            spec_raw, body_raw = _split_component_doc(raw)
            self.assertTrue(spec_raw, f"{name}.yml missing spec header before ---")
            self.assertTrue(body_raw, f"{name}.yml missing job body after ---")

            spec_doc = parse_simple_yaml(spec_raw)
            inputs = (spec_doc.get("spec") or {}).get("inputs")
            self.assertIsInstance(inputs, dict, f"{name}.yml spec.inputs must be a mapping")
            self.assertGreaterEqual(len(inputs), 5, f"{name}.yml should expose typed inputs")

            self.assertIn("image", inputs, f"{name}.yml must declare required image input")
            self.assertNotIn("python:3.12-slim", raw, f"{name}.yml must not default to stock python:3.12-slim")
            for inp_name, meta in inputs.items():
                self.assertIsInstance(meta, dict, f"{name}.yml input {inp_name!r} must be a mapping")
                inp_type = str(meta.get("type") or "").strip()
                self.assertIn(inp_type, VALID_INPUT_TYPES, f"{name}.yml input {inp_name!r} has invalid type {inp_type!r}")
                if inp_name == "image":
                    self.assertNotIn("default", meta, f"{name}.yml image input must be required (no unsafe stock default)")
                    self.assertTrue(str(meta.get("description") or "").strip(), f"{name}.yml image input needs description")
                else:
                    self.assertIn("default", meta, f"{name}.yml input {inp_name!r} must define a default")

            # Every referenced $[[ inputs.<k> ]] must be declared in spec.inputs.
            referenced = set(re.findall(r"\$\[\[\s*inputs\.([A-Za-z0-9_]+)\s*\]\]", body_raw))
            self.assertTrue(referenced, f"{name}.yml must interpolate declared inputs")
            undeclared = referenced - set(inputs.keys())
            self.assertEqual(undeclared, set(), f"{name}.yml references undeclared inputs: {undeclared}")

            # GitLab CI lint guard: never mix top-level `when:` with `rules:` in the same job.
            job_blocks = re.split(r"(?m)^(?=(?:['\"][^'\"]+['\"]|[A-Za-z0-9_.-]+):\s*$)", body_raw)
            for blk in job_blocks:
                if not blk.strip():
                    continue
                has_rules = bool(re.search(r"(?m)^  rules:\s*$", blk))
                has_top_when = bool(re.search(r"(?m)^  when:\s*\S+", blk))
                self.assertFalse(has_rules and has_top_when, f"{name}.yml mixes top-level when: with rules:\n{blk[:200]}")

            # Supply-chain guard: never interpolate $[[ inputs.* ]] directly inside shell script lines.
            in_script = False
            for line in body_raw.splitlines():
                if re.match(r"^  script:\s*$", line):
                    in_script = True
                    continue
                if in_script and re.match(r"^(?:[A-Za-z0-9_.\"'-]+:|  [a-z_]+:)", line):
                    in_script = False
                if in_script:
                    self.assertNotIn("$[[ inputs.", line, f"{name}.yml interpolates input inside script: {line}")

    def test_component_security_invariants_and_cli_commands(self) -> None:
        cff = (TEMPLATES_DIR / "conflict-fast-fail.yml").read_text(encoding="utf-8")
        self.assertIn("command -v git", cff)
        self.assertIn("python3 -c 'import ai_devkit'", cff)
        self.assertIn("python3 -m ai_devkit ci conflict-fast-fail", cff)
        self.assertIn('CI_PIPELINE_SOURCE == "merge_request_event"', cff)

        gates = (TEMPLATES_DIR / "mechanical-gates-and-secrets.yml").read_text(encoding="utf-8")
        for needle in (
            "AI_DEVKIT_ALLOW_DEV_VERSION",
            "python3 -m ai_devkit gates --format agent",
            "python3 -m ai_devkit onboard --skip-gates",
            "python3 -m ai_devkit ci rebase-reuse --forge gitlab --plan",
            EXPECTED_GITLEAKS_SHA,
            "sha256sum -c -",
            "CI_MERGE_REQUEST_DIFF_BASE_SHA",
        ):
            self.assertIn(needle, gates)

        rev = (TEMPLATES_DIR / "two-team-independent-review.yml").read_text(encoding="utf-8")
        for needle in (
            "python3 -m ai_devkit ci mr-review --forge gitlab",
            "python3 -m ai_devkit ci overlap-notify --forge gitlab",
            "python3 -m ai_devkit ci submit-bot-review --forge gitlab",
            "AI_DEVKIT_REVIEWER_BOT_TOKEN",
            "AI_DEVKIT_GITLAB_SUGGESTIONS",
        ):
            self.assertIn(needle, rev)

        mc = (TEMPLATES_DIR / "multica-notify.yml").read_text(encoding="utf-8")
        self.assertIn("python3 -m ai_devkit ci multica-notify --forge gitlab", mc)
        self.assertIn("python3 -c 'import ai_devkit'", mc)
        self.assertIn("AI_DEVKIT_MULTICA_TOKEN", mc)

    def test_consumer_thin_shell_publish_example_readme_and_zero_private_leaks(self) -> None:
        consumer = (EXAMPLES_DIR / "consumer-gitlab-ci.example.yml").read_text(encoding="utf-8")
        self.assertLessEqual(len(consumer.splitlines()), 45)
        self.assertEqual(consumer.count("image: \"<REGISTRY>/ci/gitlab-python-devkit:<VERSION>\""), len(EXPECTED_COMPONENTS) + 1)
        for name in EXPECTED_COMPONENTS:
            self.assertIn(f"component: $CI_SERVER_FQDN/<GROUP>/devkit-ci-components/{name}@<VERSION>", consumer)

        publish = (EXAMPLES_DIR / "catalog-publish-gitlab-ci.example.yml").read_text(encoding="utf-8")
        self.assertIn("release:", publish)
        self.assertIn("tag_name:", publish)
        for name in EXPECTED_COMPONENTS:
            self.assertIn(name, publish)

        readme = (CATALOG_DIR / "README.md").read_text(encoding="utf-8")
        for needle in ("Expand-Contract", "spec:inputs", "devkit-ci-components", "id_tokens", "MAGPIE_OIDC_TOKEN"):
            self.assertIn(needle, readme)

        forbidden = (
            re.compile(r"\b10\.103\."),
            re.compile(r"\b192\.168\."),
            re.compile(r"sleepnow\.top", re.I),
            re.compile(r"/Users/"),
            re.compile(r"\bunistip\b", re.I),
            re.compile(r"\bgep-stack-poc\b", re.I),
            re.compile(r"\bglpat-[A-Za-z0-9_-]{12,}"),
        )
        for fp in sorted(CATALOG_DIR.rglob("*")):
            if not fp.is_file():
                continue
            txt = fp.read_text(encoding="utf-8")
            for pat in forbidden:
                self.assertIsNone(pat.search(txt), f"{fp} matched forbidden pattern {pat.pattern}")

    def test_root_gitlab_ci_parameterized_zero_leak_and_review_job_recognition(self) -> None:
        from ai_devkit.ci import merge_queue, mq_safety, review_reuse
        from ai_devkit.config import DevKitConfig

        ci_path = REPO_ROOT / ".gitlab-ci.yml"
        self.assertTrue(ci_path.is_file(), "Root .gitlab-ci.yml must exist")
        raw = ci_path.read_text(encoding="utf-8")

        # Parameterized CI image with zero stock fallback or hardcoded private registries/hosts/slugs.
        self.assertIn('image: "${AI_DEVKIT_CI_IMAGE}"', raw)
        self.assertNotIn("python:3.12-slim", raw)
        for bad in (
            re.compile(r"\b(?:10|172\.(?:1[6-9]|2\d|3[01])|192\.168)\.\d+\.\d+"),
            re.compile(r"https?://(?!github\.com/gitleaks/)", re.I),
            re.compile(r"harbor\.", re.I),
            re.compile(r"gitlab\.", re.I),
            re.compile(r"txc" + "-link", re.I),
            re.compile(r"sleepnow\." + "top", re.I),
            re.compile(r"/Users/"),
            re.compile(r"\b(?:glpat-|sk-|ghp_|github_pat_)[A-Za-z0-9._-]{6,}"),
        ):
            self.assertIsNone(bad.search(raw), f".gitlab-ci.yml matched forbidden pattern {bad.pattern}")

        # Required jobs, commands, fail-closed guards, and workspace isolation.
        for needle in (
            "conflict-fast-fail:",
            "gates-and-tests:",
            "two-team-independent-review:",
            "multica-notify:",
            "AI_DEVKIT_ALLOW_DEV_VERSION",
            "python3 -m ai_devkit gates --format agent",
            "python3 -m ai_devkit onboard --skip-gates",
            EXPECTED_GITLEAKS_SHA,
            "sha256sum -c -",
            "CI_MERGE_REQUEST_DIFF_BASE_SHA",
            "env -i",
            "python3 -m unittest discover -s tests -v",
            'PYTHONSAFEPATH: "1"',
            "python3 -P -m ai_devkit ci conflict-fast-fail",
            "python3 -P -m ai_devkit ci mr-review --forge gitlab",
            "python3 -P -m ai_devkit ci submit-bot-review --forge gitlab",
            "python3 -P -m ai_devkit ci multica-notify --forge gitlab",
            "refusing workspace ai_devkit",
        ):
            self.assertIn(needle, raw)

        # GitLab CI lint guard: never mix top-level `when:` with `rules:` in the same job.
        job_blocks = re.split(r"(?m)^(?=[A-Za-z0-9_.-]+:\s*$)", raw)
        for blk in job_blocks:
            if not blk.strip():
                continue
            has_rules = bool(re.search(r"(?m)^  rules:\s*$", blk))
            has_top_when = bool(re.search(r"(?m)^  when:\s*\S+", blk))
            self.assertFalse(has_rules and has_top_when, f".gitlab-ci.yml mixes top-level when: with rules:\n{blk[:200]}")

        # Existing GitHub Actions workflows stay intact for read-only mirror / release parity.
        for wf in ("ci.yml", "two-team-review.yml", "pr-hygiene.yml", "release.yml", "build-rancher-images.yml"):
            self.assertTrue((REPO_ROOT / ".github" / "workflows" / wf).is_file(), f"Missing GitHub workflow: {wf}")

        # Merge queue, patch-id lookup, and review reuse all recognize `two-team-independent-review`.
        cfg = DevKitConfig(repo_root=REPO_ROOT)
        sha = "a1b2c3d4" + "0" * 32
        pid = "b" * 40
        art_json = (
            f'{{"commit_sha": "{sha}", "patch_id": "{pid}", "tier": "Tier-2", "p1_count": 0, '
            f'"omitted_files_count": 0, "review": {{"status": "completed", "p1_findings": []}}}}'
        )

        class _StubClient:
            def req(self, method: str, path: str, body=None):
                if "/pipelines/77/jobs" in path:
                    return [{"id": 901, "name": "two-team-independent-review", "status": "success"}]
                return []

            def req_raw(self, path: str) -> str:
                return art_json if "/jobs/901/artifacts/artifacts/mr-review.json" in path else ""

        mr = {"iid": 1, "sha": sha, "head_pipeline": {"id": 77, "sha": sha}}
        self.assertEqual(merge_queue._fetch_mr_ai_p1(cfg, _StubClient(), "9", mr, {}), 0)
        self.assertEqual(mq_safety.fetch_gitlab_mr_artifact_patch_id(cfg, _StubClient(), "9", mr), pid)
        from unittest import mock

        with (
            mock.patch.object(
                review_reuse,
                "gitlab_get_paginated",
                side_effect=[
                    [{"id": 77, "sha": sha, "source": "merge_request_event"}],
                    [{"id": 901, "name": "two-team-independent-review", "status": "success"}],
                ],
            ),
            mock.patch.object(
                review_reuse,
                "gitlab_download_artifact_json",
                return_value={
                    "commit_sha": sha,
                    "patch_id": pid,
                    "tier": "Tier-2",
                    "p1_count": 0,
                    "omitted_files_count": 0,
                    "review": {"status": "completed", "p1_findings": []},
                },
            ),
        ):
            reused = review_reuse.try_reuse_completed_review(
                api_url="https://gitlab.example/api/v4",
                project_id="9",
                mr_iid="1",
                token="tok",
                patch_id=pid,
                tier="Tier-2",
            )
        self.assertIsNotNone(reused)
        self.assertEqual(reused["patch_id"], pid)


if __name__ == "__main__":
    unittest.main()
