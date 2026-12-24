"""Enhanced Multica board reconciliation against live GitHub PR state (stdlib-only)."""
from __future__ import annotations

import datetime as dt
import re
from typing import Any, Callable, Mapping

from ..config import DevKitConfig
from ..multica import (
    LOCAL_WORKTREE_MARKER,
    merge_t3_context_anchors,
    parse_t3_context_anchor,
    resolve_multica_project_id,
    upsert_t3_context_anchor,
)

GH_SYNC_START = "<!-- github-ci-sync:start -->"
GH_SYNC_END = "<!-- github-ci-sync:end -->"
GH_PR_MARKER_RE = re.compile(r"<!--\s*github-pr-mirror:([^:]+):(\d+)\s*-->")
BRANCH_MIRROR_RE = re.compile(r"<!--\s*(?:github|gitlab)-branch-mirror:[^:]+:([^\s>]+?)\s*-->")
FIX_ACTIVE_LABELS = frozenset({"ai:fixing", "ai:fix-review", "ai:fix-conflict"})
_ROUND_RE = re.compile(r":r(\d+)\s*-->", re.I)


def _build_fix_detail_re(extra_prefix: str = "") -> re.Pattern[str]:
    prefixes = [
        r"ai-devkit-fix-(?:review|conflict)",
        r"github-fix-(?:review|conflict)",
        r"gitlab-fix-(?:review|conflict)",
    ]
    extra = str(extra_prefix or "").strip()
    if extra:
        prefixes.append(re.escape(extra))
    joined = "|".join(prefixes)
    return re.compile(rf"<!--\s*(?:{joined}):([^:]+):(\d+):([0-9a-fA-F]{{7,40}})?[^>]*-->")


def _build_pr_url_re(repo: str) -> re.Pattern[str]:
    return re.compile(rf"https?://[^/\s)]+/{re.escape(repo)}/pull/(\d+)\b", re.I)


def _parse_created_key(item: Mapping[str, Any], desc: str) -> tuple[str, int]:
    ts = str(item.get("created_at") or item.get("createdAt") or "")
    rm = _ROUND_RE.search(desc)
    rnd = int(rm.group(1)) if rm else 1
    return ts, rnd


def _extract_pr_labels(pr: Mapping[str, Any]) -> tuple[bool, set[str]]:
    raw = pr.get("labels")
    if not isinstance(raw, list):
        return False, set()
    out: set[str] = set()
    for lb in raw:
        name = lb.get("name") if isinstance(lb, Mapping) else lb
        s = str(name or "").strip().lower()
        if s:
            out.add(s)
    return True, out


def _upsert_sync_block(existing_desc: str, sync_block: str) -> str:
    block = f"{GH_SYNC_START}\n{sync_block.strip()}\n{GH_SYNC_END}"
    pattern = re.compile(rf"{re.escape(GH_SYNC_START)}.*?{re.escape(GH_SYNC_END)}", flags=re.S)
    if pattern.search(existing_desc):
        return pattern.sub(lambda _m: block, existing_desc).strip()
    return (existing_desc.rstrip() + "\n\n" + block).strip() if existing_desc.strip() else block


