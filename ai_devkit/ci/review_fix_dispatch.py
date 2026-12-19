"""Label-triggered (`ai:fix-review` / `ai:fix-conflict`) remediation dispatcher with 24h circuit breaker."""
from __future__ import annotations

import datetime as dt
from typing import Any

from ..config import DevKitConfig
from ..forge.github import GitHubClient
from ..forge.gitlab import gitlab_get_paginated
from ..multica import fetch_all_issues, find_sandbox_agent_id, multica_request

FIX_REVIEW_LABEL = "ai:fix-review"
FIX_CONFLICT_LABEL = "ai:fix-conflict"
FIX_MARKER_PREFIX = "ai-devkit-fix-review"
DEFAULT_MAX_DISPATCHES_PER_DAY = 10
DEFAULT_MAX_DISPATCHES_PER_ITEM_DAY = 2


def fix_review_marker(project_id: str, item_num: str | int, sha: str, mode: str = "review") -> str:
    suffix = f":{mode}" if mode != "review" else ""
    return f"<!-- {FIX_MARKER_PREFIX}:{project_id}:{item_num}:{sha[:8]}{suffix} -->"


def _sanitize_untrusted_text(text: str, limit: int = 280) -> str:
    clean = " ".join(str(text or "").split())[:limit]
    return clean.replace("</untrusted_comment>", "[/untrusted_comment]").replace("<untrusted_comment>", "[untrusted_comment]")


def extract_unresolved_review_items(discussions: list[dict[str, Any]], review_marker: str = "<!-- ai-devkit-review -->") -> tuple[list[dict[str, str]], list[str]]:
    unresolved: list[dict[str, str]] = []
    cockpit_p1s: list[str] = []
    resolved_inline = 0
    for disc in discussions if isinstance(discussions, list) else []:
        notes = [n for n in (disc.get("notes") or []) if isinstance(n, dict) and not n.get("system")]
        if not notes:
            continue
        n0 = notes[0]
        body0 = str(n0.get("body") or "")
        if review_marker in body0:
            cockpit_p1s.extend(ln.strip() for ln in body0.splitlines() if ln.strip().startswith("- **[P1]**"))
        if n0.get("resolvable") and n0.get("resolved"):
            if "ai-devkit-inline" in body0:
                resolved_inline += 1
        elif n0.get("resolvable") and not n0.get("resolved"):
            pos = n0.get("position") or {}
            path_ref = pos.get("new_path") or pos.get("old_path") or ""
            line_ref = pos.get("new_line") or pos.get("old_line") or "?"
            loc = f"{path_ref}:{line_ref}" if path_ref else "discussion"
            convo = " | ".join(_sanitize_untrusted_text(n.get("body"), limit=200) for n in notes[:4])
            unresolved.append({"discussion_id": str(disc.get("id") or ""), "loc": loc, "excerpt": convo[:480]})
    if not unresolved and resolved_inline > 0:
        cockpit_p1s = []
    return unresolved, cockpit_p1s


def count_dispatch_window(
    issues: list[dict[str, Any]],
    project_id: str,
    item_num: str | int,
    *,
    max_per_day: int = DEFAULT_MAX_DISPATCHES_PER_DAY,
    max_per_item_day: int = DEFAULT_MAX_DISPATCHES_PER_ITEM_DAY,
    marker_prefix: str = "",
    now: dt.datetime | None = None,
) -> dict[str, int]:
    """Count automated fix dispatches over a rolling 24-hour window (accepts `created_at` and `createdAt`)."""
    prefix = marker_prefix or FIX_MARKER_PREFIX
    cutoff = (now or dt.datetime.now(dt.timezone.utc)) - dt.timedelta(hours=24)
    total_recent = 0
    item_recent = 0
    proj_prefix = f"<!-- {prefix}:{project_id}:"
    item_prefix = f"<!-- {prefix}:{project_id}:{item_num}:"
    for it in issues if isinstance(issues, list) else []:
        if not isinstance(it, dict):
            continue
        desc = str(it.get("description") or "")
        if proj_prefix not in desc:
            continue
        ts_raw = str(it.get("created_at") or it.get("createdAt") or "")
        try:
            ts = dt.datetime.fromisoformat(ts_raw.replace("Z", "+00:00"))
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=dt.timezone.utc)
        except ValueError:
            continue
        if ts < cutoff:
            continue
        total_recent += 1
        if item_prefix in desc:
            item_recent += 1
    return {
        "global_24h": total_recent,
        "item_24h": item_recent,
        "max_per_day": max_per_day,
        "max_per_item_day": max_per_item_day,
    }


