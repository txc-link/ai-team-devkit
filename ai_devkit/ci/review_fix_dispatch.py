"""Label-triggered (`ai:fix-review` / `ai:fix-conflict`) remediation dispatcher with 24h circuit breaker."""
from __future__ import annotations

import datetime as dt
import fnmatch
import re
import sys
from typing import Any, Mapping

from ..config import DevKitConfig
from ..forge.github import GitHubClient
from ..forge.gitlab import gitlab_get_paginated
from ..multica import fetch_all_issues, find_sandbox_agent_id, multica_request
from ..tier_policy import classify_files_tier

FIX_REVIEW_LABEL = "ai:fix-review"
FIX_CONFLICT_LABEL = "ai:fix-conflict"
FIXING_LABEL = "ai:fixing"
FIX_FAILED_LABEL = "ai:fix-failed"
FIX_MARKER_PREFIX = "ai-devkit-fix-review"
FIX_AGENT_MARKER_RE = re.compile(r"<!--\s*ai-devkit-fix-agent:([^\s>]+)\s*-->")
DEFAULT_MAX_DISPATCHES_PER_DAY = 10
DEFAULT_MAX_DISPATCHES_PER_ITEM_DAY = 2
DEFAULT_BOT_ROUTING = {
    "bot:pi": "uni-ai-pi-bot",
    "bot:claude": "uni-ai-claude-bot",
    "bot:codex": "uni-ai-codex-worker",
}
DEFAULT_BOT_ESCALATION_ORDER = ("uni-ai-codex-worker", "uni-ai-claude-bot", "uni-ai-pi-bot")


def bot_author_model(agent_name: str) -> str:
    low = str(agent_name or "").strip().lower()
    if "claude" in low:
        return "claude"
    if "-pi-" in low or low.endswith("-pi") or low == "pi":
        return "pi"
    return "codex"


def _known_bot_agents(cfg: DevKitConfig, default_agent: str) -> set[str]:
    """Return the trusted set of bot agents this config may ever dispatch to."""
    known = set(DEFAULT_BOT_ESCALATION_ORDER) | set(DEFAULT_BOT_ROUTING.values())
    if str(default_agent or "").strip():
        known.add(str(default_agent).strip())
    for bot in getattr(cfg, "review_bot_escalation_order", None) or ():
        if str(bot or "").strip():
            known.add(str(bot).strip())
    routing = getattr(cfg, "review_bot_routing", None)
    if isinstance(routing, Mapping):
        for bot in routing.values():
            if str(bot or "").strip():
                known.add(str(bot).strip())
    for rule in getattr(cfg, "review_bot_routing_rules", None) or ():
        if isinstance(rule, Mapping) and str(rule.get("agent") or "").strip():
            known.add(str(rule["agent"]).strip())
    return known


def _matches_routing_rule(rule: Mapping[str, Any], *, changed_files: list[str], tier: str, mode: str, labels_low: set[str]) -> bool:
    if not isinstance(rule, Mapping) or not str(rule.get("agent") or "").strip():
        return False
    r_mode = str(rule.get("mode") or "").strip().lower()
    if r_mode and r_mode != mode.lower():
        return False
    r_tier = str(rule.get("tier") or "").strip().lower()
    if r_tier and r_tier != tier.lower():
        return False
    r_labels = [str(x).strip().lower() for x in (rule.get("labels") or []) if str(x).strip()]
    if r_labels and not any(lb in labels_low for lb in r_labels):
        return False
    r_paths = [str(x).strip() for x in (rule.get("paths") or []) if str(x).strip()]
    if r_paths:
        if not changed_files:
            return False
        if not any(fp.startswith(pat) or fnmatch.fnmatch(fp, pat) for fp in changed_files for pat in r_paths):
            return False
    return bool(r_mode or r_tier or r_labels or r_paths)


def resolve_bot_agent(
    labels: list[str],
    default_agent: str,
    routing: Mapping[str, str] | None = None,
    *,
    changed_files: list[str] | None = None,
    tier: str = "",
    mode: str = "",
    routing_rules: list[dict[str, Any]] | None = None,
    previous_agents: list[str] | None = None,
    escalation_order: tuple[str, ...] | list[str] | None = None,
) -> str:
    low = {str(lb or "").strip().lower() for lb in labels}
    table = dict(DEFAULT_BOT_ROUTING)
    if routing:
        for k, v in routing.items():
            kl, vs = str(k or "").strip().lower(), str(v or "").strip()
            if kl and vs:
                table[kl] = vs
    for label_name, bot_name in table.items():
        if label_name in low:
            return bot_name
    selected = default_agent
    for rule in routing_rules or ():
        if _matches_routing_rule(rule, changed_files=changed_files or [], tier=tier, mode=mode, labels_low=low):
            selected = str(rule["agent"]).strip()
            break
    prev = [str(a).strip() for a in (previous_agents or []) if str(a).strip()]
    if prev and selected in prev:
        order = tuple(str(a).strip() for a in (escalation_order or DEFAULT_BOT_ESCALATION_ORDER) if str(a).strip())
        for cand in order:
            if cand not in prev:
                return cand
    return selected


