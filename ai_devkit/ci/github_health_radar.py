"""GitHub conflict/stacked-target health radar, fixing watchdog, and slash-command handler."""
from __future__ import annotations

import datetime as dt
import re
from typing import Any, Callable

from ..config import DevKitConfig
from ..forge.github import GitHubClient, normalize_pr
from .health_radar import (
    CONFLICT_LABEL,
    CONFLICT_NOTE_MARKER,
    FIX_CONFLICT_LABEL,
    FIX_REVIEW_LABEL,
    STACKED_TARGET_NOTE_MARKER,
    build_conflict_alert_body,
    build_stacked_target_warning,
)

SLASH_CMD_RE = re.compile(r"^\s*(/(?:enqueue|rebase|approve-tier3|fix-review|fix-conflict))\b", re.I)
AI_CONFLICT_LABEL = "ai:conflict"
FIXING_LABEL = "ai:fixing"
FIX_FAILED_LABEL = "ai:fix-failed"
WATCHDOG_MARKER_PREFIX = "ai-devkit-fixing-watchdog"
DISPATCH_MARKER_RE = re.compile(r"<!--\s*ai-devkit-fix-dispatch:\d+:([0-9a-fA-F]{7,40})\s*-->")


def _parse_iso_utc(raw: str) -> dt.datetime | None:
    try:
        ts = dt.datetime.fromisoformat(str(raw or "").replace("Z", "+00:00"))
        return ts.replace(tzinfo=dt.timezone.utc) if ts.tzinfo is None else ts
    except ValueError:
        return None


def check_fixing_watchdog(
    cfg: DevKitConfig, client: GitHubClient, pr: dict[str, Any], *, dry_run: bool = False, now: dt.datetime | None = None
) -> dict[str, Any] | None:
    """Recover stale `ai:fixing` PRs after `cfg.fixing_timeout_minutes`."""
    if FIXING_LABEL not in {lb.lower() for lb in pr["labels"]}:
        return None
    num, sha8, cur_now = int(pr["number"]), str(pr.get("sha") or "")[:8], now or dt.datetime.now(dt.timezone.utc)
    timeout_m = max(1, int(getattr(cfg, "fixing_timeout_minutes", 30) or 30))
    comments = client.list_issue_comments(num)
    wd_marker = f"<!-- {WATCHDOG_MARKER_PREFIX}:{num}:{sha8} -->"
    dispatch_shas = [m.group(1)[:8].lower() for c in comments for m in DISPATCH_MARKER_RE.finditer(str(c.get("body") or ""))]
    ev_ts = [
        _parse_iso_utc(ev.get("created_at", ""))
        for ev in client.list_issue_events(num)
        if str(ev.get("event") or "").lower() == "labeled" and str(((ev.get("label") or {}).get("name")) or "").lower() == FIXING_LABEL
    ]
    labeled_at = next((t for t in reversed(ev_ts) if t is not None), None)
    elapsed_m = round((cur_now - labeled_at).total_seconds() / 60.0, 1) if labeled_at is not None else 0.0
    if dispatch_shas and sha8 and dispatch_shas[-1] != sha8.lower():
        action, add_lbl, msg = "cleared_after_push", "", f"{wd_marker}\n✅ Watchdog 检测到 HEAD 已推进至 `{sha8}`，已自动清除遗留 `{FIXING_LABEL}`。"
    else:
        if labeled_at is None or (cur_now - labeled_at) < dt.timedelta(minutes=timeout_m):
            return None
        prior_wd = any(wd_marker in str(c.get("body") or "") for c in comments)
        if prior_wd:
            action, add_lbl, msg = "escalated_fix_failed", FIX_FAILED_LABEL, f"{wd_marker}\n🚨 Watchdog 二次超时（>{timeout_m}m，SHA `{sha8}` 未推进），已切换为 `{FIX_FAILED_LABEL}` 等待人工介入。"
        else:
            add_lbl = FIX_CONFLICT_LABEL if pr.get("has_conflicts") else FIX_REVIEW_LABEL
            action, msg = "requeued_round2", f"{wd_marker}\n⏱️ Watchdog 检测到 `{FIXING_LABEL}` 超时（>{timeout_m}m，SHA `{sha8}` 未推进），已释放并重挂 `{add_lbl}` 触发跨 Bot 第 2 轮升级。"
    if not dry_run:
        client.set_pr_labels(num, current_labels=pr["labels"], add=add_lbl, remove=FIXING_LABEL)
        nxt = [lb for lb in pr["labels"] if lb.lower() != FIXING_LABEL]
        if add_lbl and add_lbl.lower() not in {lb.lower() for lb in nxt}:
            nxt.append(add_lbl)
        pr["labels"] = nxt
        client.upsert_pr_comment(num, wd_marker, msg)
    return {"pr": num, "action": action, "sha": sha8, "elapsed_minutes": elapsed_m}


