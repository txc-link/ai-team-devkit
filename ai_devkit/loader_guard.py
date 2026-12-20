"""Loader CI hard-lock policy helpers and standalone loader template renderer."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Mapping

from . import __version__

ALLOW_DEV_VERSION_ENV = "AI_DEVKIT_ALLOW_DEV_VERSION"
CI_ENV_VARS = ("CI", "GITHUB_ACTIONS", "GITLAB_CI")
LOADER_TEMPLATE_PATH = Path(__file__).resolve().parent / "templates" / "devkit_loader.py.tmpl"
_TRUTHY_VALUES = frozenset({"1", "true", "yes"})


class DevKitLoaderPolicyError(RuntimeError):
    """Raised when a dev-version bypass is attempted inside a CI environment."""


def is_truthy_env(val: str | None) -> bool:
    return (val or "").strip().lower() in _TRUTHY_VALUES


def active_ci_env_vars(env: Mapping[str, str] | None = None) -> list[str]:
    src = env if env is not None else os.environ
    return [name for name in CI_ENV_VARS if is_truthy_env(src.get(name))]


def is_ci_env(env: Mapping[str, str] | None = None) -> bool:
    return bool(active_ci_env_vars(env))


def assert_no_ci_dev_version_bypass(env: Mapping[str, str] | None = None) -> None:
    """Fail closed if AI_DEVKIT_ALLOW_DEV_VERSION is enabled under CI/GitHub Actions/GitLab CI."""
    src = env if env is not None else os.environ
    if not is_truthy_env(src.get(ALLOW_DEV_VERSION_ENV)):
        return
    active = active_ci_env_vars(src)
    if active:
        joined = ", ".join(active)
        raise DevKitLoaderPolicyError(
            f"{ALLOW_DEV_VERSION_ENV}=1 is forbidden inside CI environments ({joined}); "
            "unset AI_DEVKIT_ALLOW_DEV_VERSION and pin/install the matching ai-team-devkit version."
        )


def render_devkit_loader_template(
    *,
    pinned_ref: str = "",
    pinned_version: str = "",
    default_repo_url: str = "",
    cache_subdir: str = "ai-devkit-cache",
) -> str:
    """Render the standalone pure-stdlib `devkit_loader.py` template with parameterized tokens."""
    eff_ver = (pinned_version or __version__).strip()
    eff_ref = (pinned_ref or f"v{eff_ver}").strip()
    eff_repo = default_repo_url.strip()
    eff_cache = (cache_subdir or "ai-devkit-cache").strip()
    text = LOADER_TEMPLATE_PATH.read_text(encoding="utf-8")
    return (
        text.replace("__PINNED_DEVKIT_REF__", eff_ref)
        .replace("__PINNED_DEVKIT_VERSION__", eff_ver)
        .replace("__DEFAULT_DEVKIT_REPO__", eff_repo)
        .replace("__CACHE_SUBDIR__", eff_cache)
    )
