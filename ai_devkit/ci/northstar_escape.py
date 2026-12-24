"""7-day auto-merge escape rate, lead time, and 3-signal downgrade advisory (stdlib-only)."""
from __future__ import annotations

import datetime as dt
import re
import statistics
from typing import Any, Mapping

from ..config import DevKitConfig
from ..forge.github import GitHubClient
from ..forge.gitlab_client import GitLabClient
from ..gates.two_team_sod import TRAILER_REVIEWER_RE, TRAILER_VERDICT_RE, clean_meta_value, is_placeholder

_REVERT_HOTFIX_TITLE_RE = re.compile(r"^(?:revert(?:\s+|\(|:)|hotfix(?:\s+|\(|:))", re.I)
_REF_NUM_RE = re.compile(r"(?:#|!)(\d+)")
_REVERT_LABELS = frozenset({"revert", "ci:hotfix", "hotfix"})
_AUTO_LABELS = frozenset({"tier:1", "tier:2", "mq:ready"})


def _parse_iso(ts: Any) -> dt.datetime | None:
    if not ts:
        return None
    try:
        parsed = dt.datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        return parsed.replace(tzinfo=dt.timezone.utc) if parsed.tzinfo is None else parsed
    except ValueError:
        return None


def _extract_label_names(item: Mapping[str, Any]) -> set[str]:
    out: set[str] = set()
    for lb in item.get("labels") or ():
        name = lb.get("name") if isinstance(lb, Mapping) else lb
        s = str(name or "").strip().lower()
        if s:
            out.add(s)
    return out


def _item_number(item: Mapping[str, Any]) -> int | None:
    for key in ("number", "iid"):
        raw = item.get(key)
        if isinstance(raw, int) and not isinstance(raw, bool):
            return raw
        if isinstance(raw, str) and raw.strip().isdigit():
            return int(raw.strip())
    return None


def is_auto_merged_candidate(item: Mapping[str, Any]) -> bool:
    """Return True if a merged PR/MR qualifies as an auto-merged Tier-1/2 or two-team SoD merge."""
    if item.get("auto_merged") is True:
        return True
    if item.get("draft") or item.get("work_in_progress"):
        return False
    labels = _extract_label_names(item)
    if "tier3:approved" in labels or "tier:3" in labels:
        return False
    if labels & _AUTO_LABELS:
        return True
    body = str(item.get("body") or item.get("description") or "")
    rev_m = TRAILER_REVIEWER_RE.search(body)
    ver_m = TRAILER_VERDICT_RE.search(body)
    if rev_m and ver_m:
        rev = clean_meta_value(rev_m.group(1))
        ver = clean_meta_value(ver_m.group(1)).upper()
        if not is_placeholder(rev) and ver == "APPROVE":
            return True
    return False


def is_revert_or_hotfix_pr(item: Mapping[str, Any]) -> bool:
    """Return True if a PR/MR represents a revert or hotfix."""
    title = str(item.get("title") or "").strip()
    if title and _REVERT_HOTFIX_TITLE_RE.match(title):
        return True
    return bool(_extract_label_names(item) & _REVERT_LABELS)


