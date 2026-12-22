"""GitHub Tiered Serial Merge Queue facade + worker.

Re-exports shared pure policy helpers from `mq_policy.py` and radar/watchdog/slash-command
handlers from `github_health_radar.py` for 100% backwards compatibility.
"""
from __future__ import annotations

import os
from typing import Any, Mapping
import urllib.error

from ..config import DevKitConfig
from ..forge.github import GitHubClient, is_github_bot, normalize_pr
from ..gates.scope_guard import check_allowed_paths_scope, parse_allowed_paths_from_text
from ..gates.two_team_sod import (
    TRAILER_REVIEWED_PATCH_ID_RE,
    extract_commit_author_models,
    is_auto_tier2_two_team_enabled,
    is_strict_reviewer_identity_enabled,
    verify_two_team_sod_for_mr,
)
from ..tier_policy import explain_mr_tier
from .github_health_radar import (
    AI_CONFLICT_LABEL,
    DISPATCH_MARKER_RE,
    FIX_FAILED_LABEL,
    FIXING_LABEL,
    SLASH_CMD_RE,
    WATCHDOG_MARKER_PREFIX,
    _parse_iso_utc,
    check_fixing_watchdog,
    handle_slash_command,
    run_github_health_radar,
)
from .health_radar import FIX_CONFLICT_LABEL, FIX_REVIEW_LABEL, MQ_STATUS_NOTE_MARKER
from .mq_policy import (
    classify_mr_tier,
    env_truthy,
    evaluate_mr_candidate,
    parse_ai_review_p1_count,
    verify_human_label_actor,
    verify_human_upvote,
    verify_tier3_label_actor,
)
from .mq_safety import (
    check_github_default_branch_ci,
    create_revert_pr_github,
    is_freeze_on_main_red_enabled,
    is_hotfix_bypass_pr,
    is_merge_queue_paused,
)


def _github_label_events_to_gitlab_shape(
    events: list[dict[str, Any]], client: GitHubClient
) -> tuple[list[dict[str, Any]], dict[int, dict[str, Any]]]:
    adapted: list[dict[str, Any]] = []
    members: dict[int, dict[str, Any]] = {}
    for ev in events:
        if not isinstance(ev, dict):
            continue
        etype = str(ev.get("event") or "").lower()
        if etype not in ("labeled", "unlabeled"):
            continue
        actor = ev.get("actor") if isinstance(ev.get("actor"), dict) else {}
        login = str(actor.get("login") or "")
        uid = actor.get("id")
        if not isinstance(uid, int):
            continue
        role = client.get_collaborator_role(login, actor)
        members[uid] = {"id": uid, "username": login, "access_level": role["access_level"], "bot": role["bot"]}
        lb = ev.get("label") if isinstance(ev.get("label"), dict) else {}
        adapted.append(
            {
                "action": "add" if etype == "labeled" else "remove",
                "label": {"name": str(lb.get("name") or "")},
                "user": {"id": uid, "username": login, "bot": role["bot"]},
            }
        )
    return adapted, members


def _github_approvals_to_awards(
    reviews: list[dict[str, Any]],
    reactions: list[dict[str, Any]],
    client: GitHubClient,
    members: dict[int, dict[str, Any]],
) -> tuple[list[dict[str, Any]], int]:
    """Combine human PR Review APPROVED & `+1` reactions into canonical thumbsup awards."""
    awards: list[dict[str, Any]] = []
    seen_uids: set[int] = set()
    latest_review_by_user: dict[int, tuple[str, dict[str, Any]]] = {}
    for rv in reviews:
        if not isinstance(rv, dict):
            continue
        user = rv.get("user") if isinstance(rv.get("user"), dict) else {}
        uid = user.get("id")
        st = str(rv.get("state") or "").upper()
        if isinstance(uid, int) and st in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
            latest_review_by_user[uid] = (st, user)
    for uid, (st, user) in latest_review_by_user.items():
        if st != "APPROVED":
            continue
        login = str(user.get("login") or "")
        role = client.get_collaborator_role(login, user)
        members[uid] = {"id": uid, "username": login, "access_level": role["access_level"], "bot": role["bot"]}
        awards.append({"name": "thumbsup", "user": {"id": uid, "username": login, "bot": role["bot"]}})
        seen_uids.add(uid)
    for rx in reactions:
        if not isinstance(rx, dict) or str(rx.get("content") or "") != "+1":
            continue
        user = rx.get("user") if isinstance(rx.get("user"), dict) else {}
        uid = user.get("id")
        if not isinstance(uid, int) or uid in seen_uids:
            continue
        login = str(user.get("login") or "")
        role = client.get_collaborator_role(login, user)
        members[uid] = {"id": uid, "username": login, "access_level": role["access_level"], "bot": role["bot"]}
        awards.append({"name": "thumbsup", "user": {"id": uid, "username": login, "bot": role["bot"]}})
        seen_uids.add(uid)
    return awards, len(awards)


