"""Hardened Tiered Serial Fast-Forward Merge Queue Worker (`ai-devkit ci merge-queue`).

Re-exports shared pure policy helpers from `mq_policy.py` and keeps the GitLab queue
client, worker loop, and watcher here for full backwards compatibility.
"""
from __future__ import annotations

import json
import os
import subprocess
import time
from typing import Any, Callable, Mapping
import urllib.error
import urllib.parse
import urllib.request

from ..config import DevKitConfig
from ..gates.scope_guard import evaluate_pr_scope_for_mq
from ..gates.two_team_sod import (
    extract_commit_author_models,
    has_patch_id_marker,
    is_auto_tier2_two_team_enabled,
    is_strict_reviewer_identity_enabled,
    resolve_review_hmac_secret,
    verify_two_team_sod_for_mr,
)
from ..tier_policy import explain_mr_tier
from .health_radar import RadarState, notify_skipped_upvote, run_health_radar_tick
from .mq_policy import (
    BOT_USERNAME_RE, check_blocking_discussions_resolved, classify_mr_tier,
    count_unresolved_resolvable_discussions, env_truthy, evaluate_mr_candidate,
    is_blocking_discussions_check_enabled, is_bot_user, parse_ai_review_p1_count,
    verify_human_label_actor, verify_human_upvote, verify_tier3_label_actor,
)
from .mq_safety import (
    check_gitlab_default_branch_ci, fetch_gitlab_mr_artifact_patch_id,
    fetch_gitlab_unresolved_discussions_count, is_freeze_on_main_red_enabled,
    is_hotfix_bypass_pr, is_merge_queue_paused,
)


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

    def req_raw(self, path: str) -> str:
        if self.token:
            headers = {"PRIVATE-TOKEN": self.token}
            r = urllib.request.Request(f"{self.api_url}/{path.lstrip('/')}", method="GET", headers=headers)
            with urllib.request.urlopen(r, timeout=20) as resp:
                return resp.read().decode("utf-8", errors="replace")
        proc = subprocess.run(["glab", "api", path.lstrip("/")], capture_output=True, text=True, check=True)
        return proc.stdout


def _fetch_paginated_client(
    client: GitLabMergeQueueClient, base_path: str, *, max_pages: int = 10
) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    sep = "&" if "?" in base_path else "?"
    for page in range(1, max_pages + 1):
        batch = client.req("GET", f"{base_path}{sep}per_page=100&page={page}")
        if not isinstance(batch, list) or not batch:
            break
        items.extend(entry for entry in batch if isinstance(entry, dict))
        if len(batch) < 100:
            break
    return items


def _resolve_mq_gitlab_auth(
    cfg: DevKitConfig,
    env: Mapping[str, str] | None = None,
    *,
    api_url: str = "",
    project_id: str = "",
) -> tuple[str, str, str]:
    src = env if env is not None else os.environ
    cfg_api, cfg_proj, cfg_tok = cfg.resolve_gitlab_auth(src)
    mq_tok = str(src.get("GITLAB_MQ_TOKEN") or "").strip()
    return (api_url or cfg_api).rstrip("/"), str(project_id or cfg_proj).strip(), (mq_tok or cfg_tok)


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


def _fetch_project_members(client: GitLabMergeQueueClient, project_id: str) -> dict[int, dict[str, Any]]:
    members: dict[int, dict[str, Any]] = {}
    for m in _fetch_paginated_client(client, f"projects/{project_id}/members/all", max_pages=10):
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
    client: GitLabMergeQueueClient,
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
        try:
            jobs = _fetch_paginated_client(client, f"projects/{project_id}/pipelines/{pipe_id}/jobs", max_pages=3)
            review_jobs = [
                j for j in jobs
                if str(j.get("name") or "") in ("mr-ai-review", "heterogeneous-ai-review", "two-team-independent-review")
                and j.get("status") == "success"
            ]
            if review_jobs:
                latest = max(review_jobs, key=lambda j: int(j.get("id") or 0))
                raw_art = ""
                for art_path in (cfg.review_artifact_path, "artifacts/mr-review.json", "artifacts/ai-review.json"):
                    try:
                        raw_art = client.req_raw(f"projects/{project_id}/jobs/{latest['id']}/artifacts/{art_path}")
                        if raw_art.strip():
                            break
                    except Exception:
                        continue
                data = json.loads(raw_art) if raw_art.strip() else None
                review_obj = data.get("review") if isinstance(data, dict) else None
                art_sha = str(data.get("commit_sha") or "") if isinstance(data, dict) else ""
                sha_ok = (not mr_sha) or (bool(art_sha) and art_sha.startswith(mr_sha[:8])) or (bool(pipe_sha) and pipe_sha.startswith(mr_sha[:8]))
                if isinstance(data, dict) and isinstance(review_obj, dict) and review_obj.get("status") == "completed" and sha_ok:
                    return int(data.get("p1_count", len(review_obj.get("p1_findings") or [])))
        except Exception:
            pass

    trusted_ids = {uid for uid, m in members.items() if int(m.get("access_level") or 0) >= 40}
    extra_users = {u.strip().lower() for u in os.environ.get("MQ_TRUSTED_REVIEW_USERS", "").split(",") if u.strip()}
    if extra_users:
        trusted_ids.update(uid for uid, m in members.items() if str(m.get("username") or "").lower() in extra_users)
    notes = _fetch_paginated_client(client, f"projects/{project_id}/merge_requests/{mr_iid}/notes", max_pages=5)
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