def run_github_health_radar(
    cfg: DevKitConfig,
    client: GitHubClient,
    *,
    dry_run: bool = False,
    dispatch_fixes: bool = True,
    fix_dispatcher_fn: Callable[[int, str], dict[str, Any]] | None = None,
    use_etag: bool = False,
) -> dict[str, Any]:
    default_branch = cfg.default_branch
    if use_etag:
        open_raw, not_modified = client.list_pull_requests_conditional(state="open")
        if not_modified:
            active_fix_labels = {FIXING_LABEL, FIX_REVIEW_LABEL, FIX_CONFLICT_LABEL}
            active_prs = [
                raw for raw in open_raw
                if isinstance(raw, dict)
                and any(
                    str((lb.get("name") if isinstance(lb, dict) else lb) or "").strip().lower() in active_fix_labels
                    for lb in (raw.get("labels") or [])
                )
            ]
            if not active_prs:
                return {"scanned": False, "not_modified": True, "open_prs": len(open_raw), "conflicts_flagged": [], "conflicts_cleared": [], "stacked_warned": [], "watchdog_recovered": [], "fix_dispatches": []}
            wd_rec: list[dict[str, Any]] = []
            dispatches_nm: list[dict[str, Any]] = []
            for raw in active_prs:
                num = int(raw["number"])
                pr = normalize_pr(client.get_pull_request(num))
                wd = check_fixing_watchdog(cfg, client, pr, dry_run=dry_run)
                if wd is not None:
                    wd_rec.append(wd)
                labels_low = {lb.lower() for lb in pr["labels"]}
                if dispatch_fixes and fix_dispatcher_fn is not None and (FIX_CONFLICT_LABEL in labels_low or FIX_REVIEW_LABEL in labels_low):
                    mode = "conflict" if FIX_CONFLICT_LABEL in labels_low else "review"
                    dispatches_nm.append({"pr": num, "mode": mode, "action": "dry_run"} if dry_run else {"pr": num, "mode": mode, "result": fix_dispatcher_fn(num, mode)})
            return {"scanned": False, "not_modified": True, "open_prs": len(open_raw), "conflicts_flagged": [], "conflicts_cleared": [], "stacked_warned": [], "watchdog_recovered": wd_rec, "fix_dispatches": dispatches_nm}
    else:
        open_raw = client.list_pull_requests(state="open", max_pages=3)
    merged_raw = client.list_pull_requests(state="closed", max_pages=1, sort="updated", direction="desc")
    merged_by_source = {
        str(((m.get("head") or {}).get("ref")) or ""): m
        for m in merged_raw
        if m.get("merged_at") and str(((m.get("base") or {}).get("ref")) or "") == default_branch
    }
    conflicts_flagged: list[int] = []
    conflicts_cleared: list[int] = []
    stacked_warned: list[int] = []
    watchdog_recovered: list[dict[str, Any]] = []
    fix_dispatches: list[dict[str, Any]] = []

    for raw in open_raw:
        num = int(raw["number"])
        detail = client.get_pull_request(num)
        pr = normalize_pr(detail)
        files = client.list_pr_files(num)
        labels_low = {lb.lower() for lb in pr["labels"]}
        wd = check_fixing_watchdog(cfg, client, pr, dry_run=dry_run)
        if wd is not None:
            watchdog_recovered.append(wd)
            labels_low = {lb.lower() for lb in pr["labels"]}
        if pr["has_conflicts"]:
            conflicts_flagged.append(num)
            tgt = pr["target_branch"]
            base_sha = pr["base_sha"]
            overlap: list[str] = []
            causes: list[str] = []
            try:
                cmp = client.compare_commits(base_sha, tgt) if base_sha else {}
                tgt_files = {str(f.get("filename") or "") for f in (cmp.get("files") or []) if isinstance(f, dict)}
                overlap = sorted(set(files).intersection(tgt_files))
                for c in reversed((cmp.get("commits") or [])[-5:]):
                    cid = str(c.get("sha") or "")[:8]
                    msg = str(((c.get("commit") or {}).get("message")) or "").splitlines()[0][:72]
                    if cid:
                        causes.append(f"`{cid}` {msg}")
            except Exception:
                pass
            if not dry_run:
                c_marker = cfg.conflict_marker or CONFLICT_NOTE_MARKER
                if not pr["draft"]:
                    client.set_pr_labels(num, current_labels=pr["labels"], add=CONFLICT_LABEL, remove="mq:ready")
                body = build_conflict_alert_body(
                    pr, main_sha=base_sha or default_branch, overlap_files=overlap,
                    causing_commits=causes, default_branch=default_branch, forge="github", marker=c_marker,
                )
                client.upsert_pr_comment(num, c_marker, body)
        elif CONFLICT_LABEL in labels_low:
            conflicts_cleared.append(num)
            if not dry_run:
                c_marker = cfg.conflict_marker or CONFLICT_NOTE_MARKER
                client.set_pr_labels(num, current_labels=pr["labels"], remove=CONFLICT_LABEL)
                client.upsert_pr_comment(
                    num, c_marker, f"{c_marker}\n### ✅ 合并冲突已解除（PR `#{num}` 已恢复可合并状态）"
                )

        if pr["target_branch"] != default_branch and not pr["source_branch"].startswith("ai/fix-") and pr["target_branch"] in merged_by_source:
            stacked_warned.append(num)
            parent = normalize_pr(merged_by_source[pr["target_branch"]])
            if not dry_run:
                s_marker = cfg.stacked_target_marker or STACKED_TARGET_NOTE_MARKER
                warn_body = build_stacked_target_warning(pr, parent, default_branch=default_branch, forge="github", marker=s_marker)
                client.upsert_pr_comment(num, s_marker, warn_body)

        if dispatch_fixes and fix_dispatcher_fn is not None and (FIX_CONFLICT_LABEL in labels_low or FIX_REVIEW_LABEL in labels_low):
            mode = "conflict" if FIX_CONFLICT_LABEL in labels_low else "review"
            if dry_run:
                fix_dispatches.append({"pr": num, "mode": mode, "action": "dry_run"})
            else:
                fix_dispatches.append({"pr": num, "mode": mode, "result": fix_dispatcher_fn(num, mode)})

    return {
        "scanned": True,
        "open_prs": len(open_raw),
        "conflicts_flagged": conflicts_flagged,
        "conflicts_cleared": conflicts_cleared,
        "stacked_warned": stacked_warned,
        "watchdog_recovered": watchdog_recovered,
        "fix_dispatches": fix_dispatches,
    }


