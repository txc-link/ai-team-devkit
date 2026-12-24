"""Dual-forge CI (GitLab + GitHub) -> Multica board status notifier & instant unassigned MR/PR mirror.

Synchronizes GitLab MR & GitHub PR + default-branch merge pipelines onto Multica:
  - Dedicated `Work-Item: <PREFIX>-<N>` (not in ignore list): updates existing card description & status.
  - Otherwise (T3 Code / ADHOC PRs/MRs): promotes an existing `[WIP]` branch card in-place or creates an
    unassigned `[PR #<num>]` / `[MR !<iid>]` mirror card (never wakes or assigns a cloud Bot).
  - Status transitions: Draft -> `in_progress`, Ready -> `in_review`, merged -> `done`,
    closed (unmerged) -> `cancelled`, failed non-draft -> `blocked`.
  - On terminal PR transitions (`done` / `cancelled`), cascades the same terminal status to any matching
    non-terminal `[Fix-review]` / `[Fix-conflict]` sub-cards for that PR.
"""
from __future__ import annotations

import datetime as dt
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Any, Mapping, Sequence
import urllib.request

from ..config import DevKitConfig
from ..forge.gitlab import gitlab_request
from ..gates.scope_guard import resolve_allowed_paths
from ..multica import (
    BRANCH_MARKER_PREFIX,
    MR_MARKER_PREFIX,
    fetch_all_issues,
    match_multica_project,
    merge_t3_context_anchors,
    multica_request,
    parse_t3_context_anchor,
    resolve_multica_project_id,
    upsert_t3_context_anchor,
)
from ..orchestration.multica_properties import (
    build_issue_properties,
    build_workflow_handoff,
    is_typed_properties_enabled,
    merge_issue_properties,
    read_issue_properties,
    send_issue_with_property_fallback,
)
from ..tier_policy import classify_mr_tier
from .multica_reconcile import reconcile_multica_board_impl

CI_SYNC_START = "<!-- gitlab-ci-sync:start -->"
CI_SYNC_END = "<!-- gitlab-ci-sync:end -->"
GH_SYNC_START = "<!-- github-ci-sync:start -->"
GH_SYNC_END = "<!-- github-ci-sync:end -->"
GH_PR_MARKER_PREFIX = "github-pr-mirror"
GH_BRANCH_MARKER_PREFIX = "github-branch-mirror"
AUTHOR_MODEL_RE = re.compile(r"AI-Author-Model:\s*([^\s\r\n]+)", re.I)
GH_MERGE_PR_RE = re.compile(r"(?:Merge pull request #(\d+)|\(#(\d+)\))", re.I)
MERGE_MR_RE = re.compile(r"See merge request\s+[^\s!]+!(\d+)\b", re.I)
GH_PR_MARKER_RE = re.compile(r"<!--\s*github-pr-mirror:([^:]+):(\d+)\s*-->")
FIX_CARD_MARKER_RE = re.compile(r"<!--\s*(?:ai-devkit|github|gitlab)-fix-(?:review|conflict):([^:]+):(\d+):[^>]*-->")


def _build_fix_marker_re(extra_prefix: str = "") -> re.Pattern[str]:
    prefix = str(extra_prefix or "").strip()
    if not prefix:
        return FIX_CARD_MARKER_RE
    return re.compile(
        rf"<!--\s*(?:ai-devkit-fix-(?:review|conflict)|github-fix-(?:review|conflict)|gitlab-fix-(?:review|conflict)|{re.escape(prefix)}):([^:]+):(\d+):[^>]*-->"
    )


def _git_last_commit_message(repo_root: Path) -> str:
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_root), "log", "-n", "1", "--format=%B"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        return proc.stdout if proc.returncode == 0 else ""
    except Exception:
        return ""


def extract_work_item(texts: list[str], *, prefix: str, ignore: set[str] | None = None) -> str | None:
    ignored = {x.upper() for x in (ignore or set())}
    trailer_re = re.compile(rf"(?:^|\n)\s*Work-Item:\s*({re.escape(prefix)}-\d+)\b", re.I)
    inline_re = re.compile(rf"\b({re.escape(prefix)}-\d+)\b", re.I)
    for txt in texts:
        m = trailer_re.search(txt or "")
        if m and m.group(1).upper() not in ignored:
            return m.group(1).upper()
    for txt in texts:
        if "\n" in (txt or "") and "Work-Item:" in (txt or ""):
            continue
        for m in inline_re.finditer(txt or ""):
            if m.group(1).upper() not in ignored:
                return m.group(1).upper()
    return None


