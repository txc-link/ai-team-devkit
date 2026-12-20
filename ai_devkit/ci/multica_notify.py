"""Dual-forge CI (GitLab + GitHub) -> Multica board status notifier & instant unassigned MR/PR mirror.

Synchronizes GitLab MR & GitHub PR + default-branch merge pipelines onto Multica:
  - Dedicated `Work-Item: <PREFIX>-<N>` (not in ignore list): updates existing card description & status.
  - Otherwise (T3 Code / ADHOC PRs/MRs): promotes an existing `[WIP]` branch card in-place or creates an
    unassigned `[PR #<num>]` / `[MR !<iid>]` mirror card (never wakes or assigns a cloud Bot).
  - Status transitions: Draft -> `in_progress`, Ready -> `in_review`, merged main success -> `done`,
    failed non-draft -> `blocked`.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
from typing import Any, Mapping

from ..config import DevKitConfig
from ..multica import BRANCH_MARKER_PREFIX, MR_MARKER_PREFIX, fetch_all_issues, multica_request

CI_SYNC_START = "<!-- gitlab-ci-sync:start -->"
CI_SYNC_END = "<!-- gitlab-ci-sync:end -->"
GH_SYNC_START = "<!-- github-ci-sync:start -->"
GH_SYNC_END = "<!-- github-ci-sync:end -->"
GH_PR_MARKER_PREFIX = "github-pr-mirror"
GH_BRANCH_MARKER_PREFIX = "github-branch-mirror"
AUTHOR_MODEL_RE = re.compile(r"AI-Author-Model:\s*([^\s\r\n]+)", re.I)


def extract_work_item(texts: list[str], *, prefix: str, ignore: set[str] | None = None) -> str | None:
    ignored = {x.upper() for x in (ignore or set())}
    trailer_re = re.compile(rf"(?:^|\n)\s*Work-Item:\s*({re.escape(prefix)}-\d+)\b", re.I)
    inline_re = re.compile(rf"\b({re.escape(prefix)}-\d+)\b", re.I)
    for txt in texts:
        m = trailer_re.search(txt or "")
        if m and m.group(1).upper() not in ignored:
            return m.group(1).upper()
    for txt in texts:
        for m in inline_re.finditer(txt or ""):
            if m.group(1).upper() not in ignored:
                return m.group(1).upper()
    return None


def compute_board_status(
    *,
    is_default_branch_merge: bool,
    is_draft: bool,
    pipeline_status: str,
) -> str:
    norm = str(pipeline_status or "").strip().lower()
    if is_default_branch_merge and norm in ("success", "passed"):
        return "done"
    if is_draft:
        return "in_progress"
    if norm in ("failed", "failure", "canceled", "cancelled", "timed_out"):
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
        return pattern.sub(block, existing_desc).strip()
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

    if is_gh:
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
        if not eff_pipe_url and src.get("GITHUB_RUN_ID") and src.get("GITHUB_REPOSITORY"):
            srv = str(src.get("GITHUB_SERVER_URL") or "https://github.com").rstrip("/")
            eff_pipe_url = f"{srv}/{src['GITHUB_REPOSITORY']}/actions/runs/{src['GITHUB_RUN_ID']}"
        if not eff_draft:
            eff_draft = bool(pr_obj.get("draft")) or eff_title.lower().startswith(("draft:", "wip:", "[draft]", "[wip]"))
        if not eff_default_merge and not item_num and eff_src_br == cfg.default_branch:
            eff_default_merge = True
        pid = str(src.get("GITHUB_REPOSITORY") or cfg.github_repo or cfg.project_slug or "repo")
        mr_marker = f"<!-- {GH_PR_MARKER_PREFIX}:{pid}:{item_num} -->" if item_num else ""
        br_marker = f"<!-- {GH_BRANCH_MARKER_PREFIX}:{pid}:{eff_src_br} -->" if eff_src_br else ""
        sync_start, sync_end = GH_SYNC_START, GH_SYNC_END
        card_prefix = f"[PR #{item_num}]" if item_num else ""
        forge_label = "GitHub"
        ref_label = "PR 链接"
        auto_label = "**GitHub PR 自动镜像**（未指派云端 Bot）"
    else:
        pid = cfg.gitlab_project_id or src.get("CI_PROJECT_ID") or "repo"
        mr_marker = f"<!-- {MR_MARKER_PREFIX}:{pid}:{item_num} -->" if item_num else ""
        br_marker = f"<!-- {BRANCH_MARKER_PREFIX}:{pid}:{eff_src_br} -->" if eff_src_br else ""
        sync_start, sync_end = CI_SYNC_START, CI_SYNC_END
        card_prefix = f"[MR !{item_num}]" if item_num else ""
        forge_label = "GitLab"
        ref_label = "MR 链接"
        auto_label = "**GitLab MR 自动镜像**（未指派云端沙盒）"

    url, ws_id, token = cfg.resolve_multica_auth(src)
    status = compute_board_status(
        is_default_branch_merge=eff_default_merge,
        is_draft=eff_draft,
        pipeline_status=pipeline_status,
    )
    work_item = extract_work_item(
        [eff_commit_msg, eff_title, eff_src_br],
        prefix=cfg.work_item_prefix,
        ignore=set(cfg.multica_ignore_work_items),
    )
    m_author = AUTHOR_MODEL_RE.search(eff_commit_msg or "")
    author_model = m_author.group(1) if m_author else "unknown"

    sync_summary = "\n".join(
        [
            f"- **{forge_label} 状态**：流水线 `{pipeline_status}` | 目标看板态 `{status}`",
            f"- **分支**：`{eff_src_br}` -> `{eff_tgt_br}` | **作者模型**：`{author_model}`",
            *([f"- **{ref_label}**：{eff_url}"] if eff_url else []),
            *([f"- **流水线**：{eff_pipe_url}"] if eff_pipe_url else []),
        ]
    )

    if dry_run:
        return {
            "dry_run": True,
            "forge": eff_forge,
            "work_item": work_item,
            "mr_iid": item_num,
            "pr_number": item_num if is_gh else None,
            "target_status": status,
            "mr_marker": mr_marker,
            "sync_summary": sync_summary,
        }
    if not (url and ws_id and token):
        return {"skipped": True, "reason": "MULTICA_URL / MULTICA_WORKSPACE_ID / MULTICA_TOKEN not configured"}

    issues = fetch_all_issues(url, token, ws_id)
    target_issue: dict[str, Any] | None = None
    if work_item:
        target_issue = next((it for it in issues if str(it.get("identifier") or "").upper() == work_item), None)
    if target_issue is None and mr_marker:
        target_issue = next((it for it in issues if mr_marker in str(it.get("description") or "")), None)
    if target_issue is None and br_marker:
        target_issue = next((it for it in issues if br_marker in str(it.get("description") or "")), None)

    if target_issue is not None:
        desc = str(target_issue.get("description") or "")
        if mr_marker and mr_marker not in desc:
            desc = f"{mr_marker}\n{desc}"
        new_desc = upsert_ci_sync_block(desc, sync_summary, start_marker=sync_start, end_marker=sync_end)
        new_title = (
            f"{card_prefix} {eff_title}".strip()[:160]
            if (card_prefix and str(target_issue.get("title") or "").startswith("[WIP]"))
            else target_issue.get("title")
        )
        payload = {"title": new_title, "description": new_desc, "status": status}
        multica_request(url, token, ws_id, "PUT", f"/api/issues/{target_issue['id']}", payload)
        return {"ok": True, "forge": eff_forge, "action": "updated", "identifier": target_issue.get("identifier"), "status": status}

    if not item_num:
        return {"skipped": True, "reason": "no matching card and no pr/mr number to mirror"}

    header_markers = "\n".join(x for x in (mr_marker, br_marker) if x)
    desc = upsert_ci_sync_block(f"{header_markers}\n{auto_label}", sync_summary, start_marker=sync_start, end_marker=sync_end)
    created = multica_request(
        url,
        token,
        ws_id,
        "POST",
        "/api/issues",
        {"title": f"{card_prefix} {eff_title or eff_src_br}"[:160], "description": desc, "status": status},
    )
    return {"ok": True, "forge": eff_forge, "action": "created", "identifier": created.get("identifier"), "status": status}
