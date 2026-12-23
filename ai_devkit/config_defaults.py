"""Shared configuration defaults and boolean flag parsing (zero local imports, stdlib-only)."""
from __future__ import annotations

from typing import Any

CONFIG_FILENAMES = (".ai-devkit.yml", ".ai-devkit.yaml", ".ai-devkit.json")

DEFAULT_TIER3_PATTERNS = (
    "migrations/",
    "alembic",
    ".ai-devkit.yml",
    ".ai-devkit.yaml",
    ".ai-devkit.json",
    ".gitlab-ci.yml",
    ".github/workflows/",
    "tools/gates/",
    "tools/ci/",
    "deploy/release/",
    "auth",
    "oidc",
    "session",
)
DEFAULT_TIER3_LOCKFILES = (
    "package-lock.json",
    "pnpm-lock.yaml",
    "yarn.lock",
    "poetry.lock",
    "requirements.lock",
    "uv.lock",
    "go.sum",
    "Cargo.lock",
    "gradle.lockfile",
)
DEFAULT_TIER3_TEXT_KEYWORDS = (
    "alembic",
    "migration",
    "migrations/",
    ".gitlab-ci.yml",
    ".github/workflows/",
    "tools/gates/",
    "tools/ci/",
    "oidc",
    "session",
)
DEFAULT_TIER2_PREFIXES = ("src/", "packages/", "apps/", "services/", "contracts/", "tools/dev/", "tools/blueprints/")
DEFAULT_GATES = (
    "file_sizes",
    "repo_hygiene",
    "py_undefined_symbols",
    "py_cycles",
    "module_boundaries",
    "evolution_sync",
    "anti_cheat",
    "mr_hygiene",
)
DEFAULT_REQUIRED_SKILLS = (
    ".agents/skills/ai-autopilot/SKILL.md",
    ".agents/skills/gitlab-mr-delivery/SKILL.md",
    ".agents/skills/verify-repo/SKILL.md",
    ".agents/skills/incident-evolution/SKILL.md",
)
DEFAULT_IMMUTABLE_JUDGE_PATHS = ("tools/gates/", "contracts/golden/")

_BOOL_TRUTHY = frozenset({"1", "true", "yes", "on"})


def _parse_bool_flag(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, int):
        return val == 1
    return str(val or "").strip().lower() in _BOOL_TRUTHY
