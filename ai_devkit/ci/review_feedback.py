"""KPI #3 AI Review signal-to-noise & false-positive feedback collector (GitLab & GitHub)."""
from __future__ import annotations

from collections import Counter
import datetime as dt
import re
from typing import Any, Callable

INLINE_MARKER_RE = re.compile(r"<!--\s*(?:ai-devkit-inline|[a-z0-9_-]+-ai-inline):([^:>]+):(\d+)\s*-->")
FP_RE = re.compile(
    r"<!--\s*(?:ai-devkit|[a-z0-9_-]+)-verdict:fp\s*-->|核查结论[：:]\s*确认误报|确认误报|false\s+positive",
    re.I,
)
TP_RE = re.compile(
    r"<!--\s*(?:ai-devkit|[a-z0-9_-]+)-verdict:tp\s*-->|核查结论[：:]\s*确认真缺陷|确认真缺陷|部分采纳|已在提交|已修复",
    re.I,
)
ADOPTION_TARGET_PCT = 70.0
FPR_REDLINE_PCT = 15.0

GITHUB_THREADS_GRAPHQL = (
    "query($owner:String!,$name:String!,$num:Int!){"
    "repository(owner:$owner,name:$name){pullRequest(number:$num){"
    "reviewThreads(first:100){nodes{id isResolved path line "
    "comments(first:20){nodes{databaseId body createdAt author{login} "
    "reactions(first:20){nodes{content user{login}}}}}}}}}}"
)


def _parse_iso(ts: str | None) -> dt.datetime | None:
    if not ts:
        return None
    try:
        return dt.datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except ValueError:
        return None


