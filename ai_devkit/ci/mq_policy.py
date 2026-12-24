"""Pure merge-queue policy evaluation and role/SoD actor verification (shared by GitLab & GitHub)."""
from __future__ import annotations

import os
import re
from typing import Any, Mapping

from ..config import DevKitConfig
from ..tier_policy import classify_mr_tier as _classify_mr_tier_ssot

BOT_USERNAME_RE = re.compile(r"^(?:project|group)_\d+_bot_", re.I)
_TRUTHY_FLAGS = frozenset({"1", "true", "yes", "on"})
_FALSY_FLAGS = frozenset({"0", "false", "no", "off"})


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


def is_blocking_discussions_check_enabled(
    cfg: DevKitConfig | None = None,
    *,
    explicit: bool | None = None,
    env: Mapping[str, str] | None = None,
) -> bool:
    """Expand-Contract toggle for strict `blocking_discussions_resolved` gating (default: True)."""
    if explicit is not None:
        return bool(explicit)
    src = env if env is not None else os.environ
    p = (cfg.env_prefix if cfg is not None else "AI_DEVKIT").upper().strip("_")
    keys = ["AI_DEVKIT_MQ_REQUIRE_DISCUSSIONS_RESOLVED", "MQ_REQUIRE_BLOCKING_DISCUSSIONS_RESOLVED"]
    if p and p != "AI_DEVKIT":
        keys.insert(0, f"{p}_MQ_REQUIRE_DISCUSSIONS_RESOLVED")
    for key in keys:
        raw = src.get(key)
        if raw is None or not str(raw).strip():
            continue
        low = str(raw).strip().lower()
        if low in _FALSY_FLAGS:
            return False
        if low in _TRUTHY_FLAGS:
            return True
    if cfg is not None:
        opt = cfg.gate_option("merge_queue", "require_blocking_discussions_resolved", None)
        if opt is not None:
            return bool(opt)
    return True


def count_unresolved_resolvable_discussions(discussions: list[dict[str, Any]] | None) -> int:
    """Count GitLab MR discussion threads containing at least one unresolved resolvable note."""
    if not isinstance(discussions, list):
        return 0
    unresolved = 0
    for disc in discussions:
        if not isinstance(disc, Mapping):
            continue
        notes = disc.get("notes")
        if not isinstance(notes, list):
            continue
        if any(
            isinstance(n, Mapping) and n.get("resolvable") is True and n.get("resolved") is not True
            for n in notes
        ):
            unresolved += 1
    return unresolved


def check_blocking_discussions_resolved(
    mr: Mapping[str, Any],
    *,
    discussions: list[dict[str, Any]] | None = None,
    unresolved_count: int | None = None,
    require_resolved: bool = True,
    strict_unknown: bool = False,
) -> tuple[bool, str]:
    """Verify MR has no unresolved blocking discussions (supports Expand-Contract opt-out)."""
    if not require_resolved:
        return True, ""
    if mr.get("blocking_discussions_resolved") is False:
        return False, "MR/PR has unresolved review/AI P1 discussion threads (blocking_discussions_resolved=false)"
    dms = str(mr.get("detailed_merge_status") or "").strip().lower()
    if dms == "discussions_not_resolved":
        return False, "detailed_merge_status=discussions_not_resolved"
    eff_unresolved = (
        count_unresolved_resolvable_discussions(discussions)
        if discussions is not None
        else unresolved_count
    )
    if eff_unresolved is not None and eff_unresolved > 0:
        return False, f"MR/PR has {eff_unresolved} unresolved resolvable discussion thread(s)"
    if strict_unknown and mr.get("blocking_discussions_resolved") is None and eff_unresolved is None:
        return False, "MR/PR blocking_discussions_resolved status unknown (fail-closed)"
    return True, ""


