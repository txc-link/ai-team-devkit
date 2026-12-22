"""GitHub constants, bot/permission helpers, PR normalization, and check-run aggregation (zero local imports)."""
from __future__ import annotations

import http.client
import re
import ssl
from typing import Any
import urllib.error

DEFAULT_GITHUB_API = "https://api.github.com"
_TRANSIENT_HTTP_CODES = (500, 502, 503, 504)
_TRANSIENT_NET_ERRORS = (
    urllib.error.URLError,
    ssl.SSLError,
    http.client.HTTPException,
    TimeoutError,
    ConnectionError,
    OSError,
)
DEFAULT_IGNORE_CHECK_PREFIXES = (
    "pr-ai-review",
    "mr-ai-review",
    "frontend-browser-smoke",
    "ci-diagnostic-and-notify",
    "multica-notify",
    "publish-images",
)
API_VERSION = "2022-11-28"


def is_github_bot(user: dict[str, Any] | None) -> bool:
    if not isinstance(user, dict):
        return False
    utype = str(user.get("type") or "").strip().lower()
    login = str(user.get("login") or "").strip().lower()
    return utype == "bot" or login.endswith("[bot]")


def permission_to_access_level(permission: str) -> int:
    perm = str(permission or "").strip().lower()
    if perm in ("admin", "maintain"):
        return 40
    if perm == "write":
        return 30
    return 10


def normalize_pr(
    pr: dict[str, Any],
    *,
    head_pipeline: dict[str, Any] | None = None,
    blocking_discussions_resolved: bool | None = None,
    upvotes: int | None = None,
    diverged_commits: int | None = None,
) -> dict[str, Any]:
    """Normalize a GitHub Pull Request JSON object into the canonical MR dict shape."""
    num = int(pr.get("number") or pr.get("iid") or 0)
    raw_state = str(pr.get("state") or "open").lower()
    merged_at = pr.get("merged_at")
    if merged_at or pr.get("merged"):
        state = "merged"
    elif raw_state == "open":
        state = "opened"
    else:
        state = "closed"

    head = pr.get("head") if isinstance(pr.get("head"), dict) else {}
    base = pr.get("base") if isinstance(pr.get("base"), dict) else {}
    user = pr.get("user") if isinstance(pr.get("user"), dict) else {}
    raw_labels = pr.get("labels") if isinstance(pr.get("labels"), list) else []
    labels = [
        str(lb.get("name") if isinstance(lb, dict) else lb).strip()
        for lb in raw_labels
        if str((lb.get("name") if isinstance(lb, dict) else lb) or "").strip()
    ]
    title = str(pr.get("title") or "")
    is_draft = bool(pr.get("draft")) or title.strip().lower().startswith(("draft:", "wip:", "[draft]", "[wip]"))

    mergeable_state = str(pr.get("mergeable_state") or "").strip().lower()
    has_conflicts = mergeable_state == "dirty" or pr.get("mergeable") is False
    if has_conflicts:
        dms = "conflict"
    elif is_draft:
        dms = "draft_status"
    elif mergeable_state == "behind":
        dms = "need_rebase"
    elif mergeable_state in ("clean", "has_hooks", "unstable"):
        dms = "mergeable"
    else:
        dms = mergeable_state

    sha = str(head.get("sha") or pr.get("sha") or "")
    base_sha = str(base.get("sha") or "")
    reactions = pr.get("reactions") if isinstance(pr.get("reactions"), dict) else {}
    rx_plus1 = int(reactions.get("+1") or 0) if upvotes is None else int(upvotes)

    return {
        "iid": num,
        "number": num,
        "title": title,
        "description": str(pr.get("body") or ""),
        "state": state,
        "draft": is_draft,
        "work_in_progress": is_draft,
        "source_branch": str(head.get("ref") or ""),
        "target_branch": str(base.get("ref") or "main"),
        "sha": sha,
        "base_sha": base_sha,
        "web_url": str(pr.get("html_url") or ""),
        "labels": labels,
        "author": {
            "id": user.get("id"),
            "username": str(user.get("login") or ""),
            "login": str(user.get("login") or ""),
            "bot": is_github_bot(user),
        },
        "has_conflicts": has_conflicts,
        "detailed_merge_status": dms,
        "mergeable_state": mergeable_state,
        "diverged_commits_count": int(diverged_commits or 0),
        "blocking_discussions_resolved": True if blocking_discussions_resolved is None else blocking_discussions_resolved,
        "upvotes": rx_plus1,
        "head_pipeline": head_pipeline or {},
        "created_at": str(pr.get("created_at") or ""),
        "updated_at": str(pr.get("updated_at") or ""),
        "merged_at": str(merged_at or ""),
        "diff_refs": {"base_sha": base_sha, "start_sha": base_sha, "head_sha": sha},
        "_forge": "github",
        "_raw": pr,
    }


def _aggregate_check_runs(
    check_runs: list[dict[str, Any]],
    statuses: list[dict[str, Any]] | None = None,
    *,
    sha: str = "",
    ignore_prefixes: tuple[str, ...] = DEFAULT_IGNORE_CHECK_PREFIXES,
    html_url: str = "",
) -> dict[str, Any]:
    """Aggregate GitHub Check Runs & Commit Statuses into a normalized head_pipeline dict."""
    latest_by_name: dict[str, dict[str, Any]] = {}
    for cr in check_runs:
        if not isinstance(cr, dict):
            continue
        name = str(cr.get("name") or "").strip()
        if not name:
            continue
        prev = latest_by_name.get(name)
        if prev is None or int(cr.get("id") or 0) >= int(prev.get("id") or 0):
            latest_by_name[name] = cr

    failed_jobs: list[dict[str, Any]] = []
    running = 0
    passed = 0
    run_id = ""
    fallback_url = html_url

    for name, cr in latest_by_name.items():
        low = name.lower()
        if any(low.startswith(pfx.lower()) for pfx in ignore_prefixes):
            continue
        if not fallback_url and cr.get("html_url"):
            fallback_url = str(cr["html_url"])
        details_url = str(cr.get("details_url") or cr.get("html_url") or "")
        if not run_id:
            match = re.search(r"/actions/runs/(\d+)", details_url)
            if match:
                run_id = match.group(1)
        st = str(cr.get("status") or "").lower()
        conc = str(cr.get("conclusion") or "").lower()
        if st != "completed":
            running += 1
        elif conc in ("success", "neutral", "skipped"):
            passed += 1
        elif conc in ("failure", "timed_out", "action_required", "cancelled", "stale", "startup_failure"):
            failed_jobs.append({"id": cr.get("id"), "name": name, "conclusion": conc, "web_url": details_url})

    for st_item in statuses or []:
        if not isinstance(st_item, dict):
            continue
        ctx = str(st_item.get("context") or "").strip()
        if any(ctx.lower().startswith(pfx.lower()) for pfx in ignore_prefixes):
            continue
        state = str(st_item.get("state") or "").lower()
        if state == "success":
            passed += 1
        elif state in ("failure", "error"):
            failed_jobs.append(
                {"id": None, "name": ctx or "status", "conclusion": state, "web_url": str(st_item.get("target_url") or "")}
            )
        elif state == "pending":
            running += 1

    if failed_jobs:
        status = "failed"
    elif running > 0:
        status = "running"
    elif passed > 0:
        status = "success"
    else:
        status = "pending"
    return {
        "id": run_id or sha[:8],
        "status": status,
        "sha": sha,
        "web_url": fallback_url,
        "failed_jobs": failed_jobs,
    }
