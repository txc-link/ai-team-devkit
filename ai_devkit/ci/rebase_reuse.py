"""Tamper-proof `patch-id` + cross-domain zero-overlap CI job reuse across rebases."""
from __future__ import annotations

import fnmatch
import json
import os
from pathlib import Path
import subprocess
from typing import Any, Mapping

from ..config import DevKitConfig
from ..forge.gitlab import gitlab_download_artifact_json, gitlab_get_paginated


def _git_bytes(repo_root: Path, *args: str, stdin_bytes: bytes | None = None) -> tuple[int, bytes]:
    proc = subprocess.run(["git", "-C", str(repo_root), *args], input=stdin_bytes, capture_output=True)
    return proc.returncode, proc.stdout


def _git_text(repo_root: Path, *args: str) -> tuple[int, str]:
    rc, out = _git_bytes(repo_root, *args)
    return rc, out.decode("utf-8", errors="replace").strip()


def compute_patch_id(repo_root: Path, base_ref: str) -> str:
    rc_n, numstat = _git_text(repo_root, "diff", "--numstat", "--no-renames", f"{base_ref}...HEAD")
    if rc_n != 0:
        return ""
    for line in numstat.splitlines():
        if line.startswith("-\t-\t"):
            return ""
    rc_d, diff_raw = _git_bytes(repo_root, "diff", "--no-ext-diff", f"{base_ref}...HEAD")
    if rc_d != 0 or not diff_raw.strip():
        return ""
    rc_p, pid_raw = _git_bytes(repo_root, "patch-id", "--stable", stdin_bytes=diff_raw)
    if rc_p != 0:
        return ""
    lines = pid_raw.decode("utf-8", errors="ignore").strip().splitlines()
    if not lines:
        return ""
    tok = lines[0].split()[0].strip()
    return tok if len(tok) == 40 else ""


def path_impacts_job(job_name: str, rel_path: str, reuse_domains: dict[str, list[str]]) -> bool:
    """Return True if a file changed on the target branch during rebase could affect `job_name`."""
    path = str(rel_path or "").replace("\\", "/").lstrip("/")
    if not path:
        return False
    if path in (".gitlab-ci.yml", ".github/workflows/ci.yml") or path.startswith(".github/workflows/"):
        return True
    patterns = reuse_domains.get(job_name)
    if not patterns:
        return True
    fname = Path(path).name
    return any(
        path == pat
        or path.startswith(pat)
        or (pat.startswith("*.") and path.endswith(pat[1:]))
        or fnmatch.fnmatch(path, pat)
        or ("/" not in pat and fnmatch.fnmatch(fname, pat))
        for pat in patterns
    )