def evaluate_mr_candidate(
    cfg: DevKitConfig,
    mr: dict[str, Any],
    *,
    changed_files: list[str] | None = None,
    ai_p1_count: int | None = None,
    require_ai_zero_p1: bool = False,
    auto_tier1: bool = False,
    auto_tier2_two_team: bool = False,
    two_team_sod_verified: bool | None = None,
    two_team_sod_reason: str = "",
    scope_violation: bool = False,
    scope_violation_reason: str = "",
    accept_upvotes: bool = True,
    tier3_approved_verified: bool | None = None,
    upvote_verified: bool | None = None,
    require_ff_rebase: bool | None = None,
    require_blocking_discussions_resolved: bool | None = None,
    unresolved_discussions_count: int | None = None,
    strict_discussions_unknown: bool = False,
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
    auto_tier2_active = False

    if tier == "Tier-1":
        if not enrolled and not auto_tier1:
            return "skip", "Tier-1 MR not enrolled (enable --auto-tier1 or add mq:ready)"
    elif tier == "Tier-2":
        if not enrolled:
            if auto_tier2_two_team:
                if two_team_sod_verified is not True:
                    return (
                        "skip",
                        f"Tier-2 auto-enqueue blocked: {two_team_sod_reason or 'native two-team SoD APPROVE required'}",
                    )
                if scope_violation:
                    return (
                        "skip",
                        f"Tier-2 auto-enqueue blocked (scope drift): {scope_violation_reason or 'out-of-scope edits'}",
                    )
                auto_tier2_active = True
            else:
                return "skip", "Tier-2 MR requires mq:ready label or >=1 upvote"
    else:
        if tier3_approved_verified is False:
            return "dequeue", "Tier-3 `tier3:approved` label was not applied by a human Maintainer/Owner"
        if "tier3:approved" not in labels:
            return "dequeue" if enrolled else "skip", "Tier-3 MR requires explicit `tier3:approved` architect sign-off"
        if not enrolled:
            return "skip", "Tier-3 MR has tier3:approved but awaits mq:ready or upvote"

    req_disc = is_blocking_discussions_check_enabled(cfg, explicit=require_blocking_discussions_resolved)
    disc_ok, disc_reason = check_blocking_discussions_resolved(
        mr,
        unresolved_count=unresolved_discussions_count,
        require_resolved=req_disc,
        strict_unknown=strict_discussions_unknown,
    )
    if not disc_ok:
        return "dequeue", disc_reason
    if mr.get("has_conflicts"):
        return "dequeue", "MR/PR has merge conflicts with target branch"
    if mr.get("rebase_in_progress"):
        return "wait_ci", "rebase is currently in progress"

    pipe = mr.get("head_pipeline") or {}
    st = str(pipe.get("status") or "")
    if st in ("failed", "canceled"):
        return "dequeue", f"head pipeline is {st} ({pipe.get('web_url', '')})"

    eff_require_ai_zero_p1 = require_ai_zero_p1 or auto_tier2_active
    if eff_require_ai_zero_p1 and ai_p1_count is not None and ai_p1_count > 0:
        return "dequeue", f"AI review reported {ai_p1_count} P1 blocker(s)"

    dms = str(mr.get("detailed_merge_status") or "").strip().lower()
    blocked_dms = ("conflict", "draft_status", "not_approved", "jira_association_missing")
    if dms in blocked_dms or (req_disc and dms == "discussions_not_resolved"):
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

    if eff_require_ai_zero_p1:
        if ai_p1_count is None:
            wait_msg = (
                "waiting for completed heterogeneous AI review before auto-merge"
                if auto_tier2_active
                else "waiting for completed heterogeneous AI review before Tier-1 auto-merge"
            )
            return "wait_ci", wait_msg
        if ai_p1_count > 0:
            return "dequeue", f"AI review reported {ai_p1_count} P1 blocker(s)"

    if dms not in ("", "mergeable"):
        return "wait_ci", f"detailed_merge_status={dms}"
    sod_tag = " (two-team SoD APPROVE)" if auto_tier2_active else ""
    return "merge", f"{tier}{sod_tag} verified, rebased, and head pipeline #{pipe.get('id')} green"
