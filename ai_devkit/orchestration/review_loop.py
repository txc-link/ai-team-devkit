"""Autonomous cross-vendor review-loop planner and dispatcher (zero PR verdict spoofing)."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Mapping

from .contracts import DispatchResult, TaskSpec
from .dispatcher import OrchestrationAdapter
from .policy import (
    BotEntry,
    evaluate_review_round_budget,
    sanitize_steering_note,
    select_heterogeneous_reviewer,
)

_REVISION_VERDICTS = frozenset({"MINOR_REVISION", "MAJOR_REVISION", "REJECT"})


@dataclass(frozen=True)
class PrReviewContext:
    repo: str
    pr_number: int | str
    head_sha: str
    head_branch: str
    author_model: str
    tier: str = "Tier-2"
    is_draft: bool = False
    ci_green: bool = False
    unresolved_threads: int = 0
    labels: tuple[str, ...] = ()
    review_rounds: int = 0
    fix_rounds: int = 0
    current_reviewer: str = ""
    verdict: str = ""
    skill_fingerprint: str = ""


def _sha_same(a: str, b: str) -> bool:
    sa, sb = str(a or "").strip().lower(), str(b or "").strip().lower()
    return bool(sa and sb and (sa.startswith(sb) or sb.startswith(sa)))


def plan_review_action(
    ctx: PrReviewContext,
    *,
    bots: Iterable[BotEntry],
    active_review_sha: str = "",
    max_repair_rounds: int = 2,
    author_overrides: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    labels_low = {str(lb or "").strip().lower() for lb in ctx.labels}
    if ctx.is_draft:
        return {"action": "noop", "reason": "pr_draft"}
    if not ctx.ci_green:
        return {"action": "noop", "reason": "ci_not_green"}
    if "ai:fixing" in labels_low or "ai:fix-failed" in labels_low:
        return {"action": "noop", "reason": "fix_in_progress_or_failed"}
    if active_review_sha and _sha_same(active_review_sha, ctx.head_sha):
        return {"action": "noop", "reason": "review_already_active"}

    invalidated = active_review_sha if (active_review_sha and not _sha_same(active_review_sha, ctx.head_sha)) else ""
    bot_list = list(bots)
    needs_fix = (str(ctx.verdict or "").strip().upper() in _REVISION_VERDICTS) or int(ctx.unresolved_threads) > 0
    if needs_fix:
        allowed, reason = evaluate_review_round_budget(
            ctx.review_rounds, ctx.fix_rounds, max_repair_rounds=max_repair_rounds, tier=ctx.tier
        )
        if not allowed:
            return {"action": "escalate_human", "reason": reason, **({"invalidated_sha": invalidated} if invalidated else {})}
        anchor_model = ctx.current_reviewer or ctx.author_model
        fixer = select_heterogeneous_reviewer(anchor_model, bot_list, author_overrides=author_overrides, role="fixer")
        if fixer is None:
            return {"action": "escalate_human", "reason": "no_heterogeneous_fixer"}
        return {
            "action": "dispatch_fix",
            "agent": fixer.name,
            "model": fixer.model,
            **({"invalidated_sha": invalidated} if invalidated else {}),
        }

    reviewer = select_heterogeneous_reviewer(ctx.author_model, bot_list, author_overrides=author_overrides, role="reviewer")
    if reviewer is None:
        return {"action": "escalate_human", "reason": "no_heterogeneous_reviewer"}
    return {
        "action": "dispatch_review",
        "agent": reviewer.name,
        "model": reviewer.model,
        **({"invalidated_sha": invalidated} if invalidated else {}),
    }


def _build_task_spec(ctx: PrReviewContext, plan: dict[str, Any], steering_note: str = "") -> TaskSpec:
    kind = "review" if plan["action"] == "dispatch_review" else "fix_review"
    short_sha = str(ctx.head_sha or "")[:12]
    task_id = f"rl:{ctx.repo}:{ctx.pr_number}:{short_sha}:{kind}"
    steer_line = f"\n- **Steering**: {steering_note}" if steering_note else ""
    desc = (
        f"<!-- devkit-review-loop:{ctx.repo}:{ctx.pr_number}:{short_sha}:{kind} -->\n"
        f"- **PR**: `{ctx.repo}#{ctx.pr_number}` (`{ctx.head_branch}` @ `{short_sha}`)\n"
        f"- **Skill-Fingerprint**: `{ctx.skill_fingerprint or 'none'}`\n"
        "- **Boundary**: Independent Reviewer Bot MUST submit signed Forge evidence directly; orchestrator never writes PR verdicts."
        f"{steer_line}\n"
    )
    return TaskSpec(
        task_id=task_id,
        kind=kind,
        repo=ctx.repo,
        ref=ctx.head_branch,
        title=f"[{'Review' if kind == 'review' else 'Fix-review'}] PR #{ctx.pr_number} ({short_sha[:8]})",
        description=desc,
        agent=str(plan["agent"]),
        priority="high",
        skill_fingerprint=ctx.skill_fingerprint,
        metadata={"pr_number": str(ctx.pr_number), "head_sha": short_sha, "tier": ctx.tier},
    )


def dispatch_review_loop_step(
    adapter: OrchestrationAdapter,
    ctx: PrReviewContext,
    *,
    bots: Iterable[BotEntry],
    active_review_sha: str = "",
    max_repair_rounds: int = 2,
    author_overrides: Mapping[str, str] | None = None,
    steering_note: str = "",
    external_id: str = "",
) -> dict[str, Any]:
    """Execute one review-loop tick; supports sanitized steering with cancel+resubmit fallback."""
    safe_note = sanitize_steering_note(steering_note) if steering_note else ""
    if safe_note and external_id:
        steer_res = adapter.steer(external_id, safe_note)
        if steer_res.ok:
            return {"action": "steered", "result": steer_res, "steering_note": safe_note}
        if steer_res.detail == "steer_unsupported":
            adapter.cancel(external_id)
            plan = plan_review_action(ctx, bots=bots, active_review_sha="", max_repair_rounds=max_repair_rounds, author_overrides=author_overrides)
            if plan["action"] in ("dispatch_review", "dispatch_fix"):
                res: DispatchResult = adapter.submit(_build_task_spec(ctx, plan, safe_note))
                return {"action": "resubmitted_after_cancel", "plan": plan, "result": res, "steering_note": safe_note}
        return {"action": "steer_failed", "result": steer_res}

    plan = plan_review_action(ctx, bots=bots, active_review_sha=active_review_sha, max_repair_rounds=max_repair_rounds, author_overrides=author_overrides)
    if plan["action"] not in ("dispatch_review", "dispatch_fix"):
        return plan
    res = adapter.submit(_build_task_spec(ctx, plan, safe_note))
    return {**plan, "result": res}