def extract_mr_iid_from_commit(texts: list[str]) -> int | None:
    for txt in texts:
        m = MERGE_MR_RE.search(txt or "")
        if m and m.group(1).isdigit():
            return int(m.group(1))
    return None


def lookup_mr_iid_by_commit(
    api_base: str,
    project_id: str,
    commit_sha: str,
    *,
    token: str = "",
    job_token: str = "",
) -> int | None:
    """Resolve FF-merged MR IID via GitLab commit->merge_requests API."""
    if not (api_base and project_id and commit_sha and (token or job_token)):
        return None
    try:
        mrs = gitlab_request(
            api_base,
            token,
            f"projects/{project_id}/repository/commits/{commit_sha}/merge_requests",
            job_token=job_token,
            timeout=10,
        )
        if isinstance(mrs, list):
            merged = [m for m in mrs if isinstance(m, dict) and m.get("state") == "merged" and m.get("iid")]
            pick = merged[0] if merged else (mrs[0] if mrs and isinstance(mrs[0], dict) and mrs[0].get("iid") else None)
            if pick:
                return int(pick["iid"])
    except Exception:
        pass
    return None


def resolve_gitlab_pipeline_outcome(
    api_base: str,
    project_id: str,
    pipeline_id: str,
    *,
    token: str = "",
    job_token: str = "",
    current_job: str = "multica-notify",
    fallback_status: str = "completed",
) -> tuple[str, list[str], list[dict[str, Any]]]:
    """Query upstream jobs in a GitLab pipeline to compute `(verdict, detail_jobs, failed_job_objs)`."""
    if not (api_base and project_id and pipeline_id and (token or job_token)):
        return fallback_status, [], []
    try:
        jobs = gitlab_request(
            api_base,
            token,
            f"projects/{project_id}/pipelines/{pipeline_id}/jobs?per_page=100",
            job_token=job_token,
            timeout=10,
        )
    except Exception:
        return fallback_status, [], []
    if not isinstance(jobs, list):
        return fallback_status, [], []
    latest_by_name: dict[str, dict[str, Any]] = {}
    for job in jobs:
        if not isinstance(job, dict):
            continue
        name = str(job.get("name") or "")
        if not name or name == current_job:
            continue
        prev = latest_by_name.get(name)
        if prev is None or int(job.get("id") or 0) > int(prev.get("id") or 0):
            latest_by_name[name] = job
    failed_required: list[str] = []
    failed_objs: list[dict[str, Any]] = []
    running_required: list[str] = []
    passed_required = 0
    for name, job in latest_by_name.items():
        if job.get("allow_failure"):
            continue
        st = str(job.get("status") or "").lower()
        if st in ("failed", "canceled"):
            failed_required.append(name)
            failed_objs.append(job)
        elif st in ("running", "pending", "created"):
            running_required.append(name)
        elif st == "success":
            passed_required += 1
    if failed_required:
        failed_objs.sort(key=lambda j: str(j.get("name") or ""))
        return "failed", sorted(failed_required), failed_objs
    if running_required:
        return "running", sorted(running_required), []
    if passed_required > 0:
        return "passed", [], []
    return fallback_status, [], []


def extract_pr_number_from_commit(texts: list[str]) -> int | None:
    for txt in texts:
        m = GH_MERGE_PR_RE.search(txt or "")
        if m:
            raw = m.group(1) or m.group(2)
            if raw and raw.isdigit():
                return int(raw)
    return None


