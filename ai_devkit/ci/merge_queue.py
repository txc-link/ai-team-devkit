"""GitLab CE Tiered Serial Fast-Forward Merge Queue Worker (`ai-devkit ci merge-queue`).

Enforces strict three-tier human-in-the-loop safety:
  - Tier-1 (docs/tests/.agents/non-runtime): optional zero-touch auto-enqueue (`--auto-tier1`)
    once non-Draft, CI green, zero unresolved threads, and AI Review reports 0 P1.
  - Tier-2 (business/runtime code): requires explicit `mq:ready` label OR 👍 (`upvotes >= 1`).
  - Tier-3 (one-way doors: migrations, auth/OIDC/session, CI, gates): NEVER auto-merged unattended;
    requires explicit `tier3:approved` architect sign-off label plus `mq:ready` (or 👍).
"""
from __future__ import annotations

import json
import re
import time
from typing import Any, Mapping
import urllib.parse
import urllib.request

from ..config import DevKitConfig

TIER_RANK = {"Tier-1": 1, "Tier-2": 2, "Tier-3": 3}


def classify_mr_tier(cfg: DevKitConfig, mr: dict[str, Any], changed_files: list[str] | None = None) -> str:
    file_tier = "Tier-1"
    for rel in changed_files or []:
        low = rel.lower()
        if any(pat.lower() in low for pat in cfg.tier3_patterns):
            file_tier = "Tier-3"
            break
        if any(rel.startswith(pref) for pref in cfg.tier2_prefixes) and not rel.endswith(".md"):
            file_tier = "Tier-2"

    desc = str(mr.get("description") or "").lower()
    labels = [str(x).lower() for x in (mr.get("labels") or [])]
    declared = "Tier-1"
    if "tier-3" in desc or "tier-3" in labels:
        declared = "Tier-3"
    elif "tier-2" in desc or "tier-2" in labels:
        declared = "Tier-2"
    return file_tier if TIER_RANK[file_tier] >= TIER_RANK[declared] else declared


def parse_ai_review_p1_count(cfg: DevKitConfig, notes: list[dict[str, Any]]) -> int | None:
    for note in reversed(notes):
        body = str(note.get("body") or "")
        if cfg.review_marker not in body:
            continue
        if "status: `completed`" not in body:
            return None
        m = re.search(r"\*\*P1 Blockers\*\*\s*\|\s*\*\*(\d+)\*\*", body)
        if m:
            return int(m.group(1))
        if "Zero P1 blockers reported" in body:
            return 0
    return None


def evaluate_mr_candidate(
    cfg: DevKitConfig,
    mr: dict[str, Any],
    *,
    changed_files: list[str] | None = None,
    ai_p1_count: int | None = None,
    require_ai_zero_p1: bool = False,
    auto_tier1: bool = False,
    accept_upvotes: bool = True,
) -> tuple[str, str]:
    """Return `(decision, reason)` where decision in `{merge, rebase, wait_ci, dequeue, skip}`."""
    if mr.get("draft") or mr.get("work_in_progress"):
        return "dequeue", "MR is still Draft"

    labels = [str(x).lower() for x in (mr.get("labels") or [])]
    upvotes = int(mr.get("upvotes") or 0)
    tier = classify_mr_tier(cfg, mr, changed_files)
    enrolled = ("mq:ready" in labels) or (accept_upvotes and upvotes >= 1)

    if tier == "Tier-1":
        if not enrolled and not auto_tier1:
            return "skip", "Tier-1 MR not enrolled (enable --auto-tier1 or add mq:ready)"
    elif tier == "Tier-2":
        if not enrolled:
            return "skip", "Tier-2 MR requires mq:ready label or >=1 upvote"
    else:
        if "tier3:approved" not in labels:
            return "dequeue" if enrolled else "skip", "Tier-3 MR requires explicit `tier3:approved` architect sign-off"
        if not enrolled:
            return "skip", "Tier-3 MR has tier3:approved but awaits mq:ready or upvote"

    if mr.get("blocking_discussions_resolved") is False:
        return "dequeue", "MR has unresolved review/P1 discussion threads"
    if mr.get("has_conflicts"):
        return "dequeue", "MR has merge conflicts with target branch"
    if mr.get("rebase_in_progress"):
        return "wait_ci", "rebase is in progress"

    pipe = mr.get("head_pipeline") or {}
    st = str(pipe.get("status") or "")
    if st in ("failed", "canceled"):
        return "dequeue", f"head pipeline is {st}"
    if st in ("running", "pending", "created", "preparing"):
        return "wait_ci", f"waiting for pipeline #{pipe.get('id')} ({st})"
    if st != "success":
        return "wait_ci", f"head pipeline status is {st or 'missing'}"

    if require_ai_zero_p1 or tier == "Tier-1":
        if ai_p1_count is None:
            return "wait_ci", "waiting for completed AI review before auto-merge"
        if ai_p1_count > 0:
            return "dequeue", f"AI review reported {ai_p1_count} P1 blocker(s)"

    if int(mr.get("diverged_commits_count") or 0) > 0:
        return "rebase", f"MR is behind target branch by {mr['diverged_commits_count']} commit(s)"

    return "merge", f"{tier} ready for serial fast-forward merge"