def handle_slash_command(
    client: GitHubClient,
    pr_number: int | str,
    comment_body: str,
    commenter_login: str,
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    match = SLASH_CMD_RE.match(comment_body or "")
    if not match:
        return {"ok": True, "action": "ignored_no_command"}
    cmd = match.group(1).lower()
    role = client.get_collaborator_role(commenter_login)
    if role["bot"] or role["access_level"] < 30:
        return {"ok": False, "action": "denied_permission", "command": cmd, "actor": commenter_login, "access_level": role["access_level"]}
    if cmd == "/approve-tier3" and role["access_level"] < 40:
        return {"ok": False, "action": "denied_tier3_requires_maintainer", "command": cmd, "actor": commenter_login}
    if dry_run:
        return {"ok": True, "action": "dry_run", "command": cmd, "pr": int(pr_number), "actor": commenter_login}
    if cmd == "/enqueue":
        client.set_pr_labels(pr_number, add="mq:ready")
        return {"ok": True, "action": "labeled_mq_ready", "pr": int(pr_number)}
    if cmd == "/approve-tier3":
        client.set_pr_labels(pr_number, add="tier3:approved")
        return {"ok": True, "action": "labeled_tier3_approved", "pr": int(pr_number)}
    if cmd == "/rebase":
        client.update_pr_branch(pr_number)
        return {"ok": True, "action": "triggered_update_branch", "pr": int(pr_number)}
    if cmd in ("/fix-review", "/fix-conflict"):
        lbl = FIX_REVIEW_LABEL if cmd == "/fix-review" else FIX_CONFLICT_LABEL
        client.set_pr_labels(pr_number, add=lbl)
        return {"ok": True, "action": f"labeled_{lbl}", "pr": int(pr_number)}
    return {"ok": True, "action": "noop"}