def compute_auto_merge_escape_metrics(
    merged_items: list[Mapping[str, Any]],
    *,
    max_escape_rate_pct: float = 5.0,
    fpr_pct: float | None = None,
    first_pass_ci_rate_pct: float | None = None,
    escape_window_days: int = 7,
) -> dict[str, Any]:
    """Compute 7-day auto-merge escape rate, median lead time, and 3-signal downgrade advisory."""
    auto_items: list[tuple[int | None, dt.datetime | None, dt.datetime | None]] = []
    auto_by_num: dict[int, dt.datetime | None] = {}
    lead_hours: list[float] = []
    reverts: list[Mapping[str, Any]] = []

    for item in merged_items or ():
        if not isinstance(item, Mapping):
            continue
        if is_revert_or_hotfix_pr(item):
            reverts.append(item)
            continue
        if not is_auto_merged_candidate(item):
            continue
        num = _item_number(item)
        created_at = _parse_iso(item.get("created_at"))
        merged_at = _parse_iso(item.get("merged_at") or item.get("updated_at"))
        auto_items.append((num, created_at, merged_at))
        if num is not None:
            auto_by_num[num] = merged_at
        if created_at and merged_at and merged_at >= created_at:
            lead_hours.append(round((merged_at - created_at).total_seconds() / 3600.0, 2))

    window = dt.timedelta(days=max(1, int(escape_window_days)))
    escaped_refs: list[str] = []
    matched_auto_keys: set[str] = set()
    for rv in reverts:
        rv_num = _item_number(rv)
        rv_merged = _parse_iso(rv.get("merged_at") or rv.get("updated_at"))
        text = f"{rv.get('title', '')}\n{rv.get('body', '')}\n{rv.get('description', '')}"
        refs = [int(x) for x in _REF_NUM_RE.findall(text)]
        matched = False
        for ref_num in refs:
            if ref_num not in auto_by_num:
                continue
            orig_merged = auto_by_num[ref_num]
            if orig_merged is None or rv_merged is None or (dt.timedelta(0) <= (rv_merged - orig_merged) <= window):
                key = f"ref:{ref_num}"
                if key not in matched_auto_keys:
                    matched_auto_keys.add(key)
                    escaped_refs.append(f"#{ref_num}" if rv_num is None else f"#{rv_num}->#{ref_num}")
                matched = True
                break
        if not matched and rv_merged is not None and auto_items:
            for orig_num, _, orig_merged in auto_items:
                if orig_merged is not None and dt.timedelta(0) <= (rv_merged - orig_merged) <= window:
                    label = f"#{rv_num}" if rv_num is not None else str(rv.get("title") or "revert")[:40]
                    if label not in matched_auto_keys:
                        matched_auto_keys.add(label)
                        escaped_refs.append(label)
                    break

    auto_count = len(auto_items)
    escaped_count = len(escaped_refs)
    escape_rate_pct = round((escaped_count / auto_count) * 100.0, 1) if auto_count else None
    median_lead = round(statistics.median(lead_hours), 2) if lead_hours else None

    reasons: list[str] = []
    if escape_rate_pct is not None and escape_rate_pct > float(max_escape_rate_pct):
        reasons.append(f"7-day auto-merge escape rate {escape_rate_pct:.1f}% > {float(max_escape_rate_pct):.1f}%")
    if fpr_pct is not None and fpr_pct > 15.0:
        reasons.append(f"AI review FPR {fpr_pct:.1f}% > 15.0%")
    if first_pass_ci_rate_pct is not None and first_pass_ci_rate_pct < 70.0:
        reasons.append(f"First-pass CI rate {first_pass_ci_rate_pct:.1f}% < 70.0%")

    return {
        "auto_merged_prs": auto_count,
        "auto_merge_escaped_prs": escaped_count,
        "auto_merge_escape_rate_pct": escape_rate_pct,
        "queue_lead_time_median_hours": median_lead,
        "max_escape_rate_pct": float(max_escape_rate_pct),
        "downgrade_recommended": bool(reasons),
        "downgrade_reasons": reasons,
        "escaped_refs": escaped_refs,
    }


def render_escape_markdown_section(escape: Mapping[str, Any]) -> list[str]:
    """Render optional markdown downgrade advisory block when 3-signal guard trips."""
    if not escape.get("downgrade_recommended"):
        return []
    lines = [
        "",
        "## ⚠️ L3 自动合入降级建议（3-Signal Risk Guard）",
        "- 建议临时将 `auto_tier2_two_team: false` 切回人工 `/enqueue`，并复盘缺失门禁：",
    ]
    for reason in escape.get("downgrade_reasons") or ():
        lines.append(f"  - {reason}")
    refs = escape.get("escaped_refs") or ()
    if refs:
        lines.append(f"- **关联回滚/热修样本**：{', '.join(f'`{r}`' for r in list(refs)[:10])}")
    return lines


