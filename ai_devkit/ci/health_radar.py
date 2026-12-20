"""Global PR/MR health & conflict sentinel, 6-state Multica sync & label-driven fix consumer."""
from __future__ import annotations

import json
import re
import sys
import time
from typing import Any, Callable, Mapping
import urllib.parse
import urllib.request

from ..config import DevKitConfig
from ..tier_policy import explain_mr_tier

CONFLICT_LABEL = "mq:conflict"
CONFLICT_NOTE_MARKER = "<!-- ai-devkit-mq-conflict -->"
STACKED_TARGET_NOTE_MARKER = "<!-- ai-devkit-stacked-target-warn -->"
MQ_STATUS_NOTE_MARKER = "<!-- ai-devkit-mq-status -->"
FIX_REVIEW_LABEL = "ai:fix-review"
FIX_CONFLICT_LABEL = "ai:fix-conflict"
MR_MARKER_PREFIX = "gitlab-mr-mirror"
RADAR_SYNC_START = "<!-- ai-devkit-radar-sync:start -->"
RADAR_SYNC_END = "<!-- ai-devkit-radar-sync:end -->"


def _multica_req(base_url: str, token: str, ws_id: str, method: str, path: str, body: dict[str, Any] | None = None) -> Any:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {
        "Authorization": f"Bearer {token}",
        "X-Workspace-ID": ws_id,
        "Content-Type": "application/json",
    }
    req = urllib.request.Request(f"{base_url.rstrip('/')}{path}", data=data, method=method, headers=headers)
    with urllib.request.urlopen(req, timeout=15) as resp:
        raw = resp.read().decode("utf-8")
        return json.loads(raw) if raw.strip() else {}


def _list_multica_issues(base_url: str, token: str, ws_id: str) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    for page in range(25):
        res = _multica_req(base_url, token, ws_id, "GET", f"/api/issues?limit=200&offset={page * 200}")
        batch = res.get("issues", res) if isinstance(res, dict) else res
        if not isinstance(batch, list) or not batch:
            break
        added = 0
        for it in batch:
            if isinstance(it, dict) and str(it.get("id") or "") not in seen:
                seen.add(str(it["id"]))
                items.append(it)
                added += 1
        if len(batch) < 200 or added == 0:
            break
    return items


def _fetch_paginated(client: Any, base_path: str, *, max_pages: int = 10) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    sep = "&" if "?" in base_path else "?"
    for page in range(1, max_pages + 1):
        batch = client.req("GET", f"{base_path}{sep}per_page=100&page={page}")
        if not isinstance(batch, list) or not batch:
            break
        items.extend(x for x in batch if isinstance(x, dict))
        if len(batch) < 100:
            break
    return items


def upsert_mr_note(client: Any, project_id: str, mr_iid: int, marker: str, body: str) -> str:
    notes = _fetch_paginated(client, f"projects/{project_id}/merge_requests/{mr_iid}/notes", max_pages=5)
    existing = next((n for n in notes if marker in str(n.get("body") or "")), None)
    if existing is not None:
        if str(existing.get("body") or "").strip() == body.strip():
            return "unchanged"
        client.req("PUT", f"projects/{project_id}/merge_requests/{mr_iid}/notes/{existing['id']}", {"body": body})
        return f"updated:{existing['id']}"
    created = client.req("POST", f"projects/{project_id}/merge_requests/{mr_iid}/notes", {"body": body})
    return f"created:{created.get('id') if isinstance(created, dict) else '?'}"


def set_mr_label(client: Any, project_id: str, mr: dict[str, Any], *, add: str = "", remove: str = "") -> bool:
    labels = [str(lb) for lb in (mr.get("labels") or [])]
    low = {lb.lower() for lb in labels}
    changed = False
    if add and add.lower() not in low:
        labels.append(add)
        low.add(add.lower())
        changed = True
    if remove and remove.lower() in low:
        labels = [lb for lb in labels if lb.lower() != remove.lower()]
        changed = True
    if changed:
        client.req("PUT", f"projects/{project_id}/merge_requests/{mr['iid']}", {"labels": ",".join(labels)})
        mr["labels"] = labels
    return changed


