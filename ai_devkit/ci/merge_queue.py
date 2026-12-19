"""Hardened Tiered Serial Fast-Forward Merge Queue Worker (`ai-devkit ci merge-queue`).

Supports both GitLab CE and GitHub (via `github_merge_queue.py`) with strict three-tier
human-in-the-loop safety and non-bot role-based SoD verification.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import time
from typing import Any, Mapping
import urllib.error
import urllib.parse
import urllib.request

from ..config import DevKitConfig
from ..forge.gitlab import gitlab_download_artifact_json, gitlab_get_paginated
from ..tier_policy import classify_mr_tier as _classify_mr_tier_ssot
from ..tier_policy import explain_mr_tier
from .health_radar import RadarState, notify_skipped_upvote, run_health_radar_tick

BOT_USERNAME_RE = re.compile(r"^(?:project|group)_\d+_bot_", re.I)


def is_bot_user(user: dict[str, Any] | None) -> bool:
    if not isinstance(user, dict):
        return False
    if user.get("bot") is True:
        return True
    return bool(BOT_USERNAME_RE.match(str(user.get("username") or "").strip()))


def env_truthy(name: str, default: bool = True) -> bool:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


class GitLabMergeQueueClient:
    def __init__(self, api_url: str, token: str):
        self.api_url = api_url.rstrip("/")
        self.token = token

    def req(self, method: str, path: str, body: dict[str, Any] | None = None) -> Any:
        if self.token:
            data = json.dumps(body).encode("utf-8") if body is not None else None
            headers = {"PRIVATE-TOKEN": self.token, "Content-Type": "application/json"}
            req = urllib.request.Request(f"{self.api_url}/{path.lstrip('/')}", data=data, method=method, headers=headers)
            with urllib.request.urlopen(req, timeout=20) as resp:
                raw = resp.read().decode("utf-8")
                return json.loads(raw) if raw.strip() else {}
        cmd = ["glab", "api", "-X", method, path.lstrip("/")]
        if body:
            for k, v in body.items():
                cmd += ["-f", f"{k}={v}"]
        proc = subprocess.run(cmd, capture_output=True, text=True, check=True)
        return json.loads(proc.stdout) if proc.stdout.strip() else {}


def classify_mr_tier(cfg: DevKitConfig, mr: dict[str, Any], changed_files: list[str] | None = None) -> str:
    """Classify Risk Tier using unified `tier_policy` SSOT driven by `DevKitConfig`."""
    return _classify_mr_tier_ssot(mr, changed_files, cfg)


def parse_ai_review_p1_count(
    cfg: DevKitConfig,
    notes: list[dict[str, Any]],
    *,
    trusted_author_ids: set[int] | None = None,
    expected_sha: str = "",
) -> int | None:
    """Parse completed P1 blocker count from the idempotent AI Review Cockpit note."""
    sha8 = expected_sha[:8].lower() if expected_sha else ""
    for note in reversed(notes):
        if not isinstance(note, dict):
            continue
        body = str(note.get("body") or "")
        if cfg.review_marker not in body:
            continue
        if trusted_author_ids is not None:
            author = note.get("author") or {}
            aid = author.get("id")
            if not isinstance(aid, int) or aid not in trusted_author_ids:
                continue
        if sha8 and sha8 not in body.lower():
            continue
        if "status: `completed`" not in body:
            return None
        match = re.search(r"\*\*P1 Blockers\*\*\s*\|\s*\*\*(\d+)\*\*", body)
        if match:
            return int(match.group(1))
        if "Zero P1 blockers reported" in body:
            return 0
    return None


def verify_human_upvote(
    awards: list[dict[str, Any]],
    *,
    mr_author_id: int | None,
    members: dict[int, dict[str, Any]],
    allow_maintainer_self: bool = True,
) -> tuple[bool, str]:
    """Verify at least one thumbsup/approval came from an authorized non-bot human member."""
    for item in awards if isinstance(awards, list) else []:
        if not isinstance(item, dict) or str(item.get("name") or "") != "thumbsup":
            continue
        user = item.get("user") or {}
        if is_bot_user(user):
            continue
        uid = user.get("id")
        if not isinstance(uid, int):
            continue
        member = members.get(uid)
        if not member or is_bot_user(member):
            continue
        level = int(member.get("access_level") or 0)
        if level < 30:
            continue
        if mr_author_id is not None and uid == mr_author_id:
            if level >= 40 and allow_maintainer_self:
                return True, str(member.get("username") or user.get("username") or uid)
            continue
        return True, str(member.get("username") or user.get("username") or uid)
    return False, ""


def verify_human_label_actor(
    label_events: list[dict[str, Any]],
    *,
    members: dict[int, dict[str, Any]],
    label_name: str,
    min_access_level: int = 30,
    mr_author_id: int | None = None,
    allow_maintainer_self: bool = True,
) -> tuple[bool, str]:
    """Verify `label_name` was last added by a non-bot human member satisfying role & SoD rules."""
    want = label_name.lower()
    active_actor: dict[str, Any] | None = None
    for ev in label_events if isinstance(label_events, list) else []:
        if not isinstance(ev, dict):
            continue
        lbl = ev.get("label")
        lbl_name = str((lbl or {}).get("name") or "") if isinstance(lbl, dict) else ""
        if lbl_name.lower() != want:
            continue
        action = str(ev.get("action") or "").lower()
        if action == "add":
            active_actor = ev.get("user") if isinstance(ev.get("user"), dict) else None
        elif action == "remove":
            active_actor = None
    if not active_actor or is_bot_user(active_actor):
        return False, ""
    uid = active_actor.get("id")
    if not isinstance(uid, int):
        return False, ""
    member = members.get(uid)
    if not member or is_bot_user(member):
        return False, ""
    level = int(member.get("access_level") or 0)
    if level < min_access_level:
        return False, ""
    if mr_author_id is not None and uid == mr_author_id:
        if not (level >= 40 and allow_maintainer_self):
            return False, ""
    return True, str(member.get("username") or active_actor.get("username") or uid)


def verify_tier3_label_actor(
    label_events: list[dict[str, Any]],
    *,
    members: dict[int, dict[str, Any]],
    label_name: str = "tier3:approved",
) -> tuple[bool, str]:
    """Verify `tier3:approved` was last applied by a human Maintainer/Owner (access_level >= 40)."""
    return verify_human_label_actor(
        label_events,
        members=members,
        label_name=label_name,
        min_access_level=40,
        mr_author_id=None,
        allow_maintainer_self=True,
    )


def evaluate_mr_candidate(
    cfg: DevKitConfig,
    mr: dict[str, Any],
    *,
    changed_files: list[str] | None = None,
    ai_p1_count: int | None = None,
    require_ai_zero_p1: bool = False,
    auto_tier1: bool = False,
    accept_upvotes: bool = True,
    tier3_approved_verified: bool | None = None,
    upvote_verified: bool | None = None,
    require_ff_rebase: bool | None = None,
) -> tuple[str, str]:
    """Return `(decision, reason)` where decision in `{merge, rebase, wait_ci, dequeue, skip}`."""
    if mr.get("draft") or mr.get("work_in_progress"):
        return "dequeue", "MR/PR is still marked Draft"
    if upvote_verified is False:
        return "dequeue", "👍 approval failed human/role SoD verification"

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
        if tier3_approved_verified is False:
            return "dequeue", "Tier-3 `tier3:approved` label was not applied by a human Maintainer/Owner"
        if "tier3:approved" not in labels:
            return "dequeue" if enrolled else "skip", "Tier-3 MR requires explicit `tier3:approved` architect sign-off"
        if not enrolled:
            return "skip", "Tier-3 MR has tier3:approved but awaits mq:ready or upvote"

    if mr.get("blocking_discussions_resolved") is False:
        return "dequeue", "MR/PR has unresolved review/AI P1 discussion threads"
    if mr.get("has_conflicts"):
        return "dequeue", "MR/PR has merge conflicts with target branch"
    if mr.get("rebase_in_progress"):
        return "wait_ci", "rebase is currently in progress"

    pipe = mr.get("head_pipeline") or {}
    st = str(pipe.get("status") or "")
    if st in ("failed", "canceled"):
        return "dequeue", f"head pipeline is {st} ({pipe.get('web_url', '')})"

    if (require_ai_zero_p1 or tier == "Tier-1") and ai_p1_count is not None and ai_p1_count > 0:
        return "dequeue", f"AI review reported {ai_p1_count} P1 blocker(s)"

    dms = str(mr.get("detailed_merge_status") or "").strip().lower()
    if dms in ("conflict", "discussions_not_resolved", "draft_status", "not_approved", "jira_association_missing"):
        return "dequeue", f"detailed_merge_status={dms}"

    ff_required = env_truthy("MQ_REQUIRE_FF_REBASE", default=True) if require_ff_rebase is None else bool(require_ff_rebase)
    diverged = int(mr.get("diverged_commits_count") or 0)
    if dms == "need_rebase" or (ff_required and diverged > 0):
        why = f"diverged by {diverged} commit(s)" if diverged > 0 else "detailed_merge_status=need_rebase"
        return "rebase", f"{why}; pre-emptive rebase required before FF merge"

    if st in ("running", "pending", "created", "preparing"):
        return "wait_ci", f"waiting for pipeline #{pipe.get('id')} ({st})"
    if st != "success":
        return "wait_ci", f"head pipeline status is {st or 'missing'}"

    if require_ai_zero_p1 or tier == "Tier-1":
        if ai_p1_count is None:
            return "wait_ci", "waiting for completed heterogeneous AI review before Tier-1 auto-merge"
        if ai_p1_count > 0:
            return "dequeue", f"AI review reported {ai_p1_count} P1 blocker(s)"

    if dms not in ("", "mergeable"):
        return "wait_ci", f"detailed_merge_status={dms}"
    return "merge", f"{tier} verified, rebased, and head pipeline #{pipe.get('id')} green"


def _detect_require_ff_rebase(client: GitLabMergeQueueClient, project_id: str) -> bool:
    raw_env = os.environ.get("MQ_REQUIRE_FF_REBASE")
    if raw_env is not None and raw_env.strip():
        return raw_env.strip().lower() in ("1", "true", "yes", "on")
    try:
        proj = client.req("GET", f"projects/{project_id}")
        if isinstance(proj, dict) and proj.get("merge_method"):
            return str(proj["merge_method"]).strip().lower() in ("ff", "rebase_merge")
    except Exception:
        pass
    return True


def _fetch_project_members(api_url: str, token: str, project_id: str) -> dict[int, dict[str, Any]]:
    members: dict[int, dict[str, Any]] = {}
    for m in gitlab_get_paginated(api_url, token, f"projects/{project_id}/members/all", max_pages=10):
        if isinstance(m.get("id"), int):
            members[m["id"]] = m
    return members


def _fetch_mr_changes(client: GitLabMergeQueueClient, project_id: str, mr_iid: int) -> list[str]:
    paths: list[str] = []
    seen: set[str] = set()
    try:
        for page in range(1, 15):
            batch = client.req("GET", f"projects/{project_id}/merge_requests/{mr_iid}/diffs?per_page=100&page={page}")
            if not isinstance(batch, list) or not batch:
                break
            for item in batch:
                if not isinstance(item, dict):
                    continue
                for key in ("new_path", "old_path"):
                    rel = str(item.get(key) or "")
                    if rel and rel not in seen:
                        seen.add(rel)
                        paths.append(rel)
            if len(batch) < 100:
                break
        if paths:
            return paths
    except Exception:
        pass
    ch = client.req("GET", f"projects/{project_id}/merge_requests/{mr_iid}/changes")
    return [str(c.get("new_path") or c.get("old_path") or "") for c in (ch.get("changes") or []) if isinstance(c, dict)]


def _fetch_mr_ai_p1(
    cfg: DevKitConfig,
    api_url: str,
    token: str,
    project_id: str,
    mr: dict[str, Any],
    members: dict[int, dict[str, Any]],
) -> int | None:
    mr_iid = int(mr["iid"])
    mr_sha = str(mr.get("sha") or "")
    pipe = mr.get("head_pipeline") or {}
    pipe_id = pipe.get("id")
    pipe_sha = str(pipe.get("sha") or "")
    if pipe_id and (not mr_sha or not pipe_sha or pipe_sha.startswith(mr_sha[:8])):
        jobs = gitlab_get_paginated(api_url, token, f"projects/{project_id}/pipelines/{pipe_id}/jobs", max_pages=3)
        review_jobs = [
            j for j in jobs
            if str(j.get("name") or "") in ("mr-ai-review", "heterogeneous-ai-review") and j.get("status") == "success"
        ]
        if review_jobs:
            latest = max(review_jobs, key=lambda j: int(j.get("id") or 0))
            for art_path in (cfg.review_artifact_path, "artifacts/mr-review.json", "artifacts/ai-review.json"):
                data = gitlab_download_artifact_json(api_url, token, project_id, latest["id"], art_path)
                if not data:
                    continue
                review_obj = data.get("review")
                art_sha = str(data.get("commit_sha") or "")
                sha_ok = (not mr_sha) or (bool(art_sha) and art_sha.startswith(mr_sha[:8])) or (bool(pipe_sha) and pipe_sha.startswith(mr_sha[:8]))
                if isinstance(review_obj, dict) and review_obj.get("status") == "completed" and sha_ok:
                    return int(data.get("p1_count", len(review_obj.get("p1_findings") or [])))

    trusted_ids = {uid for uid, m in members.items() if int(m.get("access_level") or 0) >= 40}
    extra_users = {u.strip().lower() for u in os.environ.get("MQ_TRUSTED_REVIEW_USERS", "").split(",") if u.strip()}
    if extra_users:
        trusted_ids.update(uid for uid, m in members.items() if str(m.get("username") or "").lower() in extra_users)
    notes = gitlab_get_paginated(api_url, token, f"projects/{project_id}/merge_requests/{mr_iid}/notes", max_pages=5)
    return parse_ai_review_p1_count(cfg, notes, trusted_author_ids=trusted_ids, expected_sha=mr_sha)


_DIFF_CACHE: dict[tuple[int, str], list[str]] = {}
_ACTION_ERRORS: dict[tuple[int, str, str], int] = {}


def _fetch_mr_changes_cached(client: GitLabMergeQueueClient, project_id: str, mr_iid: int, sha: str = "") -> list[str]:
    key = (int(mr_iid), str(sha or ""))
    if sha and key in _DIFF_CACHE:
        return _DIFF_CACHE[key]
    files = _fetch_mr_changes(client, project_id, mr_iid)
    if sha:
        if len(_DIFF_CACHE) > 256:
            _DIFF_CACHE.clear()
        _DIFF_CACHE[key] = files
    return files


def process_gitlab_queue(
    cfg: DevKitConfig,
    *,
    label: str = "mq:ready",
    auto_tier1: bool = False,
    accept_upvotes: bool = True,
    dry_run: bool = False,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    api, proj, tok = cfg.resolve_gitlab_auth(env)
    if not (api and proj and tok):
        return {"queue_length": 0, "action": "idle", "skipped": True, "reason": "GITLAB_API_URL / PROJECT_ID / TOKEN not configured"}
    client = GitLabMergeQueueClient(api, tok)
    members = _fetch_project_members(api, tok, proj)
    require_ff = _detect_require_ff_rebase(client, proj)
    allow_maint_self = env_truthy("MQ_ALLOW_MAINTAINER_SELF_APPROVE", default=True)
    open_mrs = gitlab_get_paginated(api, tok, f"projects/{proj}/merge_requests?state=opened&order_by=created_at&sort=asc", max_pages=5)
    if not open_mrs:
        return {"queue_length": 0, "action": "idle", "detail": "No open MRs"}

    enrolled: list[tuple[int, int, dict[str, Any], list[str], str]] = []
    for raw in open_mrs:
        lbs_low = [str(x).lower() for x in (raw.get("labels") or [])]
        has_label = label.lower() in lbs_low
        if not has_label and (raw.get("draft") or raw.get("work_in_progress")):
            continue
        has_upvote = accept_upvotes and int(raw.get("upvotes") or 0) >= 1
        if not (has_label or has_upvote or auto_tier1):
            continue
        iid = int(raw["iid"])
        files = _fetch_mr_changes_cached(client, proj, iid, str(raw.get("sha") or ""))
        tier, reasons = explain_mr_tier(raw, files, cfg)
        if has_label:
            enrolled.append((0, iid, raw, files, "label"))
        elif has_upvote and (tier in ("Tier-1", "Tier-2") or "tier3:approved" in lbs_low):
            enrolled.append((1, iid, raw, files, "upvote"))
        elif has_upvote:
            notify_skipped_upvote(
                client, proj, raw, tier=tier, tier_reasons=reasons,
                reason="命中 Tier-3 单向门规则，缺少架构师签字标签 `tier3:approved`", dry_run=dry_run,
            )
        elif auto_tier1 and tier == "Tier-1":
            enrolled.append((2, iid, raw, files, "auto_tier1"))

    if not enrolled:
        return {"queue_length": 0, "action": "idle", "detail": "No eligible MRs in merge queue"}
    enrolled.sort(key=lambda item: (item[0], item[1]))

    for _, iid, _, files, trigger in enrolled:
        mr = client.req(
            "GET",
            f"projects/{proj}/merge_requests/{iid}?include_diverged_commits_count=true&with_merge_status_recheck=true",
        )
        tier = classify_mr_tier(cfg, mr, files)
        author_id = (mr.get("author") or {}).get("id")
        events: list[dict[str, Any]] | None = None

        def _events() -> list[dict[str, Any]]:
            nonlocal events
            if events is None:
                events = gitlab_get_paginated(api, tok, f"projects/{proj}/merge_requests/{iid}/resource_label_events")
            return events

        up_ok: bool | None = None
        if trigger == "upvote":
            awards = gitlab_get_paginated(api, tok, f"projects/{proj}/merge_requests/{iid}/award_emoji")
            up_ok, _ = verify_human_upvote(awards, mr_author_id=author_id, members=members, allow_maintainer_self=allow_maint_self)
        elif trigger == "label" and tier in ("Tier-2", "Tier-3"):
            up_ok, _ = verify_human_label_actor(
                _events(), members=members, label_name=label, min_access_level=30,
                mr_author_id=author_id, allow_maintainer_self=allow_maint_self,
            )
        t3_ok = verify_tier3_label_actor(_events(), members=members)[0] if tier == "Tier-3" else None
        ai_p1 = _fetch_mr_ai_p1(cfg, api, tok, proj, mr, members) if trigger == "auto_tier1" else None
        decision, reason = evaluate_mr_candidate(
            cfg, mr, changed_files=files, ai_p1_count=ai_p1, require_ai_zero_p1=(trigger == "auto_tier1"),
            auto_tier1=auto_tier1, accept_upvotes=accept_upvotes, tier3_approved_verified=t3_ok,
            upvote_verified=up_ok, require_ff_rebase=require_ff,
        )
        if decision == "dequeue" and trigger != "label":
            if trigger == "upvote":
                _, t_reasons = explain_mr_tier(mr, files, cfg)
                notify_skipped_upvote(client, proj, mr, tier=tier, tier_reasons=t_reasons, reason=reason, dry_run=dry_run)
            continue
        res: dict[str, Any] = {
            "queue_length": len(enrolled), "head_mr_iid": iid, "title": mr.get("title"),
            "tier": tier, "trigger": trigger, "decision": decision, "reason": reason, "dry_run": dry_run,
        }
        if dry_run:
            return res
        if decision in ("rebase", "merge"):
            err_key = (iid, str(mr.get("sha") or "")[:8], decision)
            try:
                if decision == "rebase":
                    client.req("PUT", f"projects/{proj}/merge_requests/{iid}/rebase")
                    res["executed"] = "triggered_rebase"
                else:
                    client.req("PUT", f"projects/{proj}/merge_requests/{iid}/merge", {"sha": mr.get("sha"), "should_remove_source_branch": True})
                    res["executed"] = "merged_fast_forward"
                _ACTION_ERRORS.pop(err_key, None)
            except urllib.error.HTTPError as exc:
                err_body = exc.read().decode("utf-8", errors="replace")[:200]
                cnt = _ACTION_ERRORS.get(err_key, 0) + 1
                _ACTION_ERRORS[err_key] = cnt
                res["executed"] = f"http_error_{exc.code}"
                res["error"] = err_body
                if cnt >= 3 and trigger == "label":
                    rem = [lb for lb in (mr.get("labels") or []) if lb.lower() != label.lower()]
                    client.req("PUT", f"projects/{proj}/merge_requests/{iid}", {"labels": ",".join(rem)})
                    client.req("POST", f"projects/{proj}/merge_requests/{iid}/notes", {"body": f"[Merge Queue] 连续 {cnt} 次 `{decision}` 失败，已移出 `{label}`：{err_body}"})
                    res["executed"] = "dequeued_after_http_errors"
        elif decision == "dequeue" and trigger == "label":
            rem = [lb for lb in (mr.get("labels") or []) if lb.lower() != label.lower()]
            client.req("PUT", f"projects/{proj}/merge_requests/{iid}", {"labels": ",".join(rem)})
            client.req("POST", f"projects/{proj}/merge_requests/{iid}/notes", {"body": f"[Merge Queue] Removed `{label}`: {reason}"})
            res["executed"] = "dequeued_with_note"
        else:
            res["executed"] = "waiting"
        return res
    return {"queue_length": 0, "action": "idle", "detail": "All candidates skipped by safety rules"}


def run_merge_queue_once(
    cfg: DevKitConfig,
    *,
    auto_tier1: bool = False,
    accept_upvotes: bool = True,
    dry_run: bool = True,
    env: Mapping[str, str] | None = None,
) -> list[dict[str, Any]]:
    """v1-compatible list-returning entrypoint."""
    res = process_gitlab_queue(cfg, auto_tier1=auto_tier1, accept_upvotes=accept_upvotes, dry_run=dry_run, env=env)
    return [res]


def watch_merge_queue(
    cfg: DevKitConfig,
    *,
    poll_seconds: int = 30,
    auto_tier1: bool = False,
    accept_upvotes: bool = True,
    dry_run: bool = False,
) -> None:
    api, proj, tok = cfg.resolve_gitlab_auth()
    client = GitLabMergeQueueClient(api, tok) if api and tok else None
    radar_state = RadarState()
    while True:
        try:
            res = process_gitlab_queue(cfg, auto_tier1=auto_tier1, accept_upvotes=accept_upvotes, dry_run=dry_run)
            print(f"[merge-queue] {json.dumps(res, ensure_ascii=False)}", flush=True)
            if client and proj:
                radar = run_health_radar_tick(
                    cfg, client, proj, state=radar_state, fetch_files_fn=_fetch_mr_changes_cached, dry_run=dry_run
                )
                if radar.get("conflicts_flagged") or radar.get("conflicts_cleared") or radar.get("multica_synced"):
                    print(f"[health-radar] {json.dumps(radar, ensure_ascii=False)}", flush=True)
        except Exception as exc:
            print(f"[merge-queue] poll error (will retry): {exc}", flush=True)
        time.sleep(max(5, poll_seconds))