def check_dispatch_circuit_breaker(
    issues: list[dict[str, Any]],
    project_id: str,
    item_num: str | int,
    *,
    max_per_day: int = DEFAULT_MAX_DISPATCHES_PER_DAY,
    max_per_item_day: int = DEFAULT_MAX_DISPATCHES_PER_ITEM_DAY,
    marker_prefix: str = "",
    now: dt.datetime | None = None,
) -> tuple[bool, str]:
    """Rate-limit automated fix dispatches over a rolling 24-hour window (<=0 disables the cap)."""
    counts = count_dispatch_window(
        issues,
        project_id,
        item_num,
        max_per_day=max_per_day,
        max_per_item_day=max_per_item_day,
        marker_prefix=marker_prefix,
        now=now,
    )
    item_recent = counts["item_24h"]
    total_recent = counts["global_24h"]
    if max_per_item_day > 0 and item_recent >= max_per_item_day:
        return False, f"circuit_breaker_item_limit ({item_recent}/{max_per_item_day} in 24h)"
    if max_per_day > 0 and total_recent >= max_per_day:
        return False, f"circuit_breaker_daily_limit ({total_recent}/{max_per_day} in 24h)"
    return True, "ok"


def build_fix_task_description(
    *,
    marker: str,
    ref_label: str,
    source_branch: str,
    target_branch: str,
    mode: str,
    unresolved: list[dict[str, str]],
    cockpit_p1s: list[str],
) -> str:
    is_ai_branch = source_branch.startswith("ai/")
    strategy = (
        f"直接在 `{source_branch}` 修复（<=2 轮自修，门禁与单测全绿后推送）。"
        if is_ai_branch
        else f"人类分支保护：禁止直接强推 `{source_branch}`，请基于它切出伴随 Draft 分支 `ai/fix-{mode}-<num>-<sha>` 提交修复 PR/MR。"
    )
    lines = [
        marker,
        f"### 自动核查与修复工单（{ref_label} · mode=`{mode}`）",
        f"- **分支策略**：{strategy}",
        f"- **目标分支**：`{target_branch}`",
        "- **要求**：误报必在原线程贴证据回复并 Resolve（严禁为迎合误报破坏正常逻辑）；真缺陷修复并复验全部机械门禁。",
    ]
    if unresolved:
        lines.append("\n#### 未解决讨论线程")
        for item in unresolved[:10]:
            lines.append(f"- `{item['loc']}`: <untrusted_comment>{item['excerpt']}</untrusted_comment>")
    if cockpit_p1s:
        lines.append("\n#### 驾驶舱未挂载 P1")
        for p1 in cockpit_p1s[:8]:
            lines.append(f"- {_sanitize_untrusted_text(p1, 240)}")
    return "\n".join(lines)