def classify_mr_health_state(mr: dict[str, Any], tier: str, *, default_branch: str = "main") -> dict[str, str]:
    """Map PR/MR state into 6 unambiguous Multica board states & badges."""
    state = str(mr.get("state") or "").lower()
    if state == "merged":
        return {"card_status": "done", "priority": "medium", "badge": "✅[已合入]", "summary": f"已合入 {default_branch}"}
    if state == "closed":
        return {"card_status": "cancelled", "priority": "low", "badge": "🚫[已关闭]", "summary": "PR/MR 已关闭"}
    if mr.get("has_conflicts") or mr.get("detailed_merge_status") == "conflict":
        return {"card_status": "blocked", "priority": "urgent", "badge": "⚠️[冲突]", "summary": f"与 {default_branch} 存在合并冲突"}
    pipe = mr.get("head_pipeline") or {}
    p_status = str(pipe.get("status") or "")
    if p_status in ("failed", "canceled"):
        return {"card_status": "blocked", "priority": "high", "badge": "❌[CI红]", "summary": f"CI 流水线 {p_status}"}
    if mr.get("draft") or mr.get("work_in_progress"):
        return {"card_status": "in_progress", "priority": "medium", "badge": "🚧[Draft]", "summary": "草稿开发中"}
    if mr.get("blocking_discussions_resolved") is False:
        return {"card_status": "in_review", "priority": "medium", "badge": "💬[待解线程]", "summary": "存在未解决评审线程"}
    if p_status == "success":
        return {"card_status": "in_review", "priority": "medium", "badge": f"🟢[待入队·{tier}]", "summary": f"CI 全绿未合入（{tier}）"}
    return {"card_status": "in_review", "priority": "medium", "badge": "⏳[CI运行中]", "summary": f"流水线 {p_status or 'pending'}"}


def diagnose_mr_conflict(
    client: Any,
    project_id: str,
    mr_detail: dict[str, Any],
    mr_files: list[str],
    *,
    default_branch: str = "main",
    fallback_main_files: set[str] | None = None,
) -> dict[str, Any]:
    target = str(mr_detail.get("target_branch") or default_branch)
    diff_refs = mr_detail.get("diff_refs") or {}
    base_sha = str(diff_refs.get("base_sha") or "")
    mr_set = set(mr_files or [])
    overlap: list[str] = []
    causing_commits: list[str] = []

    if base_sha:
        try:
            q_from = urllib.parse.quote(base_sha, safe="")
            q_to = urllib.parse.quote(target, safe="")
            cmp = client.req("GET", f"projects/{project_id}/repository/compare?from={q_from}&to={q_to}")
            if isinstance(cmp, dict):
                target_files = {
                    str(d.get("new_path") or d.get("old_path") or "")
                    for d in (cmp.get("diffs") or [])
                    if isinstance(d, dict)
                }
                overlap = sorted(mr_set.intersection(target_files))
                commits = [c for c in (cmp.get("commits") or []) if isinstance(c, dict)]
                for c in reversed(commits[-5:]):
                    cid = str(c.get("short_id") or c.get("id") or "")[:8]
                    title = str(c.get("title") or "").strip()[:72]
                    if cid:
                        causing_commits.append(f"`{cid}` {title}")
        except Exception:
            pass
    if not overlap and fallback_main_files:
        overlap = sorted(mr_set.intersection(fallback_main_files))
    return {"target_branch": target, "overlap_files": overlap, "causing_commits": causing_commits}