def classify_inline_thread(
    discussion: dict[str, Any],
    *,
    mr_merged: bool = False,
    changed_after_note: bool | None = None,
    awards: list[dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """Classify one inline review thread originating from `ai-devkit-inline`."""
    notes = [n for n in (discussion.get("notes") or []) if isinstance(n, dict) and not n.get("system")]
    if not notes:
        return None
    n0 = notes[0]
    match = INLINE_MARKER_RE.search(str(n0.get("body") or ""))
    if not match:
        return None
    file_path = match.group(1).strip()
    line_num = int(match.group(2))
    resolved = bool(n0.get("resolved"))
    reply_blob = "\n".join(str(r.get("body") or "") for r in notes[1:])

    verdict = "pending"
    reason = "unresolved"
    if FP_RE.search(reply_blob):
        verdict, reason = "fp", "explicit_fp_reply"
    elif TP_RE.search(reply_blob):
        verdict, reason = "tp", "explicit_tp_reply"
    else:
        award_names = {str(a.get("name") or "").lower() for a in (awards or []) if isinstance(a, dict)}
        if "thumbsdown" in award_names or "-1" in award_names:
            verdict, reason = "fp", "thumbsdown_award"
        elif "thumbsup" in award_names or "+1" in award_names:
            verdict, reason = "tp", "thumbsup_award"
        elif resolved:
            if changed_after_note is True:
                verdict, reason = "tp", "file_modified_after_note"
            elif mr_merged and notes[1:] and changed_after_note is False:
                verdict, reason = "fp", "resolved_without_code_change"
            elif mr_merged and changed_after_note is None:
                verdict, reason = "tp", "resolved_on_merged_mr"

    return {
        "file": file_path,
        "line": line_num,
        "resolved": resolved,
        "created_at": str(n0.get("created_at") or ""),
        "verdict": verdict,
        "reason": reason,
    }


def _file_changed_after(
    commits: list[dict[str, Any]],
    note_created_at: str,
    file_path: str,
    commit_files_fn: Callable[[str], set[str]] | None = None,
) -> bool | None:
    note_dt = _parse_iso(note_created_at)
    if not note_dt or not commits:
        return None
    later_shas: list[str] = []
    for c in commits:
        sha = str(c.get("id") or c.get("sha") or "")
        gh_c = c.get("commit") if isinstance(c.get("commit"), dict) else {}
        ts_raw = (
            c.get("committed_date")
            or c.get("created_at")
            or (gh_c.get("committer") or {}).get("date")
            or (gh_c.get("author") or {}).get("date")
        )
        if sha and (_parse_iso(ts_raw) or note_dt) > note_dt:
            later_shas.append(sha)
    if not later_shas:
        return False
    if commit_files_fn is None:
        return True
    return any(file_path in commit_files_fn(sha) for sha in later_shas[:8])


def _finalize(
    tp: int,
    fp: int,
    pending: int,
    fp_by_file: Counter[str],
    *,
    items: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    decided = tp + fp
    rate = round((tp / decided) * 100.0, 1) if decided > 0 else None
    fpr = round((fp / decided) * 100.0, 1) if decided > 0 else None
    return {
        "total_inline_p1": tp + fp + pending,
        "tp": tp,
        "fp": fp,
        "pending": pending,
        "decided": decided,
        "adoption_rate_pct": rate,
        "fpr_pct": fpr,
        "fpr_redline_pct": FPR_REDLINE_PCT,
        "fpr_alert": bool(fpr is not None and fpr > FPR_REDLINE_PCT),
        "target_pct": ADOPTION_TARGET_PCT,
        "below_target": bool(rate is not None and rate < ADOPTION_TARGET_PCT),
        "fp_hotspots": [{"file": f, "fp_count": c} for f, c in fp_by_file.most_common(3)],
        "items": items or [],
    }


def collect_ai_review_feedback(
    gitlab_get: Callable[[str], Any],
    project_id: str,
    recent_mrs: list[dict[str, Any]],
    *,
    max_mrs: int = 25,
) -> dict[str, Any]:
    tp = fp = pending = 0
    fp_by_file: Counter[str] = Counter()
    commit_diff_cache: dict[str, set[str]] = {}

    def _commit_files(sha: str) -> set[str]:
        if sha not in commit_diff_cache:
            try:
                diffs = gitlab_get(f"projects/{project_id}/repository/commits/{sha}/diff") or []
            except Exception:
                diffs = []
            commit_diff_cache[sha] = {
                str(d.get("new_path") or d.get("old_path") or "")
                for d in (diffs if isinstance(diffs, list) else [])
                if isinstance(d, dict)
            }
        return commit_diff_cache[sha]

    for mr in recent_mrs[:max_mrs]:
        iid = mr.get("iid")
        if not iid:
            continue
        try:
            discs = gitlab_get(f"projects/{project_id}/merge_requests/{iid}/discussions?per_page=100") or []
        except Exception:
            continue
        inline_discs = [
            d for d in (discs if isinstance(discs, list) else [])
            if isinstance(d, dict) and d.get("notes") and INLINE_MARKER_RE.search(str((d["notes"][0] or {}).get("body") or ""))
        ]
        if not inline_discs:
            continue
        mr_merged = str(mr.get("state") or "") == "merged"
        try:
            commits = gitlab_get(f"projects/{project_id}/merge_requests/{iid}/commits?per_page=50") or []
        except Exception:
            commits = []
        for disc in inline_discs:
            n0 = disc["notes"][0]
            match = INLINE_MARKER_RE.search(str(n0.get("body") or ""))
            fpath = match.group(1).strip() if match else ""
            changed_after = _file_changed_after(
                commits if isinstance(commits, list) else [],
                str(n0.get("created_at") or ""),
                fpath,
                commit_files_fn=_commit_files if commits else None,
            )
            item = classify_inline_thread(disc, mr_merged=mr_merged, changed_after_note=changed_after)
            if not item:
                continue
            if item["verdict"] == "tp":
                tp += 1
            elif item["verdict"] == "fp":
                fp += 1
                fp_by_file[item["file"]] += 1
            else:
                pending += 1
    return _finalize(tp, fp, pending, fp_by_file)


def _fetch_github_threads_with_reactions(client: Any, number: int | str) -> list[dict[str, Any]]:
    repo = str(getattr(client, "repo", "") or "")
    if "/" in repo and hasattr(client, "graphql"):
        owner, name = repo.split("/", 1)
        try:
            res = client.graphql(GITHUB_THREADS_GRAPHQL, {"owner": owner, "name": name, "num": int(number)})
            nodes = (
                (((res.get("data") or {}).get("repository") or {}).get("pullRequest") or {})
                .get("reviewThreads", {})
                .get("nodes")
            )
            if isinstance(nodes, list):
                return [n for n in nodes if isinstance(n, dict)]
        except Exception:
            pass
    return client.list_review_threads(number)


def _reactions_to_awards(root_comment: dict[str, Any]) -> list[dict[str, Any]]:
    nodes = ((root_comment.get("reactions") or {}).get("nodes") or []) if isinstance(root_comment.get("reactions"), dict) else []
    awards: list[dict[str, Any]] = []
    for rx in nodes:
        if not isinstance(rx, dict):
            continue
        content = str(rx.get("content") or "").upper()
        if content in ("THUMBS_UP", "+1"):
            awards.append({"name": "+1"})
        elif content in ("THUMBS_DOWN", "-1"):
            awards.append({"name": "-1"})
    return awards


def collect_ai_review_feedback_github(
    client: Any,
    recent_prs: list[dict[str, Any]],
    *,
    max_prs: int = 25,
) -> dict[str, Any]:
    tp = fp = pending = 0
    fp_by_file: Counter[str] = Counter()
    items: list[dict[str, Any]] = []
    commit_files_cache: dict[str, set[str]] = {}
    repo = str(getattr(client, "repo", "") or "")

    def _gh_commit_files(sha: str) -> set[str]:
        if sha not in commit_files_cache:
            try:
                data = client.req("GET", f"repos/{repo}/commits/{sha}")
                files = data.get("files") if isinstance(data, dict) else []
            except Exception:
                files = []
            commit_files_cache[sha] = {
                str(f.get("filename") or "") for f in (files if isinstance(files, list) else []) if isinstance(f, dict)
            }
        return commit_files_cache[sha]

    for pr in recent_prs[:max_prs]:
        num = pr.get("number")
        if not num:
            continue
        threads = _fetch_github_threads_with_reactions(client, num)
        inline_threads = [
            (th, [c for c in ((th.get("comments") or {}).get("nodes") or []) if isinstance(c, dict)])
            for th in threads
        ]
        inline_threads = [
            (th, nodes) for th, nodes in inline_threads
            if nodes and INLINE_MARKER_RE.search(str(nodes[0].get("body") or ""))
        ]
        if not inline_threads:
            continue
        mr_merged = bool(pr.get("merged_at"))
        pr_sha = str(((pr.get("head") or {}).get("sha")) or "")
        commits: list[dict[str, Any]] = []
        if repo and hasattr(client, "req_paginated"):
            try:
                commits = client.req_paginated(f"repos/{repo}/pulls/{num}/commits", max_pages=3)
            except Exception:
                commits = []
        for th, nodes in inline_threads:
            m = INLINE_MARKER_RE.search(str(nodes[0].get("body") or ""))
            fpath = m.group(1).strip() if m else ""
            changed_after = _file_changed_after(
                commits,
                str(nodes[0].get("createdAt") or ""),
                fpath,
                commit_files_fn=_gh_commit_files if commits and hasattr(client, "req") else None,
            )
            adapted = {
                "notes": [
                    {"body": n.get("body", ""), "resolved": bool(th.get("isResolved")), "created_at": n.get("createdAt", ""), "system": False}
                    for n in nodes
                ]
            }
            item = classify_inline_thread(
                adapted, mr_merged=mr_merged, changed_after_note=changed_after, awards=_reactions_to_awards(nodes[0])
            )
            if not item:
                continue
            item.update({"pr_number": int(num), "commit_sha": pr_sha})
            items.append(item)
            if item["verdict"] == "tp":
                tp += 1
            elif item["verdict"] == "fp":
                fp += 1
                fp_by_file[item["file"]] += 1
            else:
                pending += 1
    return _finalize(tp, fp, pending, fp_by_file, items=items)