def _fetch_mr_commit_authors_gitlab(
    client: GitLabMergeQueueClient, project_id: str, mr_iid: int
) -> tuple[set[str], bool]:
    try:
        commits = _fetch_paginated_client(client, f"projects/{project_id}/merge_requests/{mr_iid}/commits", max_pages=3)
    except Exception:
        return set(), False
    msgs = [
        str(c.get("message") or "")
        for c in commits
        if isinstance(c, dict) and len(c.get("parent_ids") or []) <= 1
    ]
    return extract_commit_author_models(msgs), True


def process_gitlab_queue(
    cfg: DevKitConfig,
    *,
    label: str = "mq:ready",
    auto_tier1: bool = False,
    auto_tier2_two_team: bool | None = None,
    accept_upvotes: bool = True,
    radar_only: bool = False,
    dispatch_fixes: bool = True,
    dry_run: bool = False,
    require_blocking_discussions_resolved: bool | None = None,
    client: GitLabMergeQueueClient | None = None,
    project_id: str = "",
    api_url: str = "",
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    if radar_only:
        return {"queue_length": 0, "action": "radar_only", "dispatch_fixes": bool(dispatch_fixes), "dry_run": dry_run}
    paused, pause_key = is_merge_queue_paused(cfg, env=env)
    if paused:
        return {"queue_length": 0, "action": "paused", "paused": True, "reason": f"merge queue paused via {pause_key}", "dry_run": dry_run}
    api, proj, tok = _resolve_mq_gitlab_auth(cfg, env, api_url=api_url, project_id=project_id)
    if client is None:
        if not (api and proj and tok):
            return {"queue_length": 0, "action": "idle", "skipped": True, "reason": "GITLAB_API_URL / PROJECT_ID / TOKEN not configured"}
        client = GitLabMergeQueueClient(api, tok)
    elif not proj:
        return {"queue_length": 0, "action": "idle", "skipped": True, "reason": "GITLAB_PROJECT_ID not configured"}

    main_red = False
    main_red_reason = ""
    if is_freeze_on_main_red_enabled(cfg, env=env):
        main_red, main_red_reason = check_gitlab_default_branch_ci(client, proj, cfg.default_branch)

    members = _fetch_project_members(client, proj)
    require_ff = _detect_require_ff_rebase(client, proj)
    allow_maint_self = env_truthy("MQ_ALLOW_MAINTAINER_SELF_APPROVE", default=True)
    req_tiers = set(getattr(cfg, "mq_require_ai_zero_p1_tiers", ("Tier-1",)) or ("Tier-1",))
    eff_auto_t2 = is_auto_tier2_two_team_enabled(cfg, explicit=auto_tier2_two_team, env=env)
    req_disc = is_blocking_discussions_check_enabled(cfg, explicit=require_blocking_discussions_resolved, env=env)

    enrolled: list[tuple[int, int, dict[str, Any], list[str], str]] = []
    if not (accept_upvotes or auto_tier1 or eff_auto_t2):
        q = urllib.parse.quote(label)
        labeled_mrs = _fetch_paginated_client(
            client, f"projects/{proj}/merge_requests?state=opened&labels={q}&order_by=created_at&sort=asc", max_pages=3
        )
        if not labeled_mrs:
            return {"queue_length": 0, "action": "idle", "detail": "No open MRs"}
        for raw in labeled_mrs:
            iid = int(raw["iid"])
            files = _fetch_mr_changes_cached(client, proj, iid, str(raw.get("sha") or ""))
            enrolled.append((0, iid, raw, files, "label"))
    else:
        open_mrs = _fetch_paginated_client(
            client, f"projects/{proj}/merge_requests?state=opened&order_by=created_at&sort=asc", max_pages=5
        )
        if not open_mrs:
            return {"queue_length": 0, "action": "idle", "detail": "No open MRs"}

        for raw in open_mrs:
            lbs_low = [str(x).lower() for x in (raw.get("labels") or [])]
            has_label = label.lower() in lbs_low
            if not has_label and (raw.get("draft") or raw.get("work_in_progress")):
                continue
            has_upvote = accept_upvotes and int(raw.get("upvotes") or 0) >= 1
            if not (has_label or has_upvote or auto_tier1 or eff_auto_t2):
                continue
            iid = int(raw["iid"])
            files = _fetch_mr_changes_cached(client, proj, iid, str(raw.get("sha") or ""))
            tier, reasons = explain_mr_tier(raw, files, cfg)
            if has_label:
                enrolled.append((0, iid, raw, files, "label"))
                continue
            if raw.get("has_conflicts") or (req_disc and raw.get("blocking_discussions_resolved") is False):
                if has_upvote:
                    why = "MR 存在合并冲突，请先变基解决" if raw.get("has_conflicts") else "MR 存在未解决评审讨论线程"
                    notify_skipped_upvote(
                        client, proj, raw, tier=tier, tier_reasons=reasons,
                        reason=why, dry_run=dry_run, marker=cfg.mq_status_marker,
                    )
                continue
            if has_upvote and (tier in ("Tier-1", "Tier-2") or "tier3:approved" in lbs_low):
                enrolled.append((1, iid, raw, files, "upvote"))
            elif has_upvote:
                notify_skipped_upvote(
                    client, proj, raw, tier=tier, tier_reasons=reasons,
                    reason="命中 Tier-3 单向门规则，缺少架构师签字标签 `tier3:approved`",
                    dry_run=dry_run, marker=cfg.mq_status_marker,
                )
            elif auto_tier1 and tier == "Tier-1":
                enrolled.append((2, iid, raw, files, "auto_tier1"))
            elif eff_auto_t2 and tier == "Tier-2" and not (raw.get("draft") or raw.get("work_in_progress")):
                enrolled.append((2, iid, raw, files, "auto_tier2_two_team"))

    if main_red:
        enrolled = [e for e in enrolled if is_hotfix_bypass_pr(e[2].get("labels") or [])]
        if not enrolled:
            return {
                "queue_length": 0,
                "action": "frozen_main_red",
                "frozen": True,
                "main_ci_red": True,
                "reason": f"default branch {cfg.default_branch} CI is red ({main_red_reason}); only ci:hotfix / revert MRs allowed",
                "dry_run": dry_run,
            }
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
                events = _fetch_paginated_client(client, f"projects/{proj}/merge_requests/{iid}/resource_label_events")
            return events

        up_ok: bool | None = None
        if trigger == "upvote":
            awards = _fetch_paginated_client(client, f"projects/{proj}/merge_requests/{iid}/award_emoji")
            up_ok, _ = verify_human_upvote(awards, mr_author_id=author_id, members=members, allow_maintainer_self=allow_maint_self)
        elif trigger == "label" and tier in ("Tier-2", "Tier-3"):
            up_ok, _ = verify_human_label_actor(
                _events(), members=members, label_name=label, min_access_level=30,
                mr_author_id=author_id, allow_maintainer_self=allow_maint_self,
            )
        t3_ok = verify_tier3_label_actor(_events(), members=members)[0] if tier == "Tier-3" else None
        sod_ok: bool | None = None
        sod_reason = ""
        scope_viol, scope_reason = False, ""
        if trigger == "auto_tier2_two_team":
            commit_authors, commits_ok = _fetch_mr_commit_authors_gitlab(client, proj, iid)
            gl_notes: list[dict[str, Any]] = []
            notes_err = ""
            if is_strict_reviewer_identity_enabled(cfg, env=env) or bool(resolve_review_hmac_secret(cfg, env=env)):
                try:
                    gl_notes = _fetch_paginated_client(client, f"projects/{proj}/merge_requests/{iid}/notes", max_pages=5)
                except Exception:
                    notes_err = "failed to fetch MR notes for strict_reviewer_identity"
            if notes_err:
                sod_ok, sod_reason = False, notes_err
            else:
                desc_txt = str(mr.get("description") or mr.get("body") or "")
                scope_viol, scope_reason = evaluate_pr_scope_for_mq(cfg, desc_txt, files, env=env)
                mr_pid = fetch_gitlab_mr_artifact_patch_id(cfg, client, proj, mr) if has_patch_id_marker(desc_txt, (), gl_notes) else ""
                sod_ok, sod_reason = verify_two_team_sod_for_mr(
                    mr, commit_authors=commit_authors, commits_verified=commits_ok,
                    cfg=cfg, head_sha=str(mr.get("sha") or ""), patch_id=mr_pid,
                    comments=gl_notes, repo=(cfg.project_slug or str(proj)).strip("/"), pr_number=iid, env=env,
                )
        need_zero_p1 = (trigger in ("auto_tier1", "auto_tier2_two_team")) or (tier in req_tiers and tier != "Tier-1")
        ai_p1 = (
            _fetch_mr_ai_p1(cfg, client, proj, mr, members)
            if (need_zero_p1 and (trigger != "auto_tier2_two_team" or sod_ok))
            else None
        )
        unresolved_cnt = fetch_gitlab_unresolved_discussions_count(client, proj, iid) if (req_disc and mr.get("blocking_discussions_resolved") is None) else None
        decision, reason = evaluate_mr_candidate(
            cfg, mr, changed_files=files, ai_p1_count=ai_p1, require_ai_zero_p1=need_zero_p1,
            auto_tier1=auto_tier1, auto_tier2_two_team=eff_auto_t2, two_team_sod_verified=sod_ok,
            two_team_sod_reason=sod_reason, scope_violation=scope_viol, scope_violation_reason=scope_reason,
            accept_upvotes=accept_upvotes, tier3_approved_verified=t3_ok,
            upvote_verified=up_ok, require_ff_rebase=require_ff,
            require_blocking_discussions_resolved=req_disc, unresolved_discussions_count=unresolved_cnt,
            strict_discussions_unknown=req_disc,
        )
        if decision == "skip":
            continue
        if decision == "dequeue" and trigger != "label":
            if trigger == "upvote":
                _, t_reasons = explain_mr_tier(mr, files, cfg)
                notify_skipped_upvote(
                    client, proj, mr, tier=tier, tier_reasons=t_reasons,
                    reason=reason, dry_run=dry_run, marker=cfg.mq_status_marker,
                )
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
    auto_tier2_two_team: bool | None = None,
    accept_upvotes: bool = True,
    dry_run: bool = True,
    env: Mapping[str, str] | None = None,
) -> list[dict[str, Any]]:
    """v1-compatible list-returning entrypoint."""
    res = process_gitlab_queue(
        cfg,
        auto_tier1=auto_tier1,
        auto_tier2_two_team=auto_tier2_two_team,
        accept_upvotes=accept_upvotes,
        dry_run=dry_run,
        env=env,
    )
    return [res]