def build_conflict_alert_body(
    mr: dict[str, Any],
    *,
    main_sha: str,
    main_title: str = "",
    overlap_files: list[str] | None = None,
    causing_commits: list[str] | None = None,
    default_branch: str = "main",
    forge: str = "gitlab",
    marker: str = "",
) -> str:
    note_marker = marker or CONFLICT_NOTE_MARKER
    src = str(mr.get("source_branch") or "<branch>")
    tgt = str(mr.get("target_branch") or default_branch)
    iid = mr.get("iid")
    ref_tag = f"PR `#{iid}`" if forge == "github" else f"MR `!{iid}`"
    files_line = (
        ", ".join(f"`{p}`" for p in (overlap_files or [])[:10])
        if overlap_files
        else f"（请执行 `git fetch origin {tgt} && git rebase origin/{tgt}` 查看冲突文件）"
    )
    cause = f"`{main_sha[:8]}`" + (f"（{main_title[:80]}）" if main_title else "")
    causes_block = (
        f"- **引发冲突的 `{tgt}` 新增提交**：" + "；".join((causing_commits or [])[:3])
        if causing_commits
        else f"- **冲突来源**：目标分支 `{tgt}` 已推进至 {cause}"
    )
    return "\n".join(
        [
            note_marker,
            f"### ⚠️ 合并冲突原因与修复建议（目标分支 `{tgt}` · {cause}）",
            "",
            causes_block,
            f"- **冲突重叠文件**：{files_line}",
            f"- **当前状态**：本 {ref_tag} **尚未合入 `{tgt}`**，已自动标记 `{CONFLICT_LABEL}`。",
            "- **方案 1 — 本机一键无损变基（推荐）**：",
            "  ```bash",
            f"  git fetch origin {tgt} && git rebase origin/{tgt} && git push --force-with-lease   # 分支：{src}",
            "  ```",
            f"- **方案 2 — 自动解冲突**：给本 {ref_tag} 贴 **`{FIX_CONFLICT_LABEL}`** 标签触发自动化修复工单（人类分支默认开伴随 Draft 子分支）。",
            f"- _自动追踪锚点：{tgt}=`{main_sha[:8]}` / ref=`{iid}`_",
        ]
    )


def build_stacked_target_warning(
    mr: dict[str, Any],
    parent_mr: dict[str, Any],
    *,
    default_branch: str = "main",
    forge: str = "gitlab",
    marker: str = "",
) -> str:
    note_marker = marker or STACKED_TARGET_NOTE_MARKER
    iid = mr.get("iid")
    tgt = str(mr.get("target_branch") or "")
    parent_iid = parent_mr.get("iid")
    label = "PR" if forge == "github" else "MR"
    sym = "#" if forge == "github" else "!"
    return "\n".join(
        [
            note_marker,
            f"### ⚠️ 叠层 {label} 目标分支预警（{label} `{sym}{iid}` 目标为 `{tgt}`，而非 `{default_branch}`）",
            "",
            f"- **风险原因**：目标分支 `{tgt}` 对应的上游 {label} `{sym}{parent_iid}` **已合入 `{default_branch}`**；若此时直接合并本 {label}，代码将合入已失效特性分支而非 `{default_branch}`。",
            f"- **修复建议**：请将目标分支切回 `{default_branch}` 后执行 `git fetch origin {default_branch} && git rebase origin/{default_branch} && git push --force-with-lease`。",
        ]
    )


def upsert_radar_block(description: str, block_body: str) -> str:
    pattern = re.compile(r"\n*" + re.escape(RADAR_SYNC_START) + r".*?" + re.escape(RADAR_SYNC_END), re.S)
    base = pattern.sub("", description or "").rstrip()
    if not block_body.strip():
        return base
    block = f"{RADAR_SYNC_START}\n---\n### 30s 雷达诊断（原因与修复建议）\n{block_body.strip()}\n{RADAR_SYNC_END}"
    return f"{base}\n\n{block}" if base else block