def reconcile_multica_board_impl(
    cfg: DevKitConfig,
    client: Any,
    *,
    repo_slug: str = "",
    dry_run: bool = False,
    env: Mapping[str, str] | None = None,
    fetch_issues_fn: Callable[..., list[dict[str, Any]]],
    request_fn: Callable[..., Any],
    now: dt.datetime | None = None,
    warn_fn: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Reconcile PR mirror cards, manual PR-linked cards, fix sub-cards & orphan `[WIP]` cards."""
    url, ws_id, token = cfg.resolve_multica_auth(env)
    if not (url and ws_id and token):
        return {"ok": False, "skipped": True, "checked": 0, "updated": []}
    repo = (repo_slug or getattr(client, "repo", "") or cfg.github_repo or cfg.project_slug).strip()
    issues = fetch_issues_fn(url, token, ws_id)
    has_projects = bool(getattr(cfg, "multica_projects", None))
    remote_projects: Any = []
    if has_projects:
        try:
            raw_proj = request_fn(url, token, ws_id, "GET", "/api/projects")
            remote_projects = raw_proj.get("projects", []) if isinstance(raw_proj, dict) else (raw_proj if isinstance(raw_proj, list) else [])
        except Exception:
            remote_projects = []
    fix_re = _build_fix_detail_re(cfg.fix_marker_prefix)
    url_re = _build_pr_url_re(repo)
    pr_cache: dict[int, dict[str, Any]] = {}
    checked = 0
    updated: list[dict[str, str]] = []
    now_iso = (now or dt.datetime.now(dt.timezone.utc)).strftime("%Y-%m-%d %H:%M UTC")

    def _emit_warn(msg: str) -> None:
        if warn_fn is not None:
            warn_fn(msg)

    def _apply_update(
        it: dict[str, Any], pr_label: str, cur: str, target: str, summary: str,
        project_id: str | None = None, *, t3_context: Mapping[str, Any] | None = None,
    ) -> None:
        new_desc = _upsert_sync_block(str(it.get("description") or ""), summary)
        if t3_context:
            new_desc = upsert_t3_context_anchor(new_desc, t3_context)
        if not dry_run:
            body: dict[str, Any] = {"title": it.get("title"), "description": new_desc, "status": target}
            if project_id and not it.get("project_id"):
                body["project_id"] = project_id
            request_fn(url, token, ws_id, "PUT", f"/api/issues/{it['id']}", body)
            it["description"] = new_desc
        row = {"identifier": str(it.get("identifier") or ""), "pr": pr_label, "from": cur, "to": target}
        if project_id and not it.get("project_id"):
            row["project_id"] = project_id
        updated.append(row)

    # Pre-index active fix sub-cards per PR so superseded rounds can be cancelled cleanly.
    latest_fix_by_pr: dict[int, tuple[tuple[str, int], str]] = {}
    mirrored_prs: set[int] = set()
    pr_mirror_cards: dict[int, dict[str, Any]] = {}
    wip_candidates: list[tuple[dict[str, Any], str]] = []
    pr_cards: list[tuple[dict[str, Any], int, bool, str]] = []

    for it in issues:
        cur = str(it.get("status") or "").lower()
        if cur in ("done", "cancelled"):
            continue
        desc = str(it.get("description") or "")
        m_pr = GH_PR_MARKER_RE.search(desc)
        m_fix = fix_re.search(desc)
        if m_pr and m_pr.group(1).lower() == repo.lower():
            pr_num = int(m_pr.group(2))
            mirrored_prs.add(pr_num)
            pr_mirror_cards.setdefault(pr_num, it)
            pr_cards.append((it, pr_num, False, ""))
        elif m_fix and m_fix.group(1).lower() == repo.lower():
            pr_num = int(m_fix.group(2))
            sha8 = (m_fix.group(3) or "").lower()
            key = _parse_created_key(it, desc)
            prev = latest_fix_by_pr.get(pr_num)
            if prev is None or key >= prev[0]:
                latest_fix_by_pr[pr_num] = (key, str(it.get("id") or ""))
            pr_cards.append((it, pr_num, True, sha8))
        else:
            m_url = url_re.search(desc)
            if m_url:
                pr_num = int(m_url.group(1))
                mirrored_prs.add(pr_num)
                pr_mirror_cards.setdefault(pr_num, it)
                pr_cards.append((it, pr_num, False, ""))
            else:
                m_br = BRANCH_MIRROR_RE.search(desc)
                title = str(it.get("title") or "")
                if m_br and (LOCAL_WORKTREE_MARKER in desc or title.startswith("[WIP]")):
                    wip_candidates.append((it, m_br.group(1)))

    for it, pr_num, is_fix, marker_sha8 in pr_cards:
        cur = str(it.get("status") or "").lower()
        checked += 1
        if pr_num not in pr_cache:
            try:
                pr_cache[pr_num] = client.get_pull_request(pr_num)
            except Exception as exc:
                _emit_warn(f"[radar-reconcile] WARN: {repo}#{pr_num} fetch failed ({type(exc).__name__})")
                continue
        pr = pr_cache[pr_num]
        merged_at = pr.get("merged_at")
        state = str(pr.get("state") or "").lower()
        is_draft = bool(pr.get("draft"))
        head_obj = pr.get("head") if isinstance(pr.get("head"), Mapping) else {}
        head_sha = str(head_obj.get("sha") or "")
        head_sha8 = head_sha[:8].lower()
        has_labels, labels_low = _extract_pr_labels(pr)
        target = ""
        note = ""
        if merged_at:
            target = "done"
            note = f"GitHub PR `#{pr_num}` 实时状态 `{state}/merged` -> `done`"
        elif state == "closed":
            target = "cancelled"
            note = f"GitHub PR `#{pr_num}` 实时状态 `closed` -> `cancelled`"
        elif state == "open" and is_fix:
            latest_id = (latest_fix_by_pr.get(pr_num) or (("", 0), ""))[1]
            if latest_id and str(it.get("id") or "") != latest_id:
                target = "cancelled"
                note = f"PR `#{pr_num}` 已有更新轮次修复卡，旧卡收敛为 `cancelled`"
            elif marker_sha8 and head_sha8 and not head_sha8.startswith(marker_sha8[:7]):
                target = "done"
                note = f"PR `#{pr_num}` HEAD 已推进（`{marker_sha8}` -> `{head_sha8}`），修复子卡收敛为 `done`"
            elif has_labels and "ai:fix-failed" in labels_low:
                target = "blocked"
                note = f"PR `#{pr_num}` 标记 `ai:fix-failed`，修复子卡置为 `blocked`"
            elif has_labels and not (labels_low & FIX_ACTIVE_LABELS) and cur in ("in_progress", "todo"):
                target = "cancelled"
                note = f"PR `#{pr_num}` 修复标签已释放，旧修复卡收敛为 `cancelled`"
        elif state == "open" and not is_fix:
            if is_draft and cur == "in_review":
                target = "in_progress"
                note = f"GitHub PR `#{pr_num}` 为 Draft -> `in_progress`"
            elif (not is_draft) and cur == "in_progress":
                target = "in_review"
                note = f"GitHub PR `#{pr_num}` 已转为 Ready -> `in_review`"
            elif cur == "blocked" and head_sha and hasattr(client, "get_commit_check_status"):
                try:
                    pipe = client.get_commit_check_status(head_sha)
                    if isinstance(pipe, Mapping) and str(pipe.get("status") or "").lower() == "success":
                        target = "in_progress" if is_draft else "in_review"
                        note = f"GitHub PR `#{pr_num}` HEAD `{head_sha8}` CI 已恢复绿灯 -> `{target}`"
                except Exception:
                    pass
        resolved_pid: str | None = None
        if has_projects and not is_fix and not it.get("project_id"):
            resolved_pid = resolve_multica_project_id(cfg, labels=sorted(labels_low), projects=remote_projects, allow_default=False)
            if not resolved_pid:
                raw_f = ()
                if hasattr(client, "list_pr_files"):
                    try:
                        raw_f = client.list_pr_files(pr_num)
                    except Exception:
                        raw_f = ()
                pr_files = [str(f) for f in raw_f] if isinstance(raw_f, (list, tuple)) else []
                resolved_pid = resolve_multica_project_id(cfg, labels=sorted(labels_low), paths=pr_files, projects=remote_projects)
        merged_ctx: dict[str, Any] | None = None
        card_ctx: dict[str, Any] | None = None
        if not is_fix:
            card_ctx = parse_t3_context_anchor(str(it.get("description") or ""))
            pr_ctx = parse_t3_context_anchor(str(pr.get("body") or ""))
            merged_ctx = merge_t3_context_anchors(card_ctx, pr_ctx, branch=str(head_obj.get("ref") or ""), pr=pr_num)
        if target and target != cur:
            _apply_update(it, str(pr_num), cur, target, f"- **看板对账同步**（`{now_iso}`）：{note}", project_id=resolved_pid, t3_context=merged_ctx)
        elif not is_fix and state == "open" and merged_ctx and merged_ctx != card_ctx:
            _apply_update(it, str(pr_num), cur, cur, f"- **T3 上下文锚点同步**（`{now_iso}`）：合并 PR `#{pr_num}` 上下文锚点", project_id=resolved_pid, t3_context=merged_ctx)
        elif resolved_pid:
            if not dry_run:
                request_fn(url, token, ws_id, "PUT", f"/api/issues/{it['id']}", {"title": it.get("title"), "description": it.get("description"), "status": cur, "project_id": resolved_pid})
            updated.append({"identifier": str(it.get("identifier") or ""), "pr": str(pr_num), "project_id": resolved_pid, "action": "backfilled_project_id"})

    if wip_candidates and hasattr(client, "list_pull_requests"):
        try:
            all_prs = client.list_pull_requests(state="all", max_pages=2, sort="updated", direction="desc")
        except Exception:
            all_prs = []
        if isinstance(all_prs, list):
            by_branch: dict[str, list[dict[str, Any]]] = {}
            for pr in all_prs:
                if not isinstance(pr, dict):
                    continue
                ref = str(((pr.get("head") or {}).get("ref")) or "").strip()
                if ref:
                    by_branch.setdefault(ref, []).append(pr)
            for it, br in wip_candidates:
                cur = str(it.get("status") or "").lower()
                matches = by_branch.get(br) or []
                if not matches:
                    continue
                checked += 1
                merged_pr = next((p for p in matches if p.get("merged_at")), None)
                open_pr = next((p for p in matches if str(p.get("state") or "").lower() == "open"), None)
                if merged_pr is not None:
                    pnum = str(merged_pr.get("number") or "?")
                    _apply_update(
                        it, pnum, cur, "done",
                        f"- **看板对账同步**（`{now_iso}`）：分支 `{br}` 对应 PR `#{pnum}` 已合并 -> `done`",
                    )
                elif open_pr is not None:
                    pnum_i = open_pr.get("number")
                    if isinstance(pnum_i, int) and pnum_i in mirrored_prs:
                        wip_ctx = parse_t3_context_anchor(str(it.get("description") or ""))
                        pr_card = pr_mirror_cards.get(pnum_i)
                        if wip_ctx and pr_card is not None:
                            pc_ctx = parse_t3_context_anchor(str(pr_card.get("description") or ""))
                            m_ctx = merge_t3_context_anchors(pc_ctx, wip_ctx, branch=br, pr=pnum_i)
                            if m_ctx and m_ctx != pc_ctx:
                                _apply_update(pr_card, str(pnum_i), str(pr_card.get("status") or "").lower(), str(pr_card.get("status") or "").lower(), f"- **T3 上下文锚点继承**（`{now_iso}`）：自 `[WIP]` 分支 `{br}` 继承锚点", t3_context=m_ctx)
                        _apply_update(
                            it, str(pnum_i), cur, "cancelled",
                            f"- **看板对账同步**（`{now_iso}`）：分支 `{br}` 已有 `[PR #{pnum_i}]` 镜像卡，旧 `[WIP]` 卡收敛为 `cancelled`",
                        )

    return {"ok": True, "repo": repo, "dry_run": dry_run, "checked": checked, "updated": updated}
