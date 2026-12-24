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


if __name__ == "__main__":
    unittest.main()