def run_merge_queue_once(
    cfg: DevKitConfig,
    *,
    auto_tier1: bool = False,
    accept_upvotes: bool = True,
    dry_run: bool = True,
    env: Mapping[str, str] | None = None,
) -> list[dict[str, Any]]:
    api, proj, tok = cfg.resolve_gitlab_auth(env)
    if not (api and proj and tok):
        return [{"skipped": True, "reason": "GITLAB_API_URL / PROJECT_ID / TOKEN not configured"}]
    headers = {"PRIVATE-TOKEN": tok, "Content-Type": "application/json"}

    def _req(method: str, path: str, body: dict[str, Any] | None = None) -> Any:
        r = urllib.request.Request(
            f"{api}/{path.lstrip('/')}",
            data=json.dumps(body).encode("utf-8") if body is not None else None,
            method=method,
            headers=headers,
        )
        with urllib.request.urlopen(r, timeout=20) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw.strip() else {}

    q = urllib.parse.urlencode({"state": "opened", "target_branch": cfg.default_branch, "order_by": "created_at", "sort": "asc"})
    mrs = _req("GET", f"projects/{proj}/merge_requests?{q}")
    actions: list[dict[str, Any]] = []
    for item in mrs if isinstance(mrs, list) else []:
        iid = int(item["iid"])
        detail = _req("GET", f"projects/{proj}/merge_requests/{iid}?include_diverged_commits_count=true")
        changes = _req("GET", f"projects/{proj}/merge_requests/{iid}/changes")
        files = [c.get("new_path") or c.get("old_path") for c in (changes.get("changes") or []) if isinstance(c, dict)]
        notes = _req("GET", f"projects/{proj}/merge_requests/{iid}/notes?per_page=100")
        p1 = parse_ai_review_p1_count(cfg, notes if isinstance(notes, list) else [])
        decision, reason = evaluate_mr_candidate(
            cfg,
            detail,
            changed_files=[str(f) for f in files if f],
            ai_p1_count=p1,
            auto_tier1=auto_tier1,
            accept_upvotes=accept_upvotes,
        )
        rec = {"mr_iid": iid, "decision": decision, "reason": reason, "dry_run": dry_run}
        if not dry_run:
            if decision == "rebase":
                _req("PUT", f"projects/{proj}/merge_requests/{iid}/rebase")
            elif decision == "merge":
                _req("PUT", f"projects/{proj}/merge_requests/{iid}/merge", {"should_remove_source_branch": True})
        actions.append(rec)
        if decision in ("merge", "rebase", "wait_ci"):
            break  # Strict serial queue: process head candidate first
    return actions


def watch_merge_queue(
    cfg: DevKitConfig,
    *,
    poll_seconds: int = 30,
    auto_tier1: bool = False,
    accept_upvotes: bool = True,
    dry_run: bool = False,
) -> None:
    while True:
        run_merge_queue_once(cfg, auto_tier1=auto_tier1, accept_upvotes=accept_upvotes, dry_run=dry_run)
        time.sleep(max(5, poll_seconds))
