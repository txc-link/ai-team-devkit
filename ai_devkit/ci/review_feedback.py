"""KPI #3 AI Review signal-to-noise & false-positive feedback collector (GitLab & GitHub)."""
from __future__ import annotations

from collections import Counter
import datetime as dt
import re
from typing import Any, Callable

INLINE_MARKER_RE = re.compile(r"<!--\s*ai-devkit-inline:([^:>]+):(\d+)\s*-->")
FP_RE = re.compile(r"<!--\s*ai-devkit-verdict:fp\s*-->|核查结论[：:]\s*确认误报|确认误报|false\s+positive", re.I)
TP_RE = re.compile(r"<!--\s*ai-devkit-verdict:tp\s*-->|核查结论[：:]\s*确认真缺陷|确认真缺陷|部分采纳|已在提交|已修复", re.I)
ADOPTION_TARGET_PCT = 70.0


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
    later_shas = [
        str(c.get("id") or "")
        for c in commits
        if c.get("id") and (_parse_iso(c.get("committed_date") or c.get("created_at")) or note_dt) > note_dt
    ]
    if not later_shas:
        return False
    if commit_files_fn is None:
        return True
    return any(file_path in commit_files_fn(sha) for sha in later_shas[:8])


def _finalize(tp: int, fp: int, pending: int, fp_by_file: Counter[str]) -> dict[str, Any]:
    decided = tp + fp
    rate = round((tp / decided) * 100.0, 1) if decided > 0 else None
    return {
        "total_inline_p1": tp + fp + pending,
        "tp": tp,
        "fp": fp,
        "pending": pending,
        "decided": decided,
        "adoption_rate_pct": rate,
        "target_pct": ADOPTION_TARGET_PCT,
        "below_target": bool(rate is not None and rate < ADOPTION_TARGET_PCT),
        "fp_hotspots": [{"file": f, "fp_count": c} for f, c in fp_by_file.most_common(3)],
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


def collect_ai_review_feedback_github(
    client: Any,
    recent_prs: list[dict[str, Any]],
    *,
    max_prs: int = 25,
) -> dict[str, Any]:
    tp = fp = pending = 0
    fp_by_file: Counter[str] = Counter()
    for pr in recent_prs[:max_prs]:
        num = pr.get("number")
        if not num:
            continue
        threads = client.list_review_threads(num)
        mr_merged = bool(pr.get("merged_at"))
        for th in threads:
            nodes = [c for c in ((th.get("comments") or {}).get("nodes") or []) if isinstance(c, dict)]
            if not nodes or not INLINE_MARKER_RE.search(str(nodes[0].get("body") or "")):
                continue
            adapted = {
                "notes": [
                    {"body": n.get("body", ""), "resolved": bool(th.get("isResolved")), "created_at": n.get("createdAt", ""), "system": False}
                    for n in nodes
                ]
            }
            item = classify_inline_thread(adapted, mr_merged=mr_merged, changed_after_note=None)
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