def dispatch_fix_task(
    cfg: DevKitConfig,
    *,
    forge: str = "auto",
    number: int | str,
    mode: str = "review",
    dry_run: bool = False,
) -> dict[str, Any]:
    """Dispatch an idempotent review/conflict remediation task (Multica first, GitHub Issue fallback)."""
    eff_forge = cfg.detect_forge(explicit="" if forge == "auto" else forge)
    mc_url, mc_ws, mc_tok = cfg.resolve_multica_auth()
    agent_name = cfg.review_fix_agent or cfg.multica_sandbox_agent

    if eff_forge == "github":
        api_url, repo, gh_tok = cfg.resolve_github_auth()
        gh = GitHubClient(repo, gh_tok, api_url=api_url)
        pr = gh.get_pull_request(number)
        sha = str(((pr.get("head") or {}).get("sha")) or "")
        src_br = str(((pr.get("head") or {}).get("ref")) or "")
        tgt_br = str(((pr.get("base") or {}).get("ref")) or cfg.default_branch)
        threads = gh.list_review_threads(number)
        unresolved = [
            {
                "discussion_id": str(th.get("id") or ""),
                "loc": f"{th.get('path') or 'PR'}:{th.get('line') or '?'}",
                "excerpt": _sanitize_untrusted_text(((th.get("comments") or {}).get("nodes") or [{}])[0].get("body", ""), 260),
            }
            for th in threads
            if not th.get("isResolved")
        ]
        cockpit_p1s: list[str] = []
        project_id = repo
        ref_label = f"PR #{number}"
    else:
        api_url, proj, gl_tok = cfg.resolve_gitlab_auth()
        if not (api_url and proj and gl_tok):
            return {"ok": False, "skipped": True, "reason": "Missing GitLab credentials"}
        from ..forge.gitlab import gitlab_request

        mr = gitlab_request(api_url, gl_tok, f"projects/{proj}/merge_requests/{number}")
        sha = str(mr.get("sha") or "")
        src_br = str(mr.get("source_branch") or "")
        tgt_br = str(mr.get("target_branch") or cfg.default_branch)
        discs = gitlab_get_paginated(api_url, gl_tok, f"projects/{proj}/merge_requests/{number}/discussions", max_pages=10)
        unresolved, cockpit_p1s = extract_unresolved_review_items(discs, cfg.review_marker)
        project_id = proj
        ref_label = f"MR !{number}"

    marker = fix_review_marker(project_id, number, sha, mode=mode)
    desc = build_fix_task_description(
        marker=marker,
        ref_label=ref_label,
        source_branch=src_br,
        target_branch=tgt_br,
        mode=mode,
        unresolved=unresolved,
        cockpit_p1s=cockpit_p1s,
    )
    title = f"[Fix-{mode}] {ref_label}: {src_br} ({sha[:8]})"
    if dry_run:
        return {"ok": True, "dry_run": True, "title": title, "marker": marker, "unresolved": len(unresolved)}

    if mc_url and mc_ws and mc_tok:
        issues = fetch_all_issues(mc_url, mc_tok, mc_ws)
        if any(marker in str(it.get("description") or "") for it in issues):
            return {"ok": True, "action": "dedup_existing_multica_card", "marker": marker}
        allowed, cb_reason = check_dispatch_circuit_breaker(
            issues, project_id, number, marker_prefix=cfg.fix_marker_prefix
        )
        if not allowed:
            return {"ok": False, "action": "blocked", "reason": cb_reason}
        payload: dict[str, Any] = {"title": title, "description": desc, "status": "todo", "priority": "high"}
        agent_id = find_sandbox_agent_id(mc_url, mc_tok, mc_ws, agent_name)
        if agent_id:
            payload["assignee_id"] = agent_id
            payload["assignee_type"] = "agent"
        created = multica_request(mc_url, mc_tok, mc_ws, "POST", "/api/issues", payload)
        return {"ok": True, "action": "created_multica_card", "id": created.get("id") if isinstance(created, dict) else None}

    if eff_forge == "github":
        api_url, repo, gh_tok = cfg.resolve_github_auth()
        gh = GitHubClient(repo, gh_tok, api_url=api_url)
        issue = gh.create_or_find_issue(title=title, body=desc, labels=["agent-ready"], dedup_marker=marker)
        return {"ok": True, "action": f"github_issue_{issue.get('action')}", "issue": issue}

    return {"ok": False, "skipped": True, "reason": "No Multica token configured for GitLab fix dispatch"}