def extract_previous_dispatch_agents(
    issues: list[dict[str, Any]],
    project_id: str,
    item_num: str | int,
    *,
    marker_prefix: str = "",
    now: dt.datetime | None = None,
    allowed_agents: set[str] | list[str] | tuple[str, ...] | None = None,
) -> list[str]:
    """Return trusted agents already dispatched for `(project_id, item_num)` inside the rolling 24h window, oldest first."""
    prefix = marker_prefix or FIX_MARKER_PREFIX
    item_prefix = f"<!-- {prefix}:{project_id}:{item_num}:"
    cutoff = (now or dt.datetime.now(dt.timezone.utc)) - dt.timedelta(hours=24)
    allowed = {str(a).strip() for a in allowed_agents if str(a).strip()} if allowed_agents is not None else None
    matched: list[tuple[dt.datetime, str]] = []
    for it in issues if isinstance(issues, list) else []:
        if not isinstance(it, dict):
            continue
        desc = str(it.get("description") or "")
        if not desc.lstrip().startswith(item_prefix):
            continue
        try:
            ts = dt.datetime.fromisoformat(str(it.get("created_at") or it.get("createdAt") or "").replace("Z", "+00:00"))
            ts = ts.replace(tzinfo=dt.timezone.utc) if ts.tzinfo is None else ts
        except ValueError:
            continue
        if ts < cutoff:
            continue
        m = FIX_AGENT_MARKER_RE.search(desc)
        if not m:
            continue
        agent = m.group(1).strip()
        if not agent or (allowed is not None and agent not in allowed):
            continue
        matched.append((ts, agent))
    matched.sort(key=lambda pair: pair[0])
    seen: list[str] = []
    for _, agent in matched:
        if agent not in seen:
            seen.append(agent)
    return seen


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
    forge: str = "gitlab",
    project_id: str = "",
    number: str | int = "",
    agent_name: str = "",
    round_num: int = 1,
    escalated_from: str = "",
) -> str:
    is_ai_branch = source_branch.startswith("ai/")
    is_gh = forge == "github"
    author_model = bot_author_model(agent_name)
    req_word = "PR" if is_gh else "MR"
    strategy = (
        f"直接在 `{source_branch}` 修复（<=2 轮自修，门禁与单测全绿后推送）。"
        if is_ai_branch
        else f"人类分支保护：禁止直接强推 `{source_branch}`，请基于它切出伴随 Draft 分支 `ai/fix-{mode}-<num>-<sha>` 提交修复 {req_word}。"
    )
    esc_line = f"- **跨 Bot 升级**：第 {round_num} 轮（自 `{escalated_from}` 升级至 `{agent_name}`）" if escalated_from else ""
    lines = [
        marker,
        f"<!-- ai-devkit-fix-agent:{agent_name or 'default'} -->",
        f"### 自动核查与修复工单（{ref_label} · mode=`{mode}`）",
        f"- **分支策略**：{strategy}",
        f"- **目标分支**：`{target_branch}`",
        *([esc_line] if esc_line else []),
        f"- **Trailer 规范**：提交末尾与伴随 {req_word} 描述顶部须携带 `AI-Author-Model: {author_model}` 与 `Work-Item: <工单号或ADHOC>`。",
        "- **要求**：误报必在原线程贴证据回复并 Resolve（严禁为迎合误报破坏正常逻辑）；真缺陷修复并复验全部机械门禁。",
    ]
    if is_gh and project_id and number:
        lines.extend(
            [
                f"- **回复命令**：`gh api repos/{project_id}/pulls/{number}/comments/<comment_id>/replies -f body=...`",
                "- **Resolve 命令**：`gh api graphql` 调用 `resolveReviewThread(input:{threadId:\"<discussion_id>\"})`",
                f"- **收尾解标**：`gh pr edit {number} --remove-label {FIXING_LABEL} --remove-label {FIX_REVIEW_LABEL}`（2 轮仍失败则改贴 `{FIX_FAILED_LABEL}`）",
            ]
        )
    if unresolved:
        lines.append("\n#### 未解决讨论线程")
        for item in unresolved[:10]:
            cid_tag = f" / `comment_id={item['comment_id']}`" if item.get("comment_id") else ""
            did_tag = f"`discussion_id={item.get('discussion_id', '')}`{cid_tag} " if item.get("discussion_id") else ""
            lines.append(f"- {did_tag}`{item['loc']}`: <untrusted_comment>{item['excerpt']}</untrusted_comment>")
    if cockpit_p1s:
        lines.append("\n#### 驾驶舱未挂载 P1")
        for p1 in cockpit_p1s[:8]:
            lines.append(f"- {_sanitize_untrusted_text(p1, 240)}")
    return "\n".join(lines)


