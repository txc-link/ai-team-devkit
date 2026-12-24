"""Dual-forge (GitHub + GitLab) environment detection and REST/GraphQL clients."""
from .env import (
    detect_forge,
    get_origin_remote_url,
    is_github_pr_env,
    load_github_event,
    normalize_repo_slug,
    resolve_change_context,
    resolve_github_pr_payload,
    resolve_github_repo,
    resolve_github_token,
)
from .github import (
    API_VERSION,
    DEFAULT_GITHUB_API,
    DEFAULT_IGNORE_CHECK_PREFIXES,
    GitHubClient,
    is_github_bot,
    normalize_pr,
    permission_to_access_level,
)
from .gitlab import gitlab_download_artifact_json, gitlab_get_paginated, gitlab_request
from .gitlab_client import GitLabClient, is_gitlab_project_bot, normalize_gitlab_mr

__all__ = [
    "API_VERSION",
    "DEFAULT_GITHUB_API",
    "DEFAULT_IGNORE_CHECK_PREFIXES",
    "GitHubClient",
    "GitLabClient",
    "detect_forge",
    "get_origin_remote_url",
    "gitlab_download_artifact_json",
    "gitlab_get_paginated",
    "gitlab_request",
    "is_github_bot",
    "is_github_pr_env",
    "is_gitlab_project_bot",
    "load_github_event",
    "normalize_gitlab_mr",
    "normalize_pr",
    "normalize_repo_slug",
    "permission_to_access_level",
    "resolve_change_context",
    "resolve_github_pr_payload",
    "resolve_github_repo",
    "resolve_github_token",
]
