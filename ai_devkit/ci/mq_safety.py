"""Merge queue runtime safety helpers: kill switch, main-red freeze & revert PR helper (stdlib-only)."""
from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
from typing import Any, Iterable, Mapping
import urllib.parse

from ..config import DevKitConfig
from ..gates.two_team_sod import is_truthy_flag
from .mq_policy import count_unresolved_resolvable_discussions

HOTFIX_BYPASS_LABELS: frozenset[str] = frozenset({"ci:hotfix", "revert"})
_SHA_RE = re.compile(r"^[0-9a-f]{7,40}$", re.I)


def is_merge_queue_paused(
    cfg: DevKitConfig | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> tuple[bool, str]:
    """Return `(True, env_key)` when `AI_DEVKIT_MQ_PAUSE` or `<ENV_PREFIX>_MQ_PAUSE` is truthy."""
    src = env if env is not None else os.environ
    p = (cfg.env_prefix if cfg is not None else "AI_DEVKIT").upper().strip("_")
    keys: list[str] = []
    if p and p != "AI_DEVKIT":
        keys.append(f"{p}_MQ_PAUSE")
    keys.append("AI_DEVKIT_MQ_PAUSE")
    for key in keys:
        if is_truthy_flag(src.get(key)):
            return True, key
    return False, ""


def is_freeze_on_main_red_enabled(
    cfg: DevKitConfig | None = None,
    *,
    explicit: bool | None = None,
    env: Mapping[str, str] | None = None,
) -> bool:
    """Return True if merge queue should freeze non-hotfix merges when default branch CI is red."""
    if explicit is not None:
        return bool(explicit)
    src = env if env is not None else os.environ
    p = (cfg.env_prefix if cfg is not None else "AI_DEVKIT").upper().strip("_")
    keys: list[str] = []
    if p and p != "AI_DEVKIT":
        keys.append(f"{p}_MQ_FREEZE_ON_MAIN_RED")
    keys.append("AI_DEVKIT_MQ_FREEZE_ON_MAIN_RED")
    for key in keys:
        raw = src.get(key)
        if raw is not None and str(raw).strip():
            return is_truthy_flag(raw)
    if cfg is not None:
        return bool(getattr(cfg, "mq_freeze_on_main_red", True))
    return True


def is_hotfix_bypass_pr(labels: Iterable[Any]) -> bool:
    """Return True if a PR/MR carries a label allowed to bypass main-red freeze."""
    for lb in labels or ():
        name = lb.get("name") if isinstance(lb, Mapping) else lb
        if str(name or "").strip().lower() in HOTFIX_BYPASS_LABELS:
            return True
    return False


def check_github_default_branch_ci(client: Any, default_branch: str) -> tuple[bool, str]:
    """Return `(True, detail)` iff GitHub default branch head commit CI explicitly failed/canceled."""
    if not hasattr(client, "get_commit_check_status"):
        return False, ""
    try:
        pipe = client.get_commit_check_status(default_branch)
    except Exception:
        return False, ""
    if not isinstance(pipe, Mapping):
        return False, ""
    st = str(pipe.get("status") or "").strip().lower()
    if st not in ("failed", "canceled"):
        return False, ""
    failed_names = [
        str(j.get("name") or "")
        for j in (pipe.get("failed_jobs") or [])
        if isinstance(j, Mapping) and str(j.get("name") or "").strip()
    ][:3]
    web_url = str(pipe.get("web_url") or "").strip()
    parts = [f"status={st}"]
    if failed_names:
        parts.append("jobs=" + ", ".join(failed_names))
    if web_url:
        parts.append(web_url)
    return True, "; ".join(parts)


def check_gitlab_default_branch_ci(client: Any, project_id: str, default_branch: str) -> tuple[bool, str]:
    """Return `(True, detail)` iff latest GitLab default branch pipeline explicitly failed/canceled."""
    if not project_id or not hasattr(client, "req"):
        return False, ""
    ref_q = urllib.parse.quote(default_branch, safe="")
    try:
        pipes = client.req("GET", f"projects/{project_id}/pipelines?ref={ref_q}&per_page=1")
    except Exception:
        return False, ""
    if not isinstance(pipes, list) or not pipes or not isinstance(pipes[0], Mapping):
        return False, ""
    top = pipes[0]
    st = str(top.get("status") or "").strip().lower()
    if st not in ("failed", "canceled"):
        return False, ""
    pid = top.get("id", "?")
    return True, f"default branch {default_branch} pipeline #{pid} is {st}"


def _run_git(cwd: str, *args: str, env: Mapping[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True, check=True, env=dict(env) if env is not None else None)


def create_revert_pr(
    cfg: DevKitConfig,
    client: Any,
    *,
    merge_commit_sha: str,
    original_pr_number: int | None = None,
    reason: str = "",
    draft: bool = True,
    add_revert_label: bool = False,
    dry_run: bool = True,
    git_env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Create a human-reviewed Draft revert PR/MR for a merge commit that broke default branch CI."""
    sha = str(merge_commit_sha or "").strip()
    if not _SHA_RE.match(sha):
        return {"ok": False, "error": "invalid merge_commit_sha"}
    sha8 = sha[:8].lower()
    branch = f"ai/revert-{sha8}"
    is_gitlab = getattr(client, "forge", "github") == "gitlab"
    ref_tag = f"MR !{original_pr_number}" if is_gitlab else f"PR #{original_pr_number}"
    title = f"revert: rollback {sha8} ({ref_tag})" if original_pr_number else f"revert: rollback {sha8}"
    body_lines = [
        f"Automated rollback {'MR' if is_gitlab else 'PR'} opened because `{cfg.default_branch}` CI turned red.",
        "",
        f"- **Target Commit**: `{sha}`",
        f"- **Reason**: {reason or 'default branch CI failure'}",
        "- **Note**: Human review is required before merging (never auto-merged).",
        "",
        "AI-Author-Model: ai-devkit-mq",
        f"Work-Item: REVERT-{sha8}",
    ]
    body = "\n".join(body_lines)
    if dry_run:
        return {
            "ok": True,
            "action": "dry_run",
            "branch": branch,
            "target_branch": cfg.default_branch,
            "commit_sha": sha,
            "title": title,
            "draft": draft,
        }

    repo = str(cfg.repo_root)
    tmp_dir = tempfile.TemporaryDirectory(prefix="ai-devkit-revert-")
    wt_path = tmp_dir.name
    created_wt = False
    try:
        base_ref = f"origin/{cfg.default_branch}"
        chk = subprocess.run(["git", "-C", repo, "cat-file", "-e", f"{base_ref}^{{commit}}"], capture_output=True)
        target_ref = base_ref if chk.returncode == 0 else cfg.default_branch
        _run_git(repo, "worktree", "add", "--detach", wt_path, target_ref)
        created_wt = True
        _run_git(wt_path, "revert", "--no-edit", sha)
        msg = f"{title}\n\n{body}\n"
        _run_git(wt_path, "commit", "--amend", "-m", msg)
        _run_git(wt_path, "push", "origin", f"HEAD:refs/heads/{branch}", env=git_env)
    except subprocess.CalledProcessError as exc:
        err = (exc.stderr or exc.stdout or str(exc)).strip()[:300]
        return {"ok": False, "action": "revert_failed", "branch": branch, "commit_sha": sha, "error": err}
    finally:
        if created_wt:
            subprocess.run(["git", "-C", repo, "worktree", "remove", "--force", wt_path], capture_output=True)
            subprocess.run(["git", "-C", repo, "worktree", "prune"], capture_output=True)
        tmp_dir.cleanup()

    pr = client.create_or_update_pr(
        source_branch=branch,
        target_branch=cfg.default_branch,
        title=title,
        body=body,
        draft=draft,
    )
    pr_num = pr.get("number") or pr.get("iid")
    if add_revert_label and pr_num is not None and hasattr(client, "set_pr_labels"):
        try:
            client.set_pr_labels(pr_num, add="revert")
        except Exception:
            pass
    out = {
        "ok": True,
        "action": pr.get("action", "created"),
        "branch": branch,
        "target_branch": cfg.default_branch,
        "commit_sha": sha,
        "title": title,
        "draft": draft,
        "pr_number": pr_num,
        "web_url": pr.get("web_url", ""),
    }
    if is_gitlab:
        out["mr_iid"] = pr_num
    return out


create_revert_pr_github = create_revert_pr


def fetch_gitlab_mr_artifact_patch_id(
    cfg: DevKitConfig,
    client: Any,
    project_id: str,
    mr: Mapping[str, Any],
) -> str:
    """Lookup `patch_id` from completed GitLab MR review artifact matching MR head SHA."""
    mr_sha = str(mr.get("sha") or "")
    pipe = mr.get("head_pipeline") if isinstance(mr.get("head_pipeline"), Mapping) else {}
    pipe_id = pipe.get("id")
    if not (project_id and pipe_id and hasattr(client, "req") and hasattr(client, "req_raw")):
        return ""
    try:
        jobs = client.req("GET", f"projects/{project_id}/pipelines/{pipe_id}/jobs?per_page=100")
        rev_jobs = [
            j for j in (jobs if isinstance(jobs, list) else [])
            if isinstance(j, Mapping)
            and str(j.get("name") or "") in ("mr-ai-review", "heterogeneous-ai-review", "two-team-independent-review")
            and str(j.get("status") or "") == "success"
        ]
        if not rev_jobs:
            return ""
        latest = max(rev_jobs, key=lambda j: int(j.get("id") or 0))
        for art_path in (cfg.review_artifact_path, "artifacts/mr-review.json", "artifacts/ai-review.json"):
            try:
                raw_art = client.req_raw(f"projects/{project_id}/jobs/{latest['id']}/artifacts/{art_path}")
            except Exception:
                continue
            if not raw_art.strip():
                continue
            data = json.loads(raw_art)
            if isinstance(data, dict) and (not mr_sha or str(data.get("commit_sha") or "").startswith(mr_sha[:8])):
                pid = str(data.get("patch_id") or "").strip()
                if pid:
                    return pid
    except Exception:
        pass
    return ""


def fetch_gitlab_unresolved_discussions_count(
    client: Any,
    project_id: str,
    mr_iid: int,
    *,
    max_pages: int = 10,
) -> int | None:
    """Fetch GitLab MR discussions and return unresolved resolvable thread count (None on API error)."""
    if not (project_id and hasattr(client, "req")):
        return None
    items: list[dict[str, Any]] = []
    try:
        for page in range(1, max_pages + 1):
            batch = client.req(
                "GET",
                f"projects/{project_id}/merge_requests/{int(mr_iid)}/discussions?per_page=100&page={page}",
            )
            if not isinstance(batch, list) or not batch:
                break
            items.extend(entry for entry in batch if isinstance(entry, dict))
            if len(batch) < 100:
                break
    except Exception:
        return None
    return count_unresolved_resolvable_discussions(items)