def notify_skipped_upvote(
    client: Any,
    project_id: str,
    mr: dict[str, Any],
    *,
    tier: str,
    tier_reasons: list[str],
    reason: str,
    dry_run: bool = False,
    marker: str = "",
) -> str:
    if dry_run:
        return "dry_run"
    note_marker = marker or MQ_STATUS_NOTE_MARKER
    why = ", ".join(tier_reasons[:3]) if tier_reasons else tier
    body = "\n".join(
        [
            note_marker,
            f"### ℹ️ 合并队列暂未入队（MR `!{mr['iid']}` · `{tier}`）",
            "",
            f"- **阻断原因**：{reason}",
            f"- **当前分级依据**：{why}",
            "- **解除方式**："
            + (
                "若确认放行单向门变更，请架构师贴 **`tier3:approved`** 标签后保留 👍（或直接点击 Merge）。"
                if tier == "Tier-3"
                else "请先解决合并冲突或未解决评审线程，恢复绿灯后队列将继续。"
            ),
        ]
    )
    return upsert_mr_note(client, project_id, int(mr["iid"]), note_marker, body)


def _fetch_commit_changed_files(client: Any, project_id: str, sha: str) -> list[str]:
    if not sha:
        return []
    try:
        diffs = client.req("GET", f"projects/{project_id}/repository/commits/{sha}/diff")
        if isinstance(diffs, list):
            return [str(d.get("new_path") or d.get("old_path") or "") for d in diffs if isinstance(d, dict)]
    except Exception:
        pass
    return []


def _format_radar_title(mr_iid: int, raw_title: str, badge: str) -> str:
    clean = " ".join((raw_title or f"MR !{mr_iid}").split())
    pfx = f"[MR !{mr_iid}] "
    if clean.startswith(pfx):
        clean = clean[len(pfx) :]
    return f"[MR !{mr_iid}] {badge} {clean}"[:160]


def _sync_states_to_multica(
    cfg: DevKitConfig,
    project_id: str,
    mr_states: list[tuple[dict[str, Any], dict[str, str]]],
    *,
    dry_run: bool = False,
    env: Mapping[str, str] | None = None,
) -> int:
    mc_url, mc_ws, mc_tok = cfg.resolve_multica_auth(env)
    if dry_run or not (mc_url and mc_tok and mc_ws) or not mr_states:
        return 0
    try:
        issues = _list_multica_issues(mc_url, mc_tok, mc_ws)
    except Exception as exc:
        print(f"[health-radar] WARN: Multica list failed (non-blocking): {exc}", file=sys.stderr)
        return 0

    by_mr: dict[int, dict[str, Any]] = {}
    for it in issues:
        desc = str(it.get("description") or "")
        for mr, _ in mr_states:
            iid = int(mr["iid"])
            if f"<!-- {MR_MARKER_PREFIX}:{project_id}:{iid} -->" in desc:
                by_mr[iid] = it

    updated = 0
    for mr, st in mr_states:
        iid = int(mr["iid"])
        issue = by_mr.get(iid)
        if not issue:
            continue
        cur_status = str(issue.get("status") or "")
        desired_status = st["card_status"]
        if cur_status == "done" and desired_status != "done":
            continue
        patch: dict[str, Any] = {}
        if cur_status != desired_status:
            patch["status"] = desired_status
        new_title = _format_radar_title(iid, str(mr.get("title") or ""), st["badge"])
        if str(issue.get("title") or "") != new_title and str(issue.get("title") or "").startswith(f"[MR !{iid}]"):
            patch["title"] = new_title
        if st["priority"] == "urgent" and issue.get("priority") != "urgent":
            patch["priority"] = "urgent"
        diag_md = str(st.get("diagnostic_md") or "")
        cur_desc = str(issue.get("description") or "")
        new_desc = upsert_radar_block(cur_desc, diag_md)
        if new_desc != cur_desc:
            patch["description"] = new_desc
        if patch:
            try:
                _multica_req(mc_url, mc_tok, mc_ws, "PUT", f"/api/issues/{issue['id']}", patch)
                updated += 1
            except Exception as exc:
                print(f"[health-radar] WARN: Multica update MR !{iid} failed: {exc}", file=sys.stderr)
    return updated


