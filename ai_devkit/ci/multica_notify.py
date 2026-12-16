"""GitLab CI -> Multica board status notifier & instant unassigned MR mirror.

Synchronizes GitLab MR & default-branch merge pipelines onto Multica:
  - Dedicated `Work-Item: <PREFIX>-<N>` (not in ignore list): updates existing card description & status.
  - Otherwise (T3 Code / ADHOC MRs): promotes an existing `[WIP]` branch card in-place or creates an
    unassigned `[MR !<iid>]` mirror card (never wakes or assigns the cloud sandbox agent).
  - Status transitions: Draft MR -> `in_progress`, Ready MR -> `in_review`, merged main pipeline -> `done`.
"""
from __future__ import annotations

import os
import re
from typing import Any, Mapping

from ..config import DevKitConfig
from ..multica import BRANCH_MARKER_PREFIX, MR_MARKER_PREFIX, fetch_all_issues, multica_request

CI_SYNC_START = "<!-- gitlab-ci-sync:start -->"
CI_SYNC_END = "<!-- gitlab-ci-sync:end -->"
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
    if is_default_branch_merge and pipeline_status == "success":
        return "done"
    if is_draft:
        return "in_progress"
    return "in_review"


def upsert_ci_sync_block(existing_desc: str, sync_block: str) -> str:
    block = f"{CI_SYNC_START}\n{sync_block.strip()}\n{CI_SYNC_END}"
    pattern = re.compile(rf"{re.escape(CI_SYNC_START)}.*?{re.escape(CI_SYNC_END)}", flags=re.S)
    if pattern.search(existing_desc):
        return pattern.sub(block, existing_desc).strip()
    return (existing_desc.rstrip() + "\n\n" + block).strip() if existing_desc.strip() else block


def sync_ci_event_to_multica(
    cfg: DevKitConfig,
    *,
    mr_iid: int | None = None,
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
    url, ws_id, token = cfg.resolve_multica_auth(src)
    pid = cfg.gitlab_project_id or src.get("CI_PROJECT_ID") or "repo"
    status = compute_board_status(
        is_default_branch_merge=is_default_branch_merge,
        is_draft=is_draft,
        pipeline_status=pipeline_status,
    )
    work_item = extract_work_item(
        [commit_message, mr_title, source_branch],
        prefix=cfg.work_item_prefix,
        ignore=set(cfg.multica_ignore_work_items),
    )
    m_author = AUTHOR_MODEL_RE.search(commit_message or "")
    author_model = m_author.group(1) if m_author else "unknown"

    sync_summary = "\n".join(
        [
            f"- **GitLab 状态**：流水线 `{pipeline_status}` | 目标看板态 `{status}`",
            f"- **分支**：`{source_branch}` -> `{target_branch or cfg.default_branch}` | **作者模型**：`{author_model}`",
            *( [f"- **MR 链接**：{mr_url}"] if mr_url else [] ),
            *( [f"- **流水线**：{pipeline_url}"] if pipeline_url else [] ),
        ]
    )

    if dry_run:
        return {
            "dry_run": True,
            "work_item": work_item,
            "mr_iid": mr_iid,
            "target_status": status,
            "sync_summary": sync_summary,
        }
    if not (url and ws_id and token):
        return {"skipped": True, "reason": "MULTICA_URL / MULTICA_WORKSPACE_ID / MULTICA_TOKEN not configured"}

    issues = fetch_all_issues(url, token, ws_id)
    target_issue: dict[str, Any] | None = None
    mr_marker = f"<!-- {MR_MARKER_PREFIX}:{pid}:{mr_iid} -->" if mr_iid else ""
    br_marker = f"<!-- {BRANCH_MARKER_PREFIX}:{pid}:{source_branch} -->" if source_branch else ""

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
        new_desc = upsert_ci_sync_block(desc, sync_summary)
        new_title = f"[MR !{mr_iid}] {mr_title}".strip()[:160] if (mr_iid and str(target_issue.get("title") or "").startswith("[WIP]")) else target_issue.get("title")
        payload = {"title": new_title, "description": new_desc, "status": status}
        multica_request(url, token, ws_id, "PUT", f"/api/issues/{target_issue['id']}", payload)
        return {"ok": True, "action": "updated", "identifier": target_issue.get("identifier"), "status": status}

    if not mr_iid:
        return {"skipped": True, "reason": "no matching card and no mr_iid to mirror"}

    header_markers = "\n".join(x for x in (mr_marker, br_marker) if x)
    desc = upsert_ci_sync_block(f"{header_markers}\n**GitLab MR 自动镜像**（未指派云端沙盒）", sync_summary)
    created = multica_request(
        url,
        token,
        ws_id,
        "POST",
        "/api/issues",
        {"title": f"[MR !{mr_iid}] {mr_title or source_branch}"[:160], "description": desc, "status": status},
    )
    return {"ok": True, "action": "created", "identifier": created.get("identifier"), "status": status}
