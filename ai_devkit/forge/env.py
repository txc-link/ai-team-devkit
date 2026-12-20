"""Dual-forge (GitLab + GitHub) environment & PR/MR context resolution (stdlib-only)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
from typing import Any, Mapping

GITHUB_PR_EVENTS = ("pull_request", "pull_request_target")


def normalize_repo_slug(remote_url: str) -> str:
    """Extract canonical lowercase `owner/repo` slug from SSH or HTTP(S) git remote URL."""
    url = (remote_url or "").strip().rstrip("/")
    if url.endswith(".git"):
        url = url[:-4]
    match = re.search(r"[:/]([^/:]+/[^/:]+)$", url)
    return match.group(1).lower() if match else ""


def get_origin_remote_url(repo_root: Path | None = None) -> str:
    cwd = str((repo_root or Path.cwd()).resolve())
    try:
        proc = subprocess.run(
            ["git", "-C", cwd, "remote", "get-url", "origin"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        return proc.stdout.strip() if proc.returncode == 0 else ""
    except Exception:
        return ""


def load_github_event(env: Mapping[str, str] | None = None) -> dict[str, Any]:
    e = env if env is not None else os.environ
    event_path = str(e.get("GITHUB_EVENT_PATH") or "").strip()
    if not event_path:
        return {}
    path = Path(event_path)
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def detect_forge(
    repo_root: Path | None = None,
    explicit: str = "",
    env: Mapping[str, str] | None = None,
    env_prefix: str = "AI_DEVKIT",
) -> str:
    """Detect active forge (`github` or `gitlab`) from explicit flag, CI env, or git origin."""
    e = env if env is not None else os.environ
    exp = str(explicit or "").strip().lower()
    if exp in ("github", "gitlab"):
        return exp
    pfx = (env_prefix or "AI_DEVKIT").upper().strip("_")
    for key in (f"{pfx}_FORGE", "AI_DEVKIT_FORGE"):
        env_forge = str(e.get(key) or "").strip().lower()
        if env_forge in ("github", "gitlab"):
            return env_forge
    if (
        str(e.get("GITHUB_ACTIONS") or "").strip().lower() == "true"
        or str(e.get("GITHUB_EVENT_NAME") or "").strip().lower() in GITHUB_PR_EVENTS
        or str(e.get("GITHUB_PR_NUMBER") or "").strip()
    ):
        return "github"
    if (
        str(e.get("GITLAB_CI") or "").strip().lower() == "true"
        or str(e.get("CI_MERGE_REQUEST_IID") or "").strip()
    ):
        return "gitlab"
    remote = get_origin_remote_url(repo_root)
    low = remote.lower()
    if "github.com" in low or "ghe." in low or "github." in low:
        return "github"
    return "gitlab"


def is_github_pr_env(env: Mapping[str, str] | None = None) -> bool:
    e = env if env is not None else os.environ
    return (
        str(e.get("GITHUB_EVENT_NAME") or "").strip().lower() in GITHUB_PR_EVENTS
        or bool(str(e.get("GITHUB_PR_NUMBER") or "").strip())
    )


def resolve_github_repo(
    repo_root: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> str:
    e = env if env is not None else os.environ
    repo = str(e.get("GITHUB_REPOSITORY") or "").strip()
    if repo and "/" in repo:
        return repo
    return normalize_repo_slug(get_origin_remote_url(repo_root))


def resolve_github_token(env: Mapping[str, str] | None = None, env_prefix: str = "AI_DEVKIT") -> str:
    e = env if env is not None else os.environ
    pfx = (env_prefix or "AI_DEVKIT").upper().strip("_")
    for key in (
        f"{pfx}_GITHUB_TOKEN",
        "AI_DEVKIT_GITHUB_TOKEN",
        "GITHUB_TOKEN",
        "GH_TOKEN",
        "GITHUB_REVIEW_TOKEN",
        "GITHUB_MQ_TOKEN",
    ):
        val = str(e.get(key) or "").strip()
        if val:
            return val
    return ""


def _split_csv_labels(raw: str) -> list[str]:
    return [item.strip() for item in str(raw or "").split(",") if item.strip()]


def resolve_github_pr_payload(env: Mapping[str, str] | None = None) -> dict[str, Any]:
    event = load_github_event(env)
    pr = event.get("pull_request")
    return pr if isinstance(pr, dict) else {}


def resolve_github_base_sha(env: Mapping[str, str] | None = None) -> str:
    e = env if env is not None else os.environ
    direct = str(e.get("GITHUB_PR_BASE_SHA") or "").strip()
    if direct:
        return direct
    pr = resolve_github_pr_payload(e)
    base = pr.get("base") if isinstance(pr.get("base"), dict) else {}
    return str(base.get("sha") or "").strip()


def resolve_github_pr_description(env: Mapping[str, str] | None = None) -> str:
    e = env if env is not None else os.environ
    if "GITHUB_PR_BODY" in e:
        return str(e.get("GITHUB_PR_BODY") or "")
    pr = resolve_github_pr_payload(e)
    return str(pr.get("body") or "")


def append_github_step_summary(markdown: str, env: Mapping[str, str] | None = None) -> bool:
    """Append markdown to `$GITHUB_STEP_SUMMARY` when running inside GitHub Actions."""
    e = env if env is not None else os.environ
    summary_path = str(e.get("GITHUB_STEP_SUMMARY") or "").strip()
    if not summary_path:
        return False
    try:
        with open(summary_path, "a", encoding="utf-8") as fh:
            fh.write(markdown.rstrip() + "\n\n")
        return True
    except OSError:
        return False


def resolve_change_context(
    repo_root: Path | None = None,
    explicit_forge: str = "",
    env: Mapping[str, str] | None = None,
    env_prefix: str = "AI_DEVKIT",
) -> dict[str, Any]:
    """Return a normalized PR/MR context dictionary across GitHub Actions and GitLab CI."""
    e = env if env is not None else os.environ
    forge = detect_forge(repo_root=repo_root, explicit=explicit_forge, env=e, env_prefix=env_prefix)
    if forge == "github":
        pr = resolve_github_pr_payload(e)
        head = pr.get("head") if isinstance(pr.get("head"), dict) else {}
        base = pr.get("base") if isinstance(pr.get("base"), dict) else {}
        raw_labels = pr.get("labels") if isinstance(pr.get("labels"), list) else []
        labels = [
            str(lb.get("name") if isinstance(lb, dict) else lb).strip()
            for lb in raw_labels
            if str((lb.get("name") if isinstance(lb, dict) else lb) or "").strip()
        ]
        if not labels:
            labels = _split_csv_labels(str(e.get("GITHUB_PR_LABELS") or ""))
        num = str(e.get("GITHUB_PR_NUMBER") or pr.get("number") or "").strip()
        title = str(e.get("GITHUB_PR_TITLE") or pr.get("title") or "").strip()
        body = str(e.get("GITHUB_PR_BODY") or pr.get("body") or "")
        draft_raw = str(e.get("GITHUB_PR_DRAFT") or "").strip().lower()
        is_draft = (
            draft_raw in ("1", "true", "yes")
            if draft_raw
            else bool(pr.get("draft")) or title.lower().startswith(("draft:", "wip:", "[draft]", "[wip]"))
        )
        source_branch = str(e.get("GITHUB_HEAD_REF") or head.get("ref") or "").strip()
        target_branch = str(e.get("GITHUB_BASE_REF") or base.get("ref") or "main").strip()
        base_sha = str(e.get("GITHUB_PR_BASE_SHA") or base.get("sha") or "").strip()
        head_sha = str(e.get("GITHUB_PR_HEAD_SHA") or head.get("sha") or e.get("GITHUB_SHA") or "").strip()
        repo = resolve_github_repo(repo_root, e)
        url = str(pr.get("html_url") or (f"https://github.com/{repo}/pull/{num}" if repo and num else "")).strip()
        return {
            "forge": "github",
            "is_change_request": bool(num) or is_github_pr_env(e),
            "number": num,
            "title": title,
            "description": body,
            "labels": labels,
            "draft": is_draft,
            "source_branch": source_branch,
            "target_branch": target_branch,
            "base_sha": base_sha,
            "head_sha": head_sha,
            "default_branch": str(e.get("GITHUB_DEFAULT_BRANCH") or target_branch or "main").strip(),
            "repo": repo,
            "web_url": url,
        }

    num = str(e.get("CI_MERGE_REQUEST_IID") or "").strip()
    title = str(e.get("CI_MERGE_REQUEST_TITLE") or "").strip()
    proj_url = str(e.get("CI_MERGE_REQUEST_PROJECT_URL") or e.get("CI_PROJECT_URL") or "").strip().rstrip("/")
    web_url = str(e.get("CI_MERGE_REQUEST_URL") or "").strip() or (
        f"{proj_url}/-/merge_requests/{num}" if (proj_url and num) else proj_url
    )
    return {
        "forge": "gitlab",
        "is_change_request": bool(num),
        "number": num,
        "title": title,
        "description": str(e.get("CI_MERGE_REQUEST_DESCRIPTION") or ""),
        "labels": _split_csv_labels(str(e.get("CI_MERGE_REQUEST_LABELS") or "")),
        "draft": title.lower().startswith(("draft:", "wip:", "[draft]", "[wip]")),
        "source_branch": str(e.get("CI_MERGE_REQUEST_SOURCE_BRANCH_NAME") or e.get("CI_COMMIT_BRANCH") or "").strip(),
        "target_branch": str(e.get("CI_MERGE_REQUEST_TARGET_BRANCH_NAME") or e.get("CI_DEFAULT_BRANCH") or "main").strip(),
        "base_sha": str(e.get("CI_MERGE_REQUEST_DIFF_BASE_SHA") or "").strip(),
        "head_sha": str(e.get("CI_COMMIT_SHA") or "").strip(),
        "default_branch": str(e.get("CI_DEFAULT_BRANCH") or "main").strip(),
        "repo": str(e.get("CI_PROJECT_PATH") or "").strip(),
        "web_url": web_url,
    }
