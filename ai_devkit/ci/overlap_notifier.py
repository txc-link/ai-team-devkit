"""Bidirectional cross-PR/MR hotspot overlap notifier & `mr:overlap` auto-labeler."""
from __future__ import annotations

import json
from pathlib import Path
import re
from typing import Any

from ..config import DevKitConfig
from ..forge.github import GitHubClient
from ..forge.gitlab import gitlab_get_paginated, gitlab_request

OVERLAP_LABEL = "mr:overlap"
OVERLAP_NOTE_PREFIX = "ai-devkit-mr-overlap"
MR_IID_RE = re.compile(r"\[(?:MR !|PR #)(\d+)\]")
SKIP_SUFFIXES = (".md", ".lock", ".min.js", ".min.css", ".map", ".svg", ".png", ".jpg")
SKIP_PREFIXES = ("docs/", ".gitlab/", ".github/issue_template/", ".agents/", "tools/gates/baselines/")
MAX_SIBLINGS = 5


def parse_overlap_targets(overlaps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Normalize overlap entries into `[{\"iid\": int, \"files\": list[str]}]`."""
    out: list[dict[str, Any]] = []
    seen: set[int] = set()
    for ov in overlaps if isinstance(overlaps, list) else []:
        if not isinstance(ov, dict):
            continue
        iid_val = ov.get("iid") or ov.get("mr_iid") or ov.get("number")
        if not iid_val:
            match = MR_IID_RE.search(str(ov.get("mr") or ov.get("pr") or ""))
            iid_val = int(match.group(1)) if match else None
        if not iid_val:
            continue
        iid = int(iid_val)
        files = [str(f) for f in (ov.get("files") or []) if str(f).strip()]
        if iid not in seen and files:
            seen.add(iid)
            out.append({"iid": iid, "files": sorted(set(files))})
    return out[:MAX_SIBLINGS]


def is_overlap_relevant(rel: str) -> bool:
    low = str(rel or "").strip().lower()
    if not low or low.startswith(SKIP_PREFIXES) or low.endswith(SKIP_SUFFIXES):
        return False
    if Path(low).name in ("package-lock.json", "pnpm-lock.yaml", "yarn.lock", "poetry.lock"):
        return False
    return True


def compute_overlaps_from_gitlab(
    api_url: str,
    project_id: str,
    current_mr_iid: int,
    token: str,
    *,
    current_source_branch: str = "",
    current_target_branch: str = "",
) -> list[dict[str, Any]]:
    my_diffs = gitlab_get_paginated(
        api_url, token, f"projects/{project_id}/merge_requests/{current_mr_iid}/diffs", max_pages=3
    )
    my_files = {
        str(d.get("new_path") or d.get("old_path") or "")
        for d in my_diffs
        if is_overlap_relevant(str(d.get("new_path") or d.get("old_path") or ""))
    }
    if not my_files:
        return []
    open_mrs = gitlab_get_paginated(api_url, token, f"projects/{project_id}/merge_requests?state=opened", max_pages=3)
    results: list[dict[str, Any]] = []
    for mr in open_mrs[:30]:
        iid = int(mr.get("iid") or 0)
        if not iid or iid == current_mr_iid:
            continue
        if current_target_branch and str(mr.get("source_branch") or "") == current_target_branch:
            continue
        if current_source_branch and str(mr.get("target_branch") or "") == current_source_branch:
            continue
        diffs = gitlab_get_paginated(api_url, token, f"projects/{project_id}/merge_requests/{iid}/diffs", max_pages=3)
        other_files = {str(d.get("new_path") or d.get("old_path") or "") for d in diffs}
        shared = sorted(my_files.intersection(other_files))
        if shared:
            results.append({"iid": iid, "files": shared})
    return results[:MAX_SIBLINGS]


def compute_overlaps_from_github(
    client: GitHubClient,
    current_pr_number: int,
    *,
    current_source_branch: str = "",
    current_target_branch: str = "",
) -> list[dict[str, Any]]:
    my_files = {f for f in client.list_pr_files(current_pr_number) if is_overlap_relevant(f)}
    if not my_files:
        return []
    results: list[dict[str, Any]] = []
    for pr in client.list_pull_requests(state="open", max_pages=2)[:30]:
        num = int(pr.get("number") or 0)
        if not num or num == current_pr_number:
            continue
        head_ref = str(((pr.get("head") or {}).get("ref")) or "")
        base_ref = str(((pr.get("base") or {}).get("ref")) or "")
        if current_target_branch and head_ref == current_target_branch:
            continue
        if current_source_branch and base_ref == current_source_branch:
            continue
        shared = sorted(my_files.intersection(client.list_pr_files(num)))
        if shared:
            results.append({"iid": num, "files": shared})
    return results[:MAX_SIBLINGS]


def _ensure_gitlab_label(api_url: str, project_id: str, mr_iid: int, token: str, label: str) -> bool:
    mr = gitlab_request(api_url, token, f"projects/{project_id}/merge_requests/{mr_iid}")
    labels = [str(x) for x in (mr.get("labels") or [])] if isinstance(mr, dict) else []
    if label.lower() in {x.lower() for x in labels}:
        return False
    labels.append(label)
    gitlab_request(
        api_url, token, f"projects/{project_id}/merge_requests/{mr_iid}", method="PUT", body={"labels": ",".join(labels)}
    )
    return True


def _upsert_gitlab_sibling_note(
    api_url: str,
    project_id: str,
    sibling_iid: int,
    token: str,
    *,
    current_iid: int,
    current_url: str,
    current_branch: str,
    shared_files: list[str],
    default_branch: str,
    note_prefix: str = OVERLAP_NOTE_PREFIX,
) -> str:
    eff_prefix = note_prefix or OVERLAP_NOTE_PREFIX
    marker = f"<!-- {eff_prefix}:{current_iid} -->"
    files_str = ", ".join(f"`{f}`" for f in shared_files[:6])
    mr_ref = f"[MR !{current_iid}]({current_url})" if current_url else f"MR `!{current_iid}`"
    branch_txt = f" (`{current_branch}`)" if current_branch else ""
    body = (
        f"{marker}\n"
        f"> ⚠️ **跨 MR 热点文件重叠提醒**：在途 {mr_ref}{branch_txt} 同样修改了 {files_str}。\n"
        f"> 建议确认合并先后顺序；任一方合入 `{default_branch}` 后，冲突哨兵将自动检测另一方并标记 `mq:conflict`。"
    )
    notes = gitlab_get_paginated(api_url, token, f"projects/{project_id}/merge_requests/{sibling_iid}/notes", max_pages=5)
    existing = next((n for n in notes if marker in str(n.get("body") or "")), None)
    if existing is not None:
        if str(existing.get("body") or "").strip() == body.strip():
            return "unchanged"
        gitlab_request(
            api_url,
            token,
            f"projects/{project_id}/merge_requests/{sibling_iid}/notes/{existing['id']}",
            method="PUT",
            body={"body": body},
        )
        return f"updated:{existing['id']}"
    created = gitlab_request(
        api_url, token, f"projects/{project_id}/merge_requests/{sibling_iid}/notes", method="POST", body={"body": body}
    )
    return f"created:{created.get('id') if isinstance(created, dict) else '?'}"


def notify_bidirectional_overlaps(
    api_url: str,
    project_id: str,
    current_mr_iid: int,
    token: str,
    targets: list[dict[str, Any]],
    *,
    current_url: str = "",
    current_branch: str = "",
    default_branch: str = "main",
    note_prefix: str = OVERLAP_NOTE_PREFIX,
    dry_run: bool = False,
) -> dict[str, Any]:
    if not targets:
        return {"ok": True, "overlaps": 0, "labeled": [], "notified": []}
    if dry_run:
        return {"ok": True, "dry_run": True, "overlaps": len(targets), "targets": targets}
    labeled: list[int] = []
    notified: list[dict[str, Any]] = []
    if _ensure_gitlab_label(api_url, project_id, current_mr_iid, token, OVERLAP_LABEL):
        labeled.append(current_mr_iid)
    for tgt in targets[:MAX_SIBLINGS]:
        sib = int(tgt["iid"])
        if sib == current_mr_iid:
            continue
        if _ensure_gitlab_label(api_url, project_id, sib, token, OVERLAP_LABEL):
            labeled.append(sib)
        act = _upsert_gitlab_sibling_note(
            api_url,
            project_id,
            sib,
            token,
            current_iid=current_mr_iid,
            current_url=current_url,
            current_branch=current_branch,
            shared_files=list(tgt["files"]),
            default_branch=default_branch,
            note_prefix=note_prefix,
        )
        notified.append({"sibling_iid": sib, "action": act, "files": tgt["files"]})
    return {"ok": True, "overlaps": len(targets), "labeled": labeled, "notified": notified}


def notify_bidirectional_overlaps_github(
    client: GitHubClient,
    current_pr_number: int,
    targets: list[dict[str, Any]],
    *,
    current_url: str = "",
    current_branch: str = "",
    default_branch: str = "main",
    note_prefix: str = OVERLAP_NOTE_PREFIX,
    dry_run: bool = False,
) -> dict[str, Any]:
    if not targets:
        return {"ok": True, "overlaps": 0, "labeled": [], "notified": []}
    if dry_run:
        return {"ok": True, "dry_run": True, "overlaps": len(targets), "targets": targets}
    labeled: list[int] = []
    notified: list[dict[str, Any]] = []
    if client.set_pr_labels(current_pr_number, add=OVERLAP_LABEL):
        labeled.append(current_pr_number)
    eff_prefix = note_prefix or OVERLAP_NOTE_PREFIX
    marker = f"<!-- {eff_prefix}:{current_pr_number} -->"
    for tgt in targets[:MAX_SIBLINGS]:
        sib = int(tgt["iid"])
        if sib == current_pr_number:
            continue
        if client.set_pr_labels(sib, add=OVERLAP_LABEL):
            labeled.append(sib)
        files_str = ", ".join(f"`{f}`" for f in list(tgt["files"])[:6])
        pr_ref = f"[PR #{current_pr_number}]({current_url})" if current_url else f"PR `#{current_pr_number}`"
        branch_txt = f" (`{current_branch}`)" if current_branch else ""
        body = (
            f"{marker}\n"
            f"> ⚠️ **跨 PR 热点文件重叠提醒**：在途 {pr_ref}{branch_txt} 同样修改了 {files_str}。\n"
            f"> 建议确认合并先后顺序；任一方合入 `{default_branch}` 后，冲突哨兵将自动检测另一方并标记 `mq:conflict`。"
        )
        act = client.upsert_pr_comment(sib, marker, body)
        notified.append({"sibling_iid": sib, "action": act, "files": tgt["files"]})
    return {"ok": True, "overlaps": len(targets), "labeled": labeled, "notified": notified}


def _load_overlaps_from_review_json(review_json: str) -> tuple[bool, list[dict[str, Any]]]:
    if not review_json:
        return False, []
    path = Path(review_json)
    if not path.is_file():
        return False, []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and "overlaps" in data:
            return True, parse_overlap_targets(data.get("overlaps") or [])
    except Exception:
        pass
    return False, []


def run_overlap_notify(
    cfg: DevKitConfig,
    *,
    forge: str = "auto",
    number: str = "",
    review_json: str = "",
    dry_run: bool = False,
) -> dict[str, Any]:
    from ..forge.env import resolve_change_context

    eff_forge = cfg.detect_forge(explicit="" if forge == "auto" else forge)
    ctx = resolve_change_context(repo_root=cfg.repo_root, explicit_forge=eff_forge, env_prefix=cfg.env_prefix)
    num_raw = str(number or ctx.get("number") or "").strip().lstrip("#!")
    if not num_raw.isdigit():
        return {"ok": True, "skipped": True, "reason": "Missing PR/MR number"}
    cur_num = int(num_raw)
    used_json, targets = _load_overlaps_from_review_json(review_json)

    if eff_forge == "github":
        api_url, repo, tok = cfg.resolve_github_auth()
        if not (repo and tok):
            return {"ok": True, "skipped": True, "reason": "Missing GitHub repo or token"}
        gh = GitHubClient(repo, tok, api_url=api_url)
        if not used_json:
            targets = compute_overlaps_from_github(
                gh,
                cur_num,
                current_source_branch=str(ctx.get("source_branch") or ""),
                current_target_branch=str(ctx.get("target_branch") or ""),
            )
        return notify_bidirectional_overlaps_github(
            gh,
            cur_num,
            targets,
            current_url=str(ctx.get("web_url") or ""),
            current_branch=str(ctx.get("source_branch") or ""),
            default_branch=cfg.default_branch,
            note_prefix=cfg.overlap_note_prefix or OVERLAP_NOTE_PREFIX,
            dry_run=dry_run,
        )

    api_url, proj, tok = cfg.resolve_gitlab_auth()
    if not (api_url and proj and tok):
        return {"ok": True, "skipped": True, "reason": "Missing GitLab API URL, project ID, or token"}
    if not used_json:
        targets = compute_overlaps_from_gitlab(
            api_url,
            proj,
            cur_num,
            tok,
            current_source_branch=str(ctx.get("source_branch") or ""),
            current_target_branch=str(ctx.get("target_branch") or ""),
        )
    return notify_bidirectional_overlaps(
        api_url,
        proj,
        cur_num,
        tok,
        targets,
        current_url=str(ctx.get("web_url") or ""),
        current_branch=str(ctx.get("source_branch") or ""),
        default_branch=cfg.default_branch,
        note_prefix=cfg.overlap_note_prefix or OVERLAP_NOTE_PREFIX,
        dry_run=dry_run,
    )