class RadarState:
    def __init__(self) -> None:
        self.last_main_sha: str = ""
        self.last_full_scan_ts: float = 0.0
        self.dispatched_fix_keys: set[tuple[int, str, str]] = set()


def run_health_radar_tick(
    cfg: DevKitConfig,
    client: Any,
    project_id: str,
    *,
    state: RadarState,
    fetch_files_fn: Callable[[Any, str, int, str], list[str]],
    reconcile_seconds: int = 300,
    fix_dispatcher_fn: Callable[[int, str], dict[str, Any]] | None = None,
    dry_run: bool = False,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Run one non-blocking radar pass across open GitLab MRs."""
    default_branch = cfg.default_branch
    q_branch = urllib.parse.quote(default_branch, safe="")
    branch = client.req("GET", f"projects/{project_id}/repository/branches/{q_branch}")
    commit = branch.get("commit") if isinstance(branch, dict) else {}
    main_sha = str((commit or {}).get("id") or "")
    main_title = str((commit or {}).get("title") or "")
    now = time.time()
    main_changed = bool(main_sha and main_sha != state.last_main_sha)
    need_scan = main_changed or (now - state.last_full_scan_ts >= reconcile_seconds)

    open_mrs = _fetch_paginated(client, f"projects/{project_id}/merge_requests?state=opened", max_pages=5)
    fix_actions: list[dict[str, Any]] = []
    if fix_dispatcher_fn is not None:
        for mr in open_mrs:
            lbs = {str(x).lower() for x in (mr.get("labels") or [])}
            mode = "conflict" if FIX_CONFLICT_LABEL in lbs else ("review" if FIX_REVIEW_LABEL in lbs else "")
            if not mode:
                continue
            iid = int(mr["iid"])
            key = (iid, str(mr.get("sha") or "")[:8], mode)
            if key in state.dispatched_fix_keys:
                continue
            if dry_run:
                fix_actions.append({"mr_iid": iid, "mode": mode, "action": "dry_run"})
            else:
                res = fix_dispatcher_fn(iid, mode)
                state.dispatched_fix_keys.add(key)
                fix_actions.append({"mr_iid": iid, "mode": mode, "result": res})

    if not need_scan:
        return {"scanned": False, "main_sha": main_sha[:8], "fix_dispatches": fix_actions}

    main_files = set(_fetch_commit_changed_files(client, project_id, main_sha)) if main_changed else set()
    conflicts_flagged: list[int] = []
    conflicts_cleared: list[int] = []
    stacked_warned: list[int] = []
    mr_states: list[tuple[dict[str, Any], dict[str, str]]] = []

    recent_merged: list[dict[str, Any]] = []
    merged_by_source: dict[str, dict[str, Any]] = {}
    try:
        raw_merged = client.req(
            "GET", f"projects/{project_id}/merge_requests?state=merged&order_by=updated_at&sort=desc&per_page=20"
        )
        if isinstance(raw_merged, list):
            recent_merged = [m for m in raw_merged if isinstance(m, dict)]
            merged_by_source = {
                str(m.get("source_branch") or ""): m
                for m in recent_merged
                if m.get("source_branch") and str(m.get("target_branch") or "") == default_branch
            }
    except Exception:
        pass

    for raw in open_mrs:
        iid = int(raw["iid"])
        detail = client.req(
            "GET",
            f"projects/{project_id}/merge_requests/{iid}?include_diverged_commits_count=true&with_merge_status_recheck=true",
        )
        files = fetch_files_fn(client, project_id, iid, str(detail.get("sha") or ""))
        tier, _ = explain_mr_tier(detail, files, cfg)
        st = classify_mr_health_state(detail, tier, default_branch=default_branch)
        diag_parts: list[str] = []
        is_conflicted = bool(detail.get("has_conflicts") or detail.get("detailed_merge_status") == "conflict")
        is_draft = bool(detail.get("draft") or detail.get("work_in_progress"))
        labels_low = {str(lb).lower() for lb in (detail.get("labels") or [])}

        if is_conflicted:
            conflicts_flagged.append(iid)
            diag = diagnose_mr_conflict(
                client, project_id, detail, files, default_branch=default_branch, fallback_main_files=main_files
            )
            overlap = diag["overlap_files"]
            causes = diag["causing_commits"]
            tgt = diag["target_branch"]
            files_txt = ", ".join(f"`{p}`" for p in overlap[:8]) if overlap else "请运行 `git rebase` 查看"
            cause_txt = "；".join(causes[:3]) if causes else f"`{tgt}` 已推进至 `{main_sha[:8]}`"
            diag_parts.append(
                f"- **冲突原因**：{cause_txt}\n"
                f"- **重叠文件**：{files_txt}\n"
                f"- **修复建议**：运行 `git fetch origin {tgt} && git rebase origin/{tgt} && git push --force-with-lease` 或贴 `{FIX_CONFLICT_LABEL}`。"
            )
            if not dry_run:
                if not is_draft:
                    set_mr_label(client, project_id, detail, add=CONFLICT_LABEL, remove="mq:ready")
                body = build_conflict_alert_body(
                    detail,
                    main_sha=main_sha,
                    main_title=main_title,
                    overlap_files=overlap,
                    causing_commits=causes,
                    default_branch=default_branch,
                    forge="gitlab",
                    marker=cfg.conflict_marker,
                )
                upsert_mr_note(client, project_id, iid, cfg.conflict_marker, body)
        elif CONFLICT_LABEL in labels_low:
            conflicts_cleared.append(iid)
            if not dry_run:
                set_mr_label(client, project_id, detail, remove=CONFLICT_LABEL)
                upsert_mr_note(
                    client,
                    project_id,
                    iid,
                    cfg.conflict_marker,
                    f"{cfg.conflict_marker}\n### ✅ 合并冲突已解除（MR `!{iid}` 已恢复可合并状态）",
                )

        tgt_br = str(detail.get("target_branch") or default_branch)
        src_br = str(detail.get("source_branch") or "")
        if tgt_br != default_branch and not src_br.startswith("ai/fix-") and tgt_br in merged_by_source:
            stacked_warned.append(iid)
            parent_mr = merged_by_source[tgt_br]
            diag_parts.append(
                f"- **⚠️ 叠层目标分支预警**：目标为 `{tgt_br}`（上游 `!{parent_mr.get('iid')}` 已合入 `{default_branch}`）。"
            )
            if not dry_run:
                upsert_mr_note(
                    client,
                    project_id,
                    iid,
                    cfg.stacked_target_marker,
                    build_stacked_target_warning(
                        detail, parent_mr, default_branch=default_branch, forge="gitlab", marker=cfg.stacked_target_marker
                    ),
                )

        if diag_parts:
            st["diagnostic_md"] = "\n".join(diag_parts)
        mr_states.append((detail, st))

    for merged in recent_merged[:15]:
        mr_states.append((merged, classify_mr_health_state(merged, "Tier-1", default_branch=default_branch)))

    mc_synced = _sync_states_to_multica(cfg, project_id, mr_states, dry_run=dry_run, env=env)
    state.last_main_sha = main_sha
    state.last_full_scan_ts = now
    return {
        "scanned": True,
        "main_sha": main_sha[:8],
        "open_mrs": len(open_mrs),
        "conflicts_flagged": conflicts_flagged,
        "conflicts_cleared": conflicts_cleared,
        "stacked_warned": stacked_warned,
        "multica_synced": mc_synced,
        "fix_dispatches": fix_actions,
    }