def _fetch_pr_ai_p1_github(
    cfg: DevKitConfig, client: GitHubClient, pr: dict[str, Any], members: dict[int, dict[str, Any]]
) -> int | None:
    sha = str(pr.get("sha") or "")
    src = str(pr.get("source_branch") or "")
    if src and sha:
        try:
            runs = client.list_workflow_runs(branch=src, event="pull_request", per_page=10)
            for run in runs:
                if str(run.get("head_sha") or "").startswith(sha[:8]) and str(run.get("status") or "").lower() == "completed":
                    for art_name in ("mr-review", "mr-review-report"):
                        data = client.download_artifact_json(run["id"], art_name, "mr-review.json")
                        if (
                            isinstance(data, dict)
                            and isinstance(data.get("review"), dict)
                            and data["review"].get("status") == "completed"
                            and str(data.get("commit_sha") or "").startswith(sha[:8])
                        ):
                            return int(data.get("p1_count", len(data["review"].get("p1_findings") or [])))
        except Exception:
            pass
    trusted_ids = {uid for uid, m in members.items() if int(m.get("access_level") or 0) >= 40}
    trusted_bots = {
        b.strip().lower()
        for b in os.environ.get("AI_DEVKIT_TRUSTED_REVIEW_BOTS", "").split(",")
        if b.strip()
    }
    trust_any_bot = os.environ.get("MQ_TRUST_GITHUB_BOT_REVIEW", "").strip() == "1"
    notes: list[dict[str, Any]] = []
    for comment in client.list_issue_comments(pr["number"]):
        user = comment.get("user") if isinstance(comment.get("user"), dict) else {}
        uid = user.get("id")
        login = str(user.get("login") or "")
        if isinstance(uid, int) and is_github_bot(user) and (trust_any_bot or login.lower() in trusted_bots):
            trusted_ids.add(uid)
        notes.append({"body": comment.get("body", ""), "author": {"id": uid, "username": login}})
    return parse_ai_review_p1_count(cfg, notes, trusted_author_ids=trusted_ids, expected_sha=sha)


def _count_diverged(client: GitHubClient, target: str, head: str) -> int:
    try:
        cmp = client.compare_commits(target, head)
        return int(cmp.get("behind_by") or 0)
    except Exception:
        return 0


def _enrich_pr(
    client: GitHubClient, raw_pr: dict[str, Any], default_branch: str
) -> tuple[dict[str, Any], list[str], list[dict[str, Any]], dict[int, dict[str, Any]], list[dict[str, Any]]]:
    num = int(raw_pr["number"])
    detail = client.get_pull_request(num)
    head_sha = str(((detail.get("head") or {}).get("sha")) or "")
    target_br = str(((detail.get("base") or {}).get("ref")) or default_branch)
    files = client.list_pr_files(num)
    threads = client.list_review_threads(num)
    all_resolved = all(bool(t.get("isResolved")) for t in threads) if threads else True
    pipe = client.get_commit_check_status(head_sha, html_url=str(detail.get("html_url") or "")) if head_sha else {}
    events = client.list_issue_events(num)
    label_events, members = _github_label_events_to_gitlab_shape(events, client)
    reviews = client.list_pr_reviews(num)
    reactions = client.list_pr_reactions(num)
    awards, upvote_cnt = _github_approvals_to_awards(reviews, reactions, client, members)
    diverged = _count_diverged(client, target_br, head_sha) if head_sha else 0
    pr = normalize_pr(
        detail,
        head_pipeline=pipe,
        blocking_discussions_resolved=all_resolved,
        upvotes=upvote_cnt,
        diverged_commits=diverged,
    )
    return pr, files, label_events, members, awards


