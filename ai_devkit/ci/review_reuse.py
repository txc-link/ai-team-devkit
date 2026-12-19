"""Tamper-proof `git patch-id --stable` AI review reuse across rebases (GitLab & GitHub)."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
from typing import Any

from ..forge.gitlab import gitlab_download_artifact_json, gitlab_get_paginated


def compute_patch_id(repo_root: Path, base_ref: str) -> str:
    """Return canonical 40-hex `git patch-id --stable` for `base_ref...HEAD`."""
    diff_proc = subprocess.run(
        ["git", "-C", str(repo_root), "diff", "--no-ext-diff", "--binary", f"{base_ref}...HEAD"],
        capture_output=True,
    )
    if diff_proc.returncode != 0 or not diff_proc.stdout.strip():
        return ""
    pid_proc = subprocess.run(
        ["git", "-C", str(repo_root), "patch-id", "--stable"],
        input=diff_proc.stdout,
        capture_output=True,
    )
    if pid_proc.returncode != 0:
        return ""
    first = pid_proc.stdout.decode("utf-8", errors="ignore").strip().splitlines()
    if not first:
        return ""
    tok = first[0].split()[0].strip()
    return tok if len(tok) == 40 else ""


def _validate_and_adapt_artifact(
    prev: Any, *, patch_id: str, tier: str, fallback_sha: str
) -> dict[str, Any] | None:
    if not isinstance(prev, dict):
        return None
    prev_review = prev.get("review")
    if not isinstance(prev_review, dict):
        return None
    if str(prev.get("patch_id") or "").strip() != patch_id:
        return None
    if str(prev.get("tier") or "").strip() != tier:
        return None
    if str(prev_review.get("status") or "").strip() != "completed":
        return None
    prev_p1s = prev_review.get("p1_findings") or []
    if int(prev.get("p1_count", len(prev_p1s))) != 0 or prev_p1s:
        return None
    prev_sha = str(prev.get("commit_sha") or fallback_sha or "prior")[:8]
    reused = dict(prev_review)
    orig_cov = str(reused.get("coverage") or "cached")
    reused["coverage"] = f"{orig_cov} | patch-id reused ({patch_id[:10]} from {prev_sha})"
    reused["reused_from"] = prev_sha
    reused["patch_id"] = patch_id
    reused["p1_findings"] = []
    return reused


def try_reuse_completed_review(
    *,
    api_url: str,
    project_id: str,
    mr_iid: str,
    token: str,
    patch_id: str,
    tier: str,
    artifact_path: str = "artifacts/mr-review.json",
    current_pipeline_id: str = "",
) -> dict[str, Any] | None:
    """Reuse prior tamper-proof GitLab CI artifact review when `patch_id` & `tier` match and `p1_count == 0`."""
    if os.environ.get("MR_REVIEW_DISABLE_REUSE", "").strip() == "1":
        return None
    if not (api_url and project_id and mr_iid and token and patch_id):
        return None
    cur_pid = str(current_pipeline_id or os.environ.get("CI_PIPELINE_ID", "")).strip()
    try:
        pipelines = gitlab_get_paginated(
            api_url, token, f"projects/{project_id}/merge_requests/{mr_iid}/pipelines", per_page=15, max_pages=1
        )
    except Exception:
        return None

    for pipe in pipelines[:6]:
        pid = str(pipe.get("id") or "")
        if not pid or pid == cur_pid:
            continue
        try:
            jobs = gitlab_get_paginated(api_url, token, f"projects/{project_id}/pipelines/{pid}/jobs", per_page=50, max_pages=1)
        except Exception:
            continue
        review_jobs = [
            j for j in jobs
            if str(j.get("name") or "") in ("mr-ai-review", "pr-ai-review", "heterogeneous-ai-review")
            and str(j.get("status") or "") == "success"
        ]
        if not review_jobs:
            continue
        latest_job = max(review_jobs, key=lambda j: int(j.get("id") or 0))
        prev = gitlab_download_artifact_json(api_url, token, project_id, latest_job["id"], artifact_path)
        adapted = _validate_and_adapt_artifact(prev, patch_id=patch_id, tier=tier, fallback_sha=str(pipe.get("sha") or ""))
        if adapted is not None:
            return adapted
    return None


def try_reuse_completed_review_github(
    client: Any,
    *,
    source_branch: str,
    patch_id: str,
    tier: str,
    artifact_name: str = "mr-review-report",
    current_run_id: str = "",
) -> dict[str, Any] | None:
    """Reuse prior tamper-proof GitHub Actions review artifact if `patch_id` & `tier` match and `p1_count == 0`."""
    if os.environ.get("MR_REVIEW_DISABLE_REUSE", "").strip() == "1":
        return None
    if not (client and source_branch and patch_id):
        return None
    cur_rid = str(current_run_id or os.environ.get("GITHUB_RUN_ID", "")).strip()
    try:
        runs = client.list_workflow_runs(branch=source_branch, event="pull_request", per_page=15)
    except Exception:
        return None
    checked = 0
    for run in runs:
        if not isinstance(run, dict):
            continue
        rid = str(run.get("id") or "")
        if not rid or rid == cur_rid or str(run.get("status") or "").lower() != "completed":
            continue
        checked += 1
        if checked > 6:
            break
        prev = None
        for candidate_name in dict.fromkeys((artifact_name, "mr-review")):
            try:
                prev = client.download_artifact_json(rid, candidate_name, ".json")
            except Exception:
                prev = None
            if prev is not None:
                break
        adapted = _validate_and_adapt_artifact(prev, patch_id=patch_id, tier=tier, fallback_sha=str(run.get("head_sha") or ""))
        if adapted is not None:
            return adapted
    return None