def watch_merge_queue(
    cfg: DevKitConfig,
    *,
    label: str = "mq:ready",
    api_url: str = "",
    project_id: str = "",
    poll_seconds: int = 30,
    auto_tier1: bool = False,
    auto_tier2_two_team: bool | None = None,
    accept_upvotes: bool = True,
    radar_only: bool = False,
    queue_only: bool = False,
    fix_dispatcher_fn: Callable[[int, str], dict[str, Any]] | None = None,
    dry_run: bool = False,
    max_iterations: int = 0,
    env: Mapping[str, str] | None = None,
) -> None:
    api, proj, tok = _resolve_mq_gitlab_auth(cfg, env, api_url=api_url, project_id=project_id)
    client = GitLabMergeQueueClient(api, tok) if api and tok else None
    radar_state = RadarState()
    last_sig = ""
    iteration = 0
    while True:
        iteration += 1
        try:
            if not radar_only:
                res = process_gitlab_queue(
                    cfg,
                    label=label,
                    auto_tier1=auto_tier1,
                    auto_tier2_two_team=auto_tier2_two_team,
                    accept_upvotes=accept_upvotes,
                    dry_run=dry_run,
                    client=client,
                    project_id=proj,
                    api_url=api,
                    env=env,
                )
                sig = json.dumps(
                    {k: res.get(k) for k in ("queue_length", "head_mr_iid", "decision", "executed", "reason")},
                    sort_keys=True,
                )
                if sig != last_sig or res.get("executed") in (
                    "triggered_rebase",
                    "merged_fast_forward",
                    "dequeued_with_note",
                    "dequeued_after_http_errors",
                ):
                    print(f"[merge-queue] {json.dumps(res, ensure_ascii=False)}", flush=True)
                    last_sig = sig
            if not queue_only and client and proj:
                radar = run_health_radar_tick(
                    cfg,
                    client,
                    proj,
                    state=radar_state,
                    fetch_files_fn=_fetch_mr_changes_cached,
                    fix_dispatcher_fn=fix_dispatcher_fn,
                    dry_run=dry_run,
                    env=env,
                )
                if (
                    radar.get("conflicts_flagged")
                    or radar.get("conflicts_cleared")
                    or radar.get("multica_synced")
                    or radar.get("fix_dispatches")
                ):
                    print(f"[health-radar] {json.dumps(radar, ensure_ascii=False)}", flush=True)
        except Exception as exc:
            print(f"[merge-queue] poll error (will retry): {exc}", flush=True)
        if max_iterations > 0 and iteration >= max_iterations:
            break
        time.sleep(max(5, poll_seconds))