def _fetch_pr_commit_authors_github(client: GitHubClient, number: int) -> tuple[set[str], bool]:
    if not hasattr(client, "list_pr_commits"):
        return set(), True
    try:
        commits = client.list_pr_commits(number)
    except Exception:
        return set(), False
    if not isinstance(commits, list):
        return set(), True
    msgs = [
        str(((c.get("commit") or {}).get("message")) or c.get("message") or "")
        for c in commits
        if isinstance(c, dict) and len(c.get("parents") or []) <= 1
    ]
    return extract_commit_author_models(msgs), True


def _fetch_pr_artifact_patch_id_github(client: GitHubClient, pr: dict[str, Any]) -> str:
    sha = str(pr.get("sha") or "")
    src = str(pr.get("source_branch") or "")
    if not (src and sha and hasattr(client, "list_workflow_runs") and hasattr(client, "download_artifact_json")):
        return ""
    try:
        runs = client.list_workflow_runs(branch=src, event="pull_request", per_page=10)
        if not isinstance(runs, list):
            return ""
        for run in runs:
            if not isinstance(run, dict):
                continue
            if str(run.get("head_sha") or "").startswith(sha[:8]) and str(run.get("status") or "").lower() == "completed":
                for art_name in ("mr-review", "mr-review-report"):
                    data = client.download_artifact_json(run["id"], art_name, "mr-review.json")
                    if isinstance(data, dict) and str(data.get("commit_sha") or "").startswith(sha[:8]):
                        pid = str(data.get("patch_id") or "").strip()
                        if pid:
                            return pid
    except Exception:
        pass
    return ""