def write_verdict(
    output_path: Path,
    *,
    job_name: str,
    patch_id: str,
    base_sha: str,
    commit_sha: str,
    project_id: str = "",
    mr_iid: str = "",
    reused_from: str = "",
) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(
        json.dumps(
            {
                "job": job_name,
                "status": "success",
                "project_id": project_id,
                "mr_iid": mr_iid,
                "patch_id": patch_id,
                "base_sha": base_sha,
                "commit_sha": commit_sha,
                "reused_from": reused_from,
            },
            indent=2,
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )


def _evaluate_verdict(
    *,
    repo_root: Path,
    prev: Any,
    job_name: str,
    project_id: str,
    mr_iid: str,
    patch_id: str,
    base_sha: str,
    reuse_domains: dict[str, list[str]],
    reused_from_job: int | str,
) -> tuple[bool, dict[str, Any] | str]:
    if not isinstance(prev, dict) or prev.get("job") != job_name or prev.get("status") != "success":
        return False, "invalid_verdict"
    if str(prev.get("project_id") or "") != str(project_id) or str(prev.get("mr_iid") or "") != str(mr_iid):
        return False, "project_or_pr_mismatch"
    if not str(prev.get("commit_sha") or "").strip() or str(prev.get("patch_id") or "") != patch_id:
        return False, "patch_id_mismatch"
    prev_base = str(prev.get("base_sha") or "").strip()
    if not prev_base:
        return False, "missing_prev_base"
    rc_e, _ = _git_text(repo_root, "cat-file", "-e", f"{prev_base}^{{commit}}")
    rc_anc, _ = _git_text(repo_root, "merge-base", "--is-ancestor", prev_base, base_sha) if rc_e == 0 else (1, "")
    if rc_e != 0 or rc_anc != 0:
        return False, "prior_base_not_ancestor"
    rc_df, delta_out = _git_text(repo_root, "diff", "--name-only", f"{prev_base}..{base_sha}")
    if rc_df != 0:
        return False, "delta_diff_failed"
    delta_files = [ln.strip() for ln in delta_out.splitlines() if ln.strip()]
    impacted = [f for f in delta_files if path_impacts_job(job_name, f, reuse_domains)]
    if impacted:
        return False, f"main_delta_touched_domain:{impacted[0]}"
    return True, {
        "reusable": True,
        "reason": f"patch_id_match_zero_domain_delta ({len(delta_files)} unrelated base files)",
        "reused_from_sha": str(prev.get("commit_sha") or "")[:8],
        "reused_from_job": reused_from_job,
    }


def plan_rebase_reuse(
    cfg: DevKitConfig,
    *,
    base_ref: str,
    forge: str = "auto",
    github_client: Any = None,
    project_id: str = "",
    mr_iid: str = "",
    source_branch: str = "",
    current_run_id: str = "",
    labels: list[str] | None = None,
    auto_browser_smoke: bool = False,
    is_draft: bool = False,
    api_url: str = "",
    token: str = "",
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Compute a tamper-proof reuse plan across `cfg.ci_reuse_domains`."""
    src = env if env is not None else os.environ
    jobs = tuple(sorted(cfg.ci_reuse_domains.keys()))
    repo_root = cfg.repo_root
    _, base_sha = _git_text(repo_root, "rev-parse", f"{base_ref}^{{commit}}") if base_ref else (1, "")
    _, commit_sha = _git_text(repo_root, "rev-parse", "HEAD")
    patch_id = compute_patch_id(repo_root, base_sha) if base_sha else ""
    plan: dict[str, Any] = {
        "project_id": str(project_id),
        "mr_iid": str(mr_iid),
        "patch_id": patch_id,
        "base_sha": base_sha,
        "commit_sha": commit_sha,
        "jobs": {j: {"reusable": False, "reason": "no_prior_match"} for j in jobs},
    }
    if (
        str(src.get("CI_REBASE_DISABLE_REUSE") or "").strip() == "1"
        or str(src.get("AI_DEVKIT_REBASE_DISABLE_REUSE") or "").strip() == "1"
    ):
        for j in jobs:
            plan["jobs"][j]["reason"] = "disabled_by_env"
        return plan
    if is_draft or not (jobs and project_id and mr_iid and patch_id and base_sha):
        return plan

    eff_forge = cfg.detect_forge(explicit="" if forge == "auto" else forge, env=src)
    remaining = set(jobs)
    smoke_env = str(src.get("AI_DEVKIT_AUTO_BROWSER_SMOKE") or "").strip() == "1"
    if auto_browser_smoke or smoke_env or "qa:smoke" in {str(lb).lower() for lb in (labels or [])}:
        for j in list(remaining):
            if "frontend" in j:
                plan["jobs"][j]["reason"] = "browser_smoke_requires_fresh_build"
                remaining.discard(j)

    if eff_forge == "github":
        if not (github_client and source_branch):
            return plan
        cur_rid = str(current_run_id or src.get("GITHUB_RUN_ID", "")).strip()
        try:
            runs = github_client.list_workflow_runs(branch=source_branch, event="pull_request", per_page=15)
        except Exception:
            return plan
        checked = 0
        for run in runs:
            if not remaining or not isinstance(run, dict):
                break
            rid = str(run.get("id") or "")
            if not rid or rid == cur_rid or str(run.get("status") or "").lower() != "completed":
                continue
            checked += 1
            if checked > 6:
                break
            for j in list(remaining):
                try:
                    prev = github_client.download_artifact_json(rid, f"ci-verdict-{j}", ".json")
                except Exception:
                    continue
                ok, info = _evaluate_verdict(
                    repo_root=repo_root,
                    prev=prev,
                    job_name=j,
                    project_id=project_id,
                    mr_iid=mr_iid,
                    patch_id=patch_id,
                    base_sha=base_sha,
                    reuse_domains=cfg.ci_reuse_domains,
                    reused_from_job=int(rid) if rid.isdigit() else rid,
                )
                if ok and isinstance(info, dict):
                    plan["jobs"][j] = info
                    remaining.discard(j)
                elif isinstance(info, str) and info.startswith("main_delta_touched_domain:"):
                    plan["jobs"][j]["reason"] = info
                    remaining.discard(j)
        return plan

    gl_api, _, gl_tok = cfg.resolve_gitlab_auth(src)
    eff_api = (api_url or gl_api).rstrip("/")
    eff_tok = (token or gl_tok).strip()
    if not (eff_api and eff_tok):
        return plan
    cur_pid = str(current_run_id or src.get("CI_PIPELINE_ID", "")).strip()
    try:
        pipelines = gitlab_get_paginated(
            eff_api, eff_tok, f"projects/{project_id}/merge_requests/{mr_iid}/pipelines", per_page=15, max_pages=1
        )
    except Exception:
        return plan
    for pipe in pipelines[:6]:
        if not remaining:
            break
        pid = str(pipe.get("id") or "")
        if not pid or pid == cur_pid:
            continue
        try:
            pipe_jobs = gitlab_get_paginated(eff_api, eff_tok, f"projects/{project_id}/pipelines/{pid}/jobs", per_page=50, max_pages=1)
        except Exception:
            continue
        for j in list(remaining):
            matched = [pj for pj in pipe_jobs if pj.get("name") == j and pj.get("status") == "success"]
            if not matched:
                continue
            latest = max(matched, key=lambda pj: int(pj.get("id") or 0))
            prev = gitlab_download_artifact_json(eff_api, eff_tok, project_id, latest["id"], f"artifacts/ci-verdict-{j}.json")
            ok, info = _evaluate_verdict(
                repo_root=repo_root,
                prev=prev,
                job_name=j,
                project_id=project_id,
                mr_iid=mr_iid,
                patch_id=patch_id,
                base_sha=base_sha,
                reuse_domains=cfg.ci_reuse_domains,
                reused_from_job=int(latest["id"]),
            )
            if ok and isinstance(info, dict):
                plan["jobs"][j] = info
                remaining.discard(j)
            elif isinstance(info, str) and info.startswith("main_delta_touched_domain:"):
                plan["jobs"][j]["reason"] = info
                remaining.discard(j)
    return plan


def emit_job_verdict(
    repo_root: Path,
    plan_file: Path,
    job_name: str,
    output_path: Path,
    *,
    base_ref: str = "",
    project_id: str = "",
    mr_iid: str = "",
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Write a tamper-proof verdict artifact for a passing job using plan metadata or `base_ref`."""
    src = env if env is not None else os.environ
    patch_id = ""
    base_sha = ""
    commit_sha = ""
    eff_proj = str(project_id or src.get("CI_PROJECT_ID") or src.get("GITHUB_REPOSITORY") or "").strip()
    eff_mr = str(mr_iid or src.get("CI_MERGE_REQUEST_IID") or src.get("GITHUB_PR_NUMBER") or "").strip()
    if plan_file.is_file():
        try:
            plan = json.loads(plan_file.read_text(encoding="utf-8"))
            if isinstance(plan, dict):
                patch_id = str(plan.get("patch_id") or "")
                base_sha = str(plan.get("base_sha") or "")
                commit_sha = str(plan.get("commit_sha") or "")
                eff_proj = str(plan.get("project_id") or eff_proj)
                eff_mr = str(plan.get("mr_iid") or eff_mr)
        except Exception:
            pass
    if (not patch_id or not base_sha) and base_ref.strip():
        _, base_sha = _git_text(repo_root, "rev-parse", f"{base_ref.strip()}^{{commit}}")
        _, commit_sha = _git_text(repo_root, "rev-parse", "HEAD")
        patch_id = compute_patch_id(repo_root, base_sha) if base_sha else ""
    if not commit_sha:
        _, commit_sha = _git_text(repo_root, "rev-parse", "HEAD")
    if patch_id and base_sha:
        write_verdict(
            output_path,
            job_name=job_name,
            patch_id=patch_id,
            base_sha=base_sha,
            commit_sha=commit_sha,
            project_id=eff_proj,
            mr_iid=eff_mr,
        )
        return {"ok": True, "emitted": True, "job": job_name, "output": str(output_path), "patch_id": patch_id}
    return {"ok": True, "emitted": False, "job": job_name, "reason": "missing_patch_id_or_base"}


def check_job_reusable(repo_root: Path, plan_file: Path, job_name: str, verdict_out: Path | None = None) -> tuple[bool, str]:
    if not plan_file.is_file():
        return False, "plan_file_missing"
    try:
        plan = json.loads(plan_file.read_text(encoding="utf-8"))
    except Exception:
        return False, "plan_file_unreadable"
    rc_h, cur_head = _git_text(repo_root, "rev-parse", "HEAD")
    if rc_h != 0 or not cur_head or str(plan.get("commit_sha") or "").strip() != cur_head:
        return False, "head_sha_mismatch"
    info = (plan.get("jobs") or {}).get(job_name) or {}
    if not info.get("reusable"):
        return False, str(info.get("reason") or "not_reusable")
    if verdict_out is not None:
        write_verdict(
            verdict_out,
            job_name=job_name,
            patch_id=str(plan.get("patch_id") or ""),
            base_sha=str(plan.get("base_sha") or ""),
            commit_sha=cur_head,
            project_id=str(plan.get("project_id") or ""),
            mr_iid=str(plan.get("mr_iid") or ""),
            reused_from=str(info.get("reused_from_sha") or ""),
        )
    return True, f"reused from {info.get('reused_from_sha')} ({info.get('reason')})"