def _lookup_pr_number_by_commit(api_url: str, repo: str, sha: str, token: str = "") -> int | None:
    if not (api_url and repo and sha):
        return None
    hdrs = {"Accept": "application/vnd.github+json", "User-Agent": "ai-team-devkit"}
    if token:
        hdrs["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(
        f"{api_url.rstrip('/')}/repos/{repo.strip('/')}/commits/{sha}/pulls", headers=hdrs
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            items = json.loads(resp.read().decode("utf-8"))
        if isinstance(items, list):
            merged = [p for p in items if isinstance(p, dict) and p.get("merged_at") and p.get("number")]
            pick = merged[0] if merged else (items[0] if items and isinstance(items[0], dict) and items[0].get("number") else None)
            if pick:
                return int(pick["number"])
    except Exception:
        pass
    return None


def compute_board_status(
    *,
    is_default_branch_merge: bool,
    is_draft: bool,
    pipeline_status: str,
    pr_state: str = "",
    is_merged: bool = False,
) -> str:
    norm = str(pipeline_status or "").strip().lower()
    if is_merged or is_default_branch_merge:
        return "done"
    if str(pr_state or "").strip().lower() == "closed":
        return "cancelled"
    if norm in ("canceled", "cancelled", "skipped"):
        return ""
    if is_draft:
        return "in_progress"
    if norm in ("failed", "failure", "timed_out"):
        return "blocked"
    return "in_review"


def upsert_ci_sync_block(
    existing_desc: str,
    sync_block: str,
    *,
    start_marker: str = CI_SYNC_START,
    end_marker: str = CI_SYNC_END,
) -> str:
    block = f"{start_marker}\n{sync_block.strip()}\n{end_marker}"
    pattern = re.compile(rf"{re.escape(start_marker)}.*?{re.escape(end_marker)}", flags=re.S)
    if pattern.search(existing_desc):
        return pattern.sub(lambda _m: block, existing_desc).strip()
    return (existing_desc.rstrip() + "\n\n" + block).strip() if existing_desc.strip() else block


def _load_github_event(env: Mapping[str, str]) -> dict[str, Any]:
    path_raw = str(env.get("GITHUB_EVENT_PATH") or "").strip()
    if not path_raw:
        return {}
    fp = Path(path_raw)
    if not fp.is_file():
        return {}
    try:
        loaded = json.loads(fp.read_text(encoding="utf-8", errors="ignore"))
        return loaded if isinstance(loaded, dict) else {}
    except Exception:
        return {}


def _cascade_fix_subcards(
    url: str,
    token: str,
    ws_id: str,
    issues: list[dict[str, Any]],
    *,
    repo: str,
    pr_num: int,
    target_status: str,
    sync_summary: str,
    sync_start: str,
    sync_end: str,
    exclude_id: str = "",
    fix_marker_prefix: str = "",
) -> list[str]:
    marker_re = _build_fix_marker_re(fix_marker_prefix)
    cascaded: list[str] = []
    for it in issues:
        if str(it.get("id") or "") == exclude_id:
            continue
        cur = str(it.get("status") or "").lower()
        if cur in ("done", "cancelled"):
            continue
        desc = str(it.get("description") or "")
        m = marker_re.search(desc)
        if m and m.group(1).lower() == repo.lower() and int(m.group(2)) == pr_num:
            new_desc = upsert_ci_sync_block(desc, sync_summary, start_marker=sync_start, end_marker=sync_end)
            multica_request(
                url, token, ws_id, "PUT", f"/api/issues/{it['id']}",
                {"title": it.get("title"), "description": new_desc, "status": target_status},
            )
            cascaded.append(str(it.get("identifier") or it.get("id") or ""))
    return cascaded


def sync_ci_event_to_multica(
    cfg: DevKitConfig,
    *,
    forge: str = "auto",
    mr_iid: int | None = None,
    pr_number: int | None = None,
    mr_title: str = "",
    mr_url: str = "",
    source_branch: str = "",
    target_branch: str = "",
    commit_message: str = "",
    pipeline_url: str = "",
    pipeline_status: str = "success",
    is_draft: bool = False,
    is_default_branch_merge: bool = False,
    work_item_override: str = "",
    mode: str = "description",
    auto_mirror: bool = True,
    run_diagnostics: bool = True,
    labels: Sequence[str] | None = None,
    changed_paths: Sequence[str] | None = None,
    dry_run: bool = False,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    src = env if env is not None else os.environ
    eff_forge = cfg.detect_forge(explicit="" if forge == "auto" else forge, env=src)
    is_gh = eff_forge == "github"

    item_num = pr_number if pr_number is not None else mr_iid
    eff_title = mr_title
    eff_url = mr_url
    eff_src_br = source_branch
    eff_tgt_br = target_branch or cfg.default_branch
    eff_commit_msg = commit_message
    eff_pipe_url = pipeline_url
    eff_draft = is_draft
    eff_default_merge = is_default_branch_merge
    eff_status = str(pipeline_status or "auto").strip()
    pr_state = ""
    is_merged = False
    detail_jobs: list[str] = []
    failed_job_objs: list[dict[str, Any]] = []
    mr_desc = ""
    pr_body = ""
    gl_api = gl_tok = gl_job_tok = ""
    sha_short = ""
    eff_labels: list[str] = [str(lb).strip() for lb in labels if str(lb).strip()] if labels is not None else []
    eff_paths: list[str] = [str(p).strip() for p in changed_paths if str(p).strip()] if changed_paths is not None else []

    if is_gh:
        if eff_status in ("auto", "completed", ""):
            eff_status = "success"
        ev = _load_github_event(src)
        pr_obj = ev.get("pull_request") if isinstance(ev.get("pull_request"), dict) else {}
        if item_num is None:
            raw_num = str(src.get("GITHUB_PR_NUMBER") or pr_obj.get("number") or "").strip()
            item_num = int(raw_num) if raw_num.isdigit() else None
        if not eff_title:
            eff_title = str(pr_obj.get("title") or "")
        if not eff_url:
            eff_url = str(pr_obj.get("html_url") or "")
        if not eff_src_br:
            eff_src_br = str(src.get("GITHUB_HEAD_REF") or (pr_obj.get("head") or {}).get("ref") or src.get("GITHUB_REF_NAME") or "")
        if not target_branch:
            eff_tgt_br = str(src.get("GITHUB_BASE_REF") or (pr_obj.get("base") or {}).get("ref") or cfg.default_branch)
        if not eff_commit_msg:
            head_commit = ev.get("head_commit") if isinstance(ev.get("head_commit"), dict) else {}
            eff_commit_msg = str(src.get("GITHUB_PR_BODY") or pr_obj.get("body") or head_commit.get("message") or "")
        pr_body = str(src.get("GITHUB_PR_BODY") or pr_obj.get("body") or "")
        if not eff_pipe_url and src.get("GITHUB_RUN_ID") and src.get("GITHUB_REPOSITORY"):
            srv = str(src.get("GITHUB_SERVER_URL") or "https://github.com").rstrip("/")
            eff_pipe_url = f"{srv}/{src['GITHUB_REPOSITORY']}/actions/runs/{src['GITHUB_RUN_ID']}"
        if pr_obj:
            pr_state = str(pr_obj.get("state") or "").lower()
            is_merged = bool(pr_obj.get("merged") or pr_obj.get("merged_at"))
            if labels is None and isinstance(pr_obj.get("labels"), list):
                eff_labels = [nm.strip() for lb in pr_obj["labels"] for nm in (lb.get("name") if isinstance(lb, Mapping) else lb,) if isinstance(nm, str) and nm.strip()]
        if changed_paths is None and isinstance(ev.get("head_commit"), dict):
            hc = ev["head_commit"]
            eff_paths = [p.strip() for k in ("added", "modified", "removed") for p in (hc.get(k) if isinstance(hc.get(k), list) else ()) if isinstance(p, str) and p.strip()]
        if not eff_draft:
            eff_draft = bool(pr_obj.get("draft")) or eff_title.lower().startswith(("draft:", "wip:", "[draft]", "[wip]"))
        if not eff_default_merge and not pr_obj and eff_src_br == cfg.default_branch:
            eff_default_merge = True
        pid = str(src.get("GITHUB_REPOSITORY") or cfg.github_repo or cfg.project_slug or "repo")
        if item_num is None and eff_default_merge:
            item_num = extract_pr_number_from_commit([eff_commit_msg, eff_title])
            if item_num is None and str(src.get("GITHUB_SHA") or "").strip():
                api_url = str(src.get("GITHUB_API_URL") or cfg.github_api_url or "https://api.github.com")
                item_num = _lookup_pr_number_by_commit(
                    api_url, pid, str(src["GITHUB_SHA"]).strip(),
                    token=str(src.get("GITHUB_TOKEN") or src.get("GH_TOKEN") or "").strip(),
                )
        mr_marker = f"<!-- {GH_PR_MARKER_PREFIX}:{pid}:{item_num} -->" if item_num else ""
        br_marker = f"<!-- {GH_BRANCH_MARKER_PREFIX}:{pid}:{eff_src_br} -->" if (eff_src_br and eff_src_br != cfg.default_branch) else ""
        sync_start, sync_end = GH_SYNC_START, GH_SYNC_END
        card_prefix = f"[PR #{item_num}]" if item_num else ""
        forge_label = "GitHub"
        ref_label = "PR 链接"
        auto_label = "**GitHub PR 自动镜像**（未指派云端 Bot）"
    else:
        gl_api, cfg_proj, gl_tok = cfg.resolve_gitlab_auth(src)
        gl_job_tok = str(src.get("CI_JOB_TOKEN") or "").strip()
        pid = str(src.get("CI_PROJECT_ID") or cfg_proj or "repo").strip() or "repo"
        mr_desc = str(src.get("CI_MERGE_REQUEST_DESCRIPTION") or "")
        if labels is None and src.get("CI_MERGE_REQUEST_LABELS"):
            eff_labels = [x.strip() for x in str(src["CI_MERGE_REQUEST_LABELS"]).split(",") if x.strip()]
        if not eff_commit_msg:
            eff_commit_msg = str(src.get("CI_COMMIT_MESSAGE") or "") or _git_last_commit_message(cfg.repo_root)
        if not eff_title:
            eff_title = (
                str(src.get("CI_MERGE_REQUEST_TITLE") or "").strip()
                or str(src.get("CI_COMMIT_TITLE") or "").strip()
                or (eff_commit_msg.splitlines()[0].strip() if eff_commit_msg.strip() else "")
            )
        if not eff_src_br:
            eff_src_br = str(
                src.get("CI_MERGE_REQUEST_SOURCE_BRANCH_NAME")
                or src.get("CI_COMMIT_BRANCH")
                or src.get("CI_COMMIT_REF_NAME")
                or ""
            ).strip()
        if not target_branch:
            eff_tgt_br = str(
                src.get("CI_MERGE_REQUEST_TARGET_BRANCH_NAME")
                or src.get("CI_DEFAULT_BRANCH")
                or cfg.default_branch
            ).strip()
        if not eff_pipe_url:
            eff_pipe_url = str(src.get("CI_PIPELINE_URL") or "").strip()
        ci_default_br = str(src.get("CI_DEFAULT_BRANCH") or cfg.default_branch).strip()
        if not eff_default_merge:
            ci_br = str(src.get("CI_COMMIT_BRANCH") or "").strip()
            eff_default_merge = bool(ci_br and ci_br == ci_default_br) or (not item_num and eff_src_br == cfg.default_branch)
        commit_sha = str(src.get("CI_COMMIT_SHA") or "").strip()
        sha_short = str(src.get("CI_COMMIT_SHORT_SHA") or commit_sha[:8]).strip()
        if item_num is None:
            raw_iid = str(src.get("CI_MERGE_REQUEST_IID") or "").strip()
            item_num = int(raw_iid) if raw_iid.isdigit() else None
        if item_num is None:
            item_num = extract_mr_iid_from_commit([eff_commit_msg, eff_title])
        if item_num is None and commit_sha and gl_api and (gl_tok or gl_job_tok):
            item_num = lookup_mr_iid_by_commit(gl_api, pid, commit_sha, token=gl_tok, job_token=gl_job_tok)
        if not eff_url:
            eff_url = str(src.get("CI_MERGE_REQUEST_URL") or "").strip()
            if not eff_url and item_num and src.get("CI_PROJECT_URL"):
                eff_url = f"{str(src['CI_PROJECT_URL']).rstrip('/')}/-/merge_requests/{item_num}"
        if not eff_draft:
            eff_draft = eff_title.lower().startswith(("draft:", "wip:", "[draft]", "[wip]"))
        if eff_status in ("auto", "running", "completed", ""):
            fb_status = "running" if eff_status == "running" else "success"
            pipe_id = str(src.get("CI_PIPELINE_ID") or "").strip()
            cur_job = str(src.get("CI_JOB_NAME") or "multica-notify").strip()
            eff_status, detail_jobs, failed_job_objs = resolve_gitlab_pipeline_outcome(
                gl_api, pid, pipe_id, token=gl_tok, job_token=gl_job_tok, current_job=cur_job, fallback_status=fb_status
            )
        mr_marker = f"<!-- {MR_MARKER_PREFIX}:{pid}:{item_num} -->" if item_num else ""
        br_marker = (
            f"<!-- {BRANCH_MARKER_PREFIX}:{pid}:{eff_src_br} -->"
            if (eff_src_br and eff_src_br != cfg.default_branch)
            else ""
        )
        sync_start, sync_end = CI_SYNC_START, CI_SYNC_END
        card_prefix = f"[MR !{item_num}]" if item_num else ""
        forge_label = "GitLab"
        ref_label = "MR 链接"
        auto_label = "**GitLab MR 自动镜像**（未指派云端沙盒）"

    url, ws_id, token = cfg.resolve_multica_auth(src)
    pr_ctx = parse_t3_context_anchor(pr_body or mr_desc) or parse_t3_context_anchor(eff_commit_msg)
    status = compute_board_status(
        is_default_branch_merge=eff_default_merge,
        is_draft=eff_draft,
        pipeline_status=eff_status,
        pr_state=pr_state,
        is_merged=is_merged,
    )
    if not status:
        return {
            "ok": True,
            "skipped": True,
            "forge": eff_forge,
            "reason": f"transient pipeline status {eff_status!r} ignored (never marks board blocked)",
        }
    if work_item_override.strip():
        work_item = extract_work_item([work_item_override.strip()], prefix=cfg.work_item_prefix, ignore=set())
    else:
        work_item = extract_work_item(
            [eff_commit_msg, mr_desc, eff_title, eff_src_br],
            prefix=cfg.work_item_prefix,
            ignore=set(cfg.multica_ignore_work_items),
        )
    m_author = AUTHOR_MODEL_RE.search(f"{mr_desc}\n{eff_commit_msg}")
    author_model = m_author.group(1) if m_author else "unknown"

    diag_addon = ""
    if not is_gh and run_diagnostics and not dry_run and gl_api and (gl_tok or gl_job_tok):
        try:
            from . import failure_diagnoser as _diag

            if eff_status == "failed" and failed_job_objs:
                diagnostics = _diag.diagnose_failed_jobs_gitlab(
                    gl_api,
                    pid,
                    failed_job_objs,
                    token=gl_tok,
                    job_token=gl_job_tok,
                    source_branch=eff_src_br,
                    target_branch=eff_tgt_br,
                )
                diag_addon = _diag.render_multica_failure_addon(diagnostics)
                if item_num and gl_tok and diagnostics:
                    note_body = _diag.render_diagnostic_comment(
                        ref_label=f"MR `!{item_num}`",
                        sha=sha_short or "local",
                        pipeline_url=eff_pipe_url,
                        verdict=eff_status,
                        diagnostics=diagnostics,
                        marker=cfg.diag_marker,
                    )
                    _diag.upsert_gitlab_diagnostic_note(
                        gl_api, pid, item_num, gl_tok, note_body, marker=cfg.diag_marker, only_if_exists=False
                    )
            elif eff_status in ("passed", "success") and item_num and gl_tok:
                note_body = _diag.render_diagnostic_comment(
                    ref_label=f"MR `!{item_num}`",
                    sha=sha_short or "local",
                    pipeline_url=eff_pipe_url,
                    verdict=eff_status,
                    diagnostics=[],
                    marker=cfg.diag_marker,
                )
                _diag.upsert_gitlab_diagnostic_note(
                    gl_api, pid, item_num, gl_tok, note_body, marker=cfg.diag_marker, only_if_exists=True
                )
        except Exception as exc:
            print(f"[multica_notify] WARN: non-blocking CI diagnostic error: {exc}", file=sys.stderr)

    detail_suffix = f" (`{', '.join(detail_jobs)}`)" if detail_jobs else ""
    sync_summary = "\n".join(
        [
            f"- **{forge_label} 状态**：流水线 `{eff_status}`{detail_suffix} | 目标看板态 `{status}`",
            f"- **分支**：`{eff_src_br}` -> `{eff_tgt_br}` | **作者模型**：`{author_model}`",
            *([f"- **{ref_label}**：{eff_url}"] if eff_url else []),
            *([f"- **流水线**：{eff_pipe_url}"] if eff_pipe_url else []),
        ]
    ) + diag_addon

    matched_project = ""
    project_id: str | None = None
    if getattr(cfg, "multica_projects", None):
        mp = match_multica_project(cfg, labels=eff_labels, paths=eff_paths)
        matched_project = str(mp["name"]).strip() if mp else ""
        project_id = resolve_multica_project_id(cfg, labels=eff_labels, paths=eff_paths, projects=() if dry_run else None, env=src)

    eff_tier = classify_mr_tier({"labels": eff_labels, "description": pr_body or mr_desc}, eff_paths, cfg) if (eff_labels or eff_paths or pr_body or mr_desc) else ""
    allowed_pats, _ = resolve_allowed_paths(cfg.repo_root, pr_body or mr_desc)
    typed_props = build_issue_properties(
        risk_tier=eff_tier, mr_iid=item_num, work_item=work_item or "", allowed_paths=allowed_pats, ci_status=eff_status
    )
    emit_typed_props = is_typed_properties_enabled(src)

    if dry_run:
        return {
            "dry_run": True,
            "forge": eff_forge,
            "work_item": work_item,
            "mr_iid": item_num,
            "pr_number": item_num if is_gh else None,
            "pipeline_status": eff_status,
            "target_status": status,
            "mr_marker": mr_marker,
            "sync_summary": sync_summary,
            **({"properties": typed_props} if typed_props else {}),
            **({"matched_project": matched_project} if matched_project else {}),
            **({"project_id": project_id} if project_id else {}),
            **({"t3_context": pr_ctx} if pr_ctx else {}),
        }
    if not (url and ws_id and token):
        return {"skipped": True, "reason": "MULTICA_URL / MULTICA_WORKSPACE_ID / MULTICA_TOKEN not configured"}

    if not is_gh and pr_ctx is None and item_num and gl_api and (gl_tok or gl_job_tok):
        try:
            full_mr = gitlab_request(
                gl_api, gl_tok, f"projects/{pid}/merge_requests/{item_num}",
                job_token=gl_job_tok, timeout=5,
            )
            if isinstance(full_mr, Mapping):
                pr_ctx = parse_t3_context_anchor(str(full_mr.get("description") or ""))
        except Exception:
            pass

    issues = fetch_all_issues(url, token, ws_id)
    target_issue: dict[str, Any] | None = None
    if work_item:
        target_issue = next((it for it in issues if str(it.get("identifier") or "").upper() == work_item), None)
        if target_issue is None:
            target_issue = next((it for it in issues if str(read_issue_properties(it, work_item_prefix=cfg.work_item_prefix).get("work_item") or "").upper() == work_item), None)
    if target_issue is None and item_num is not None:
        target_issue = next((it for it in issues if read_issue_properties(it).get("mr_iid") == item_num and not FIX_CARD_MARKER_RE.search(str(it.get("description") or ""))), None)
    if target_issue is None and mr_marker:
        target_issue = next((it for it in issues if mr_marker in str(it.get("description") or "")), None)
    if target_issue is None and not is_gh and item_num is not None:
        title_pfx = f"[MR !{item_num}]"
        target_issue = next((it for it in issues if str(it.get("title") or "").startswith(title_pfx)), None)
    if target_issue is None and br_marker:
        target_issue = next((it for it in issues if br_marker in str(it.get("description") or "")), None)
    if target_issue is None and is_gh and eff_src_br and eff_src_br != cfg.default_branch:
        legacy_br_re = re.compile(rf"<!--\s*{re.escape(BRANCH_MARKER_PREFIX)}:[^:]+:{re.escape(eff_src_br)}\s*-->")
        target_issue = next((it for it in issues if legacy_br_re.search(str(it.get("description") or ""))), None)

    cascaded: list[str] = []
    if target_issue is not None:
        handoff = build_workflow_handoff(str(target_issue.get("status") or ""), status, ci_status=eff_status, risk_tier=eff_tier)
        if handoff["blocked_by_terminal"]:
            return {
                "ok": True,
                "forge": eff_forge,
                "action": "skipped_terminal_done",
                "identifier": target_issue.get("identifier"),
                "status": "done",
            }
        merged_props = merge_issue_properties(target_issue, typed_props) if (emit_typed_props and typed_props) else None
        card_ctx = parse_t3_context_anchor(str(target_issue.get("description") or ""))
        merged_ctx = merge_t3_context_anchors(card_ctx, pr_ctx, branch=eff_src_br, pr=item_num)
        if mode == "comment":
            multica_request(url, token, ws_id, "POST", f"/api/issues/{target_issue['id']}/comments", {"content": sync_summary})
            need_pid = bool(project_id and not target_issue.get("project_id"))
            ctx_changed = bool(merged_ctx and merged_ctx != card_ctx)
            if status != str(target_issue.get("status") or "") or need_pid or ctx_changed or merged_props:
                put_body: dict[str, Any] = {"title": target_issue.get("title"), "status": handoff["status"]}
                if need_pid:
                    put_body["project_id"] = project_id
                if ctx_changed and merged_ctx:
                    put_body["description"] = upsert_t3_context_anchor(str(target_issue.get("description") or ""), merged_ctx)
                send_issue_with_property_fallback(
                    multica_request, url, token, ws_id, "PUT", f"/api/issues/{target_issue['id']}",
                    put_body, properties=merged_props, workflow=handoff["workflow"] if emit_typed_props else None,
                )
        else:
            desc = str(target_issue.get("description") or "")
            if mr_marker and mr_marker not in desc:
                desc = f"{mr_marker}\n{desc}"
            new_desc = upsert_ci_sync_block(desc, sync_summary, start_marker=sync_start, end_marker=sync_end)
            if merged_ctx:
                new_desc = upsert_t3_context_anchor(new_desc, merged_ctx)
            new_title = (
                f"{card_prefix} {eff_title}".strip()[:160]
                if (card_prefix and str(target_issue.get("title") or "").startswith("[WIP]"))
                else target_issue.get("title")
            )
            payload = {"title": new_title, "description": new_desc, "status": handoff["status"]}
            if project_id and not target_issue.get("project_id"):
                payload["project_id"] = project_id
            send_issue_with_property_fallback(
                multica_request, url, token, ws_id, "PUT", f"/api/issues/{target_issue['id']}",
                payload, properties=merged_props, workflow=handoff["workflow"] if emit_typed_props else None,
            )
        if status in ("done", "cancelled") and item_num is not None:
            cascaded = _cascade_fix_subcards(
                url, token, ws_id, issues,
                repo=pid, pr_num=item_num, target_status=status,
                sync_summary=sync_summary, sync_start=sync_start, sync_end=sync_end,
                exclude_id=str(target_issue.get("id") or ""),
                fix_marker_prefix=cfg.fix_marker_prefix,
            )
        out: dict[str, Any] = {"ok": True, "forge": eff_forge, "action": "updated", "identifier": target_issue.get("identifier"), "status": status}
        if cascaded:
            out["cascaded_fix_cards"] = cascaded
        return out

    if not auto_mirror or not item_num:
        return {"skipped": True, "reason": "no matching card and auto-mirror disabled or missing pr/mr number"}

    if status in ("done", "cancelled"):
        cascaded = _cascade_fix_subcards(
            url, token, ws_id, issues,
            repo=pid, pr_num=item_num, target_status=status,
            sync_summary=sync_summary, sync_start=sync_start, sync_end=sync_end,
            fix_marker_prefix=cfg.fix_marker_prefix,
        )
        if cascaded:
            return {"ok": True, "forge": eff_forge, "action": "cascaded_only", "status": status, "cascaded_fix_cards": cascaded}
        return {"skipped": True, "reason": f"{forge_label} #{item_num} already {status} and no mirror card found"}

    header_markers = "\n".join(x for x in (mr_marker, br_marker) if x)
    desc = upsert_ci_sync_block(f"{header_markers}\n{auto_label}", sync_summary, start_marker=sync_start, end_marker=sync_end)
    if pr_ctx:
        merged_new = merge_t3_context_anchors(None, pr_ctx, branch=eff_src_br, pr=item_num)
        if merged_new:
            desc = upsert_t3_context_anchor(desc, merged_new)
    create_payload: dict[str, Any] = {"title": f"{card_prefix} {eff_title or eff_src_br}"[:160], "description": desc, "status": status}
    if project_id:
        create_payload["project_id"] = project_id
    created = send_issue_with_property_fallback(
        multica_request, url, token, ws_id, "POST", "/api/issues", create_payload,
        properties=typed_props if (emit_typed_props and typed_props) else None,
    )
    return {"ok": True, "forge": eff_forge, "action": "created", "identifier": created.get("identifier"), "status": status}


def reconcile_multica_board(
    cfg: DevKitConfig,
    client: Any,
    *,
    repo_slug: str = "",
    dry_run: bool = False,
    env: Mapping[str, str] | None = None,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    """Reconcile non-terminal GitHub PR mirrors, manual PR links, fix sub-cards & orphan `[WIP]` cards."""
    return reconcile_multica_board_impl(
        cfg,
        client,
        repo_slug=repo_slug,
        dry_run=dry_run,
        env=env,
        fetch_issues_fn=fetch_all_issues,
        request_fn=multica_request,
        now=now,
        warn_fn=lambda msg: print(msg, file=sys.stderr, flush=True),
    )