def post_risk_advisory_github_issue(
    cfg: DevKitConfig,
    digest: Mapping[str, Any],
    *,
    env: Mapping[str, str] | None = None,
    gh_client: GitHubClient | None = None,
) -> dict[str, Any]:
    """Open a deduplicated GitHub advisory issue when weekly 3-signal downgrade is triggered."""
    escape = digest.get("auto_merge_escape") if isinstance(digest.get("auto_merge_escape"), Mapping) else {}
    if not escape.get("downgrade_recommended"):
        return {"posted": False, "reason": "downgrade_not_recommended"}
    client = gh_client
    if client is None:
        api, repo, tok = cfg.resolve_github_auth(env)
        if not (repo and tok):
            return {"posted": False, "reason": "Missing GitHub repo or token"}
        client = GitHubClient(repo, tok, api_url=api)
    week_key = str(digest.get("generated_at") or "")[:10]
    marker = f"<!-- ai-devkit-northstar-downgrade:{week_key} -->"
    body = "\n".join(
        [
            marker,
            f"### {cfg.project_name} 自动合入风险降级建议（{week_key}）",
            *render_escape_markdown_section(escape),
            "",
            "_由 `ai-devkit ci northstar` 自动生成 — 不会自动修改仓库配置。_",
        ]
    )
    title = f"[Northstar Advisory] {cfg.project_name} 建议暂停自动合入并复盘门禁（{week_key}）"
    res = client.create_or_find_issue(title=title, body=body, labels=["northstar-report"], dedup_marker=marker)
    return {"posted": True, **res}


def _resolve_gitlab_issue_client(
    cfg: DevKitConfig,
    *,
    env: Mapping[str, str] | None = None,
    gitlab_client: GitLabClient | None = None,
    api_url: str = "",
    project_id: str = "",
) -> tuple[GitLabClient | None, str]:
    if gitlab_client is not None:
        return gitlab_client, ""
    cfg_api, cfg_proj, tok = cfg.resolve_gitlab_auth(env)
    eff_api = (api_url or cfg_api).rstrip("/")
    eff_proj = (project_id or cfg_proj).strip("/")
    if not (eff_api and eff_proj and tok):
        return None, "Missing GitLab api_url, project_id, or token"
    return GitLabClient(eff_proj, tok, api_url=eff_api), ""


def post_northstar_gitlab_issue(
    cfg: DevKitConfig,
    digest: Mapping[str, Any],
    *,
    markdown: str,
    env: Mapping[str, str] | None = None,
    gitlab_client: GitLabClient | None = None,
    api_url: str = "",
    project_id: str = "",
) -> dict[str, Any]:
    """Open a deduplicated weekly Northstar digest issue on GitLab."""
    client, err = _resolve_gitlab_issue_client(cfg, env=env, gitlab_client=gitlab_client, api_url=api_url, project_id=project_id)
    if client is None:
        return {"posted": False, "forge": "gitlab", "reason": err}
    week_key = str(digest.get("generated_at") or "")[:10]
    marker = f"<!-- ai-devkit-northstar:{week_key} -->"
    body = f"{marker}\n{markdown}"
    title = f"[Northstar] {cfg.project_name} AI 工程效能周报（{week_key}）"
    res = client.create_or_find_issue(title=title, body=body, labels=["northstar-report"], dedup_marker=marker)
    return {"posted": True, "forge": "gitlab", **res}


def post_risk_advisory_gitlab_issue(
    cfg: DevKitConfig,
    digest: Mapping[str, Any],
    *,
    env: Mapping[str, str] | None = None,
    gitlab_client: GitLabClient | None = None,
    api_url: str = "",
    project_id: str = "",
) -> dict[str, Any]:
    """Open a deduplicated GitLab advisory issue when weekly 3-signal downgrade is triggered."""
    escape = digest.get("auto_merge_escape") if isinstance(digest.get("auto_merge_escape"), Mapping) else {}
    if not escape.get("downgrade_recommended"):
        return {"posted": False, "forge": "gitlab", "reason": "downgrade_not_recommended"}
    client, err = _resolve_gitlab_issue_client(cfg, env=env, gitlab_client=gitlab_client, api_url=api_url, project_id=project_id)
    if client is None:
        return {"posted": False, "forge": "gitlab", "reason": err}
    week_key = str(digest.get("generated_at") or "")[:10]
    marker = f"<!-- ai-devkit-northstar-downgrade:{week_key} -->"
    body = "\n".join(
        [
            marker,
            f"### {cfg.project_name} 自动合入风险降级建议（{week_key}）",
            *render_escape_markdown_section(escape),
            "",
            "_由 `ai-devkit ci northstar` 自动生成 — 不会自动修改仓库配置。_",
        ]
    )
    title = f"[Northstar Advisory] {cfg.project_name} 建议暂停自动合入并复盘门禁（{week_key}）"
    res = client.create_or_find_issue(title=title, body=body, labels=["northstar-report"], dedup_marker=marker)
    return {"posted": True, "forge": "gitlab", **res}