def process_github_queue(
    cfg: DevKitConfig,
    client: GitHubClient,
    *,
    label: str = "mq:ready",
    accept_upvotes: bool = True,
    auto_tier1: bool = True,
    auto_tier2_two_team: bool | None = None,
    dry_run: bool = False,
    merge_method: str = "rebase",
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    paused, pause_key = is_merge_queue_paused(cfg, env=env)
    if paused:
        return {
            "queue_length": 0,
            "action": "paused",
            "paused": True,
            "reason": f"merge queue paused via {pause_key}",
            "dry_run": dry_run,
        }
    open_prs = client.list_pull_requests(state="open", max_pages=3, sort="created", direction="asc")
    if not open_prs:
        return {"queue_length": 0, "action": "idle", "detail": "No open GitHub PRs"}
    if is_freeze_on_main_red_enabled(cfg, env=env):
        main_red, main_red_reason = check_github_default_branch_ci(client, cfg.default_branch)
        if main_red:
            open_prs = [raw for raw in open_prs if is_hotfix_bypass_pr(raw.get("labels") or [])]
            if not open_prs:
                freeze_res: dict[str, Any] = {
                    "queue_length": 0,
                    "action": "frozen_main_red",
                    "frozen": True,
                    "main_ci_red": True,
                    "reason": f"default branch {cfg.default_branch} CI is red ({main_red_reason}); only ci:hotfix / revert PRs allowed",
                    "dry_run": dry_run,
                }
                if getattr(cfg, "mq_auto_revert_on_main_red", False):
                    try:
                        closed = client.list_pull_requests(state="closed", max_pages=1, sort="updated", direction="desc")
                        culprit = next(
                            (
                                m for m in (closed if isinstance(closed, list) else [])
                                if isinstance(m, dict)
                                and m.get("merged_at")
                                and str(((m.get("base") or {}).get("ref")) or "") == cfg.default_branch
                                and m.get("merge_commit_sha")
                            ),
                            None,
                        )
                        if culprit is not None:
                            freeze_res["revert_pr"] = create_revert_pr_github(
                                cfg,
                                client,
                                merge_commit_sha=str(culprit["merge_commit_sha"]),
                                original_pr_number=int(culprit.get("number") or 0) or None,
                                reason=main_red_reason,
                                dry_run=dry_run,
                            )
                    except Exception:
                        pass
                return freeze_res
    allow_maint_self = env_truthy("MQ_ALLOW_MAINTAINER_SELF_APPROVE", default=True)
    require_ff = merge_method in ("rebase", "ff")
    eff_auto_t2 = is_auto_tier2_two_team_enabled(cfg, explicit=auto_tier2_two_team, env=env)

    candidates: list[tuple[int, int, dict[str, Any], list[str], str, list[dict[str, Any]], dict[int, dict[str, Any]], list[dict[str, Any]]]] = []
    for raw in open_prs:
        lbs = [str(lb.get("name") or "").lower() for lb in (raw.get("labels") or []) if isinstance(lb, dict)]
        has_label = label.lower() in lbs
        if not has_label and bool(raw.get("draft")):
            continue
        if not (has_label or accept_upvotes or auto_tier1 or eff_auto_t2):
            continue
        pr, files, label_events, members, awards = _enrich_pr(client, raw, cfg.default_branch)
        tier, _ = explain_mr_tier(pr, files, cfg)
        has_upvote = accept_upvotes and int(pr.get("upvotes") or 0) >= 1
        if has_label:
            candidates.append((0, pr["number"], pr, files, "label", label_events, members, awards))
        elif has_upvote and (tier in ("Tier-1", "Tier-2") or "tier3:approved" in lbs):
            candidates.append((1, pr["number"], pr, files, "upvote", label_events, members, awards))
        elif auto_tier1 and tier == "Tier-1" and not pr.get("draft"):
            candidates.append((2, pr["number"], pr, files, "auto_tier1", label_events, members, awards))
        elif eff_auto_t2 and tier == "Tier-2" and not pr.get("draft"):
            candidates.append((2, pr["number"], pr, files, "auto_tier2_two_team", label_events, members, awards))

    if not candidates:
        return {"queue_length": 0, "action": "idle", "detail": "No eligible PRs in GitHub merge queue"}

    candidates.sort(key=lambda item: (item[0], item[1]))
    skipped_conflicts: list[dict[str, Any]] = []
    blocked_files: set[str] = set()
    bypassed_prs: list[int] = []
    waiting_head: dict[str, Any] | None = None
    mq_marker = cfg.mq_status_marker or MQ_STATUS_NOTE_MARKER

    def _mark_conflict(num: int, pr: dict[str, Any], why: str) -> None:
        skipped_conflicts.append({"pr": num, "reason": why})
        if not dry_run:
            client.set_pr_labels(num, current_labels=pr["labels"], add=AI_CONFLICT_LABEL, remove=label)
            client.upsert_pr_comment(num, mq_marker, f"{mq_marker}\n[Merge Queue] 已标记 `{AI_CONFLICT_LABEL}` 并移出 `{label}`（继续推进后续 PR）：{why}")

    for _, num, pr, files, trigger, label_events, members, awards in candidates:
        tier = classify_mr_tier(cfg, pr, files)
        author_id = (pr.get("author") or {}).get("id")
        up_ok: bool | None = None
        if trigger == "upvote":
            up_ok, _ = verify_human_upvote(awards, mr_author_id=author_id, members=members, allow_maintainer_self=allow_maint_self)
        elif trigger == "label" and tier in ("Tier-2", "Tier-3"):
            up_ok, _ = verify_human_label_actor(
                label_events, members=members, label_name=label, min_access_level=30,
                mr_author_id=author_id, allow_maintainer_self=allow_maint_self,
            )
        t3_ok = verify_tier3_label_actor(label_events, members=members)[0] if tier == "Tier-3" else None
        sod_ok: bool | None = None
        sod_reason = ""
        scope_viol = False
        scope_reason = ""
        if trigger == "auto_tier2_two_team":
            commit_authors, commits_ok = _fetch_pr_commit_authors_github(client, num)
            ev_reviews: list[dict[str, Any]] = []
            ev_comments: list[dict[str, Any]] = []
            ev_fetch_err = ""
            if is_strict_reviewer_identity_enabled(cfg, env=env):
                try:
                    raw_revs = client.list_pr_reviews(num)
                    raw_cms = client.list_issue_comments(num)
                    ev_reviews = raw_revs if isinstance(raw_revs, list) else []
                    ev_comments = raw_cms if isinstance(raw_cms, list) else []
                except Exception:
                    ev_fetch_err = "failed to fetch PR reviews/comments for strict_reviewer_identity"
            if ev_fetch_err:
                sod_ok, sod_reason = False, ev_fetch_err
            else:
                desc_txt = str(pr.get("description") or pr.get("body") or "")
                allowed_pats = parse_allowed_paths_from_text(desc_txt)
                if allowed_pats:
                    sc_ok, _, scope_reason = check_allowed_paths_scope(files, allowed_pats)
                    scope_viol = not sc_ok
                pr_patch_id = (
                    _fetch_pr_artifact_patch_id_github(client, pr)
                    if TRAILER_REVIEWED_PATCH_ID_RE.search(desc_txt)
                    else ""
                )
                sod_ok, sod_reason = verify_two_team_sod_for_mr(
                    pr,
                    commit_authors=commit_authors,
                    commits_verified=commits_ok,
                    cfg=cfg,
                    head_sha=str(pr.get("sha") or ""),
                    patch_id=pr_patch_id,
                    reviews=ev_reviews,
                    comments=ev_comments,
                    repo=client.repo,
                    pr_number=num,
                    env=env,
                )
        req_tiers = set(getattr(cfg, "mq_require_ai_zero_p1_tiers", ("Tier-1",)) or ("Tier-1",))
        need_zero_p1 = (trigger in ("auto_tier1", "auto_tier2_two_team")) or (tier in req_tiers)
        ai_p1 = (
            _fetch_pr_ai_p1_github(cfg, client, pr, members)
            if (need_zero_p1 and (trigger != "auto_tier2_two_team" or sod_ok))
            else None
        )
        decision, reason = evaluate_mr_candidate(
            cfg, pr, changed_files=files, ai_p1_count=ai_p1, require_ai_zero_p1=need_zero_p1,
            auto_tier1=auto_tier1, auto_tier2_two_team=eff_auto_t2, two_team_sod_verified=sod_ok,
            two_team_sod_reason=sod_reason, scope_violation=scope_viol, scope_violation_reason=scope_reason,
            accept_upvotes=accept_upvotes, tier3_approved_verified=t3_ok,
            upvote_verified=up_ok, require_ff_rebase=require_ff,
        )
        res: dict[str, Any] = {
            "queue_length": len(candidates), "head_pr_number": num, "title": pr.get("title"),
            "tier": tier, "trigger": trigger, "decision": decision, "reason": reason, "dry_run": dry_run,
        }
        if decision == "skip":
            continue
        if decision == "dequeue" and (pr.get("has_conflicts") or pr.get("detailed_merge_status") == "conflict"):
            _mark_conflict(num, pr, reason)
            continue
        if decision == "dequeue" and trigger != "label":
            continue
        if waiting_head is not None:
            file_set = set(files)
            if decision != "merge" or not file_set or not blocked_files or not file_set.isdisjoint(blocked_files):
                blocked_files.update(file_set)
                bypassed_prs.append(num)
                continue
            res["fast_lane"] = True
            res["bypassed_prs"] = list(bypassed_prs)
        if dry_run:
            if decision == "wait_ci" and waiting_head is None:
                waiting_head = res
                blocked_files.update(files)
                bypassed_prs.append(num)
                continue
            if skipped_conflicts:
                res["skipped_conflicts"] = skipped_conflicts
            return res
        if decision in ("rebase", "merge"):
            try:
                if decision == "rebase":
                    client.update_pr_branch(num)
                    res["executed"] = "triggered_update_branch"
                    if waiting_head is None:
                        waiting_head = res
                        blocked_files.update(files)
                        bypassed_prs.append(num)
                        continue
                else:
                    client.merge_pr(num, pr["sha"], method=merge_method)
                    if pr.get("source_branch") and pr["source_branch"] != cfg.default_branch:
                        client.delete_branch(pr["source_branch"])
                    res["executed"] = f"merged_{merge_method}"
            except urllib.error.HTTPError as exc:
                if exc.code in (409, 422):
                    _mark_conflict(num, pr, f"HTTP {exc.code} 合并冲突")
                    continue
                raise
        elif decision == "dequeue":
            client.set_pr_labels(num, current_labels=pr["labels"], remove=label)
            client.upsert_pr_comment(num, mq_marker, f"{mq_marker}\n[Merge Queue] 已移除 `{label}`：{reason}")
            res["executed"] = "dequeued_with_note"
        else:
            res["executed"] = "waiting"
            if waiting_head is None:
                waiting_head = res
                blocked_files.update(files)
                bypassed_prs.append(num)
                continue
        if skipped_conflicts:
            res["skipped_conflicts"] = skipped_conflicts
        return res
    if waiting_head is not None:
        if skipped_conflicts:
            waiting_head["skipped_conflicts"] = skipped_conflicts
        return waiting_head
    if skipped_conflicts:
        return {"queue_length": len(candidates), "action": "skipped_conflicts", "skipped_conflicts": skipped_conflicts, "dry_run": dry_run}
    return {"queue_length": 0, "action": "idle", "detail": "All candidate PRs skipped by safety rules"}