def _swap_github_trigger_label(gh: GitHubClient, number: int | str, current_labels: list[str], trigger_label: str) -> None:
    if not any(lb.lower() == trigger_label.lower() for lb in current_labels):
        return
    try:
        gh.set_pr_labels(number, current_labels=current_labels, add=FIXING_LABEL, remove=trigger_label)
    except Exception as exc:
        print(f"[review_fix_dispatch] WARN: failed to swap {trigger_label} -> {FIXING_LABEL} on PR #{number}: {exc}", file=sys.stderr)


def _post_github_rate_limit_comment(gh: GitHubClient, number: int | str, reason: str) -> None:
    day_tag = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")
    marker = f"<!-- ai-devkit-fix-rate-limit:{number}:{day_tag} -->"
    try:
        gh.upsert_pr_comment(number, marker, f"{marker}\n> ⚠️ **云端 AI 修复熔断保护已触发**：{reason}")
    except Exception as exc:
        print(f"[review_fix_dispatch] WARN: failed to post rate-limit comment on PR #{number}: {exc}", file=sys.stderr)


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
    default_agent = cfg.review_fix_agent or cfg.multica_sandbox_agent
    gh: GitHubClient | None = None
    pr_labels: list[str] = []
    changed_files: list[str] = []
    pr_tier = ""
    agent_name = default_agent
    eff_mode = mode

    if eff_forge == "github":
        api_url, repo, gh_tok = cfg.resolve_github_auth()
        gh = GitHubClient(repo, gh_tok, api_url=api_url)
        pr = gh.get_pull_request(number)
        sha = str(((pr.get("head") or {}).get("sha")) or "")
        src_br = str(((pr.get("head") or {}).get("ref")) or "")
        tgt_br = str(((pr.get("base") or {}).get("ref")) or cfg.default_branch)
        pr_labels = [str(lb.get("name") or "") for lb in (pr.get("labels") or []) if isinstance(lb, dict)]
        has_conflicts = pr.get("mergeable") is False or str(pr.get("mergeable_state") or "").lower() == "dirty"
        raw_files = gh.list_pr_files(number)
        changed_files = [str(f) for f in raw_files] if isinstance(raw_files, (list, tuple)) else []
        pr_tier = classify_files_tier(changed_files, cfg) if changed_files else ""
        agent_name = resolve_bot_agent(
            pr_labels, default_agent, getattr(cfg, "review_bot_routing", None),
            changed_files=changed_files, tier=pr_tier, mode=eff_mode,
            routing_rules=getattr(cfg, "review_bot_routing_rules", None),
        )
        threads = gh.list_review_threads(number)
        unresolved: list[dict[str, str]] = []
        for th in threads:
            if th.get("isResolved"):
                continue
            nodes = [c for c in ((th.get("comments") or {}).get("nodes") or []) if isinstance(c, dict)]
            convo = " | ".join(_sanitize_untrusted_text(c.get("body", ""), 200) for c in nodes[:4])
            item: dict[str, str] = {
                "discussion_id": str(th.get("id") or ""),
                "loc": f"{th.get('path') or 'PR'}:{th.get('line') or '?'}",
                "excerpt": convo[:480],
            }
            if nodes and nodes[0].get("databaseId"):
                item["comment_id"] = str(nodes[0]["databaseId"])
            unresolved.append(item)
        cockpit_p1s: list[str] = []
        for c in gh.list_issue_comments(number):
            body = str(c.get("body") or "")
            if cfg.review_marker in body:
                cockpit_p1s.extend(ln.strip() for ln in body.splitlines() if ln.strip().startswith("- **[P1]**"))
        if eff_mode == "auto":
            eff_mode = "conflict" if (has_conflicts and not unresolved and not cockpit_p1s) else "review"
        if eff_mode == "conflict" and not has_conflicts:
            return {"ok": True, "action": "noop_no_conflicts", "pr": str(number), "sha": sha[:8]}
        if eff_mode == "review" and not unresolved and not cockpit_p1s:
            return {"ok": True, "action": "noop_no_unresolved_reviews", "pr": str(number), "sha": sha[:8]}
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
        if eff_mode == "auto":
            eff_mode = "review"
        project_id = proj
        ref_label = f"MR !{number}"

    trigger_label = FIX_CONFLICT_LABEL if eff_mode == "conflict" else FIX_REVIEW_LABEL
    marker = fix_review_marker(project_id, number, sha, mode=eff_mode)
    desc = build_fix_task_description(
        marker=marker,
        ref_label=ref_label,
        source_branch=src_br,
        target_branch=tgt_br,
        mode=eff_mode,
        unresolved=unresolved,
        cockpit_p1s=cockpit_p1s,
        forge=eff_forge,
        project_id=project_id,
        number=number,
        agent_name=agent_name,
    )
    title = f"[Fix-{eff_mode}] {ref_label}: {src_br} ({sha[:8]})"
    if dry_run:
        return {"ok": True, "dry_run": True, "title": title, "marker": marker, "agent": agent_name, "mode": eff_mode, "unresolved": len(unresolved)}

    if mc_url and mc_ws and mc_tok:
        issues = fetch_all_issues(mc_url, mc_tok, mc_ws)
        if any(str(it.get("status") or "").lower() not in ("done", "cancelled") and marker in str(it.get("description") or "") for it in issues):
            if gh is not None:
                _swap_github_trigger_label(gh, number, pr_labels, trigger_label)
            return {"ok": True, "action": "dedup_existing_multica_card", "marker": marker}
        allowed, cb_reason = check_dispatch_circuit_breaker(
            issues, project_id, number, marker_prefix=cfg.fix_marker_prefix
        )
        if not allowed:
            if gh is not None:
                _post_github_rate_limit_comment(gh, number, cb_reason)
            return {"ok": False, "action": "blocked", "reason": cb_reason}
        prev_agents = extract_previous_dispatch_agents(
            issues,
            project_id,
            number,
            marker_prefix=cfg.fix_marker_prefix,
            allowed_agents=_known_bot_agents(cfg, default_agent),
        )
        escalated_from = ""
        if prev_agents:
            nxt_agent = resolve_bot_agent(
                pr_labels, default_agent, getattr(cfg, "review_bot_routing", None),
                changed_files=changed_files, tier=pr_tier, mode=eff_mode,
                routing_rules=getattr(cfg, "review_bot_routing_rules", None),
                previous_agents=prev_agents,
                escalation_order=getattr(cfg, "review_bot_escalation_order", None),
            )
            if nxt_agent != agent_name:
                escalated_from = prev_agents[-1]
                agent_name = nxt_agent
                desc = build_fix_task_description(
                    marker=marker, ref_label=ref_label, source_branch=src_br, target_branch=tgt_br,
                    mode=eff_mode, unresolved=unresolved, cockpit_p1s=cockpit_p1s, forge=eff_forge,
                    project_id=project_id, number=number, agent_name=agent_name,
                    round_num=len(prev_agents) + 1, escalated_from=escalated_from,
                )
        payload: dict[str, Any] = {"title": title, "description": desc, "status": "todo", "priority": "high"}
        agent_id = find_sandbox_agent_id(mc_url, mc_tok, mc_ws, agent_name)
        if agent_id:
            payload["assignee_id"] = agent_id
            payload["assignee_type"] = "agent"
        created = multica_request(mc_url, mc_tok, mc_ws, "POST", "/api/issues", payload)
        if gh is not None:
            ident = str(created.get("identifier") or created.get("id") or "") if isinstance(created, dict) else ""
            disp_marker = f"<!-- ai-devkit-fix-dispatch:{number}:{sha[:8]} -->"
            try:
                gh.upsert_pr_comment(
                    number,
                    disp_marker,
                    f"{disp_marker}\n🤖 已派发 Multica 工单 `{ident}` 给 `{agent_name}`（模式：`{eff_mode}`，HEAD `{sha[:8]}`，标签已切换为 `{FIXING_LABEL}`）。",
                )
            except Exception as exc:
                print(f"[review_fix_dispatch] WARN: failed to post dispatch comment on PR #{number}: {exc}", file=sys.stderr)
            _swap_github_trigger_label(gh, number, pr_labels, trigger_label)
        return {"ok": True, "action": "created_multica_card", "agent": agent_name, "id": created.get("id") if isinstance(created, dict) else None}

    if eff_forge == "github" and gh is not None:
        issue = gh.create_or_find_issue(title=title, body=desc, labels=["agent-ready", trigger_label], dedup_marker=marker)
        return {"ok": True, "action": f"github_issue_{issue.get('action')}", "issue": issue}

    return {"ok": False, "skipped": True, "reason": "No Multica token configured for GitLab fix dispatch"}
