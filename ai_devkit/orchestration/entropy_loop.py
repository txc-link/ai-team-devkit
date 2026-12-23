"""Autonomous Entropy GC loop planner and strict shrink enqueue guard."""
from __future__ import annotations

from dataclasses import dataclass
import time
from typing import Any, Mapping, Sequence

from ..ci.entropy_gc import plan_next_gc_item, verify_strict_shrink
from ..ci.mq_safety import is_merge_queue_paused
from ..config import DevKitConfig
from .contracts import TaskSpec
from .leases import LeaseStore, PathLease, normalize_lease_path, paths_overlap


@dataclass(frozen=True)
class EntropyGcPolicy:
    enabled_tier1_auto_enqueue: bool = False
    weekly_quota: int = 2
    max_diff_lines: int = 200
    agent: str = "entropy-gc-bot"


def _candidate_paths(selected: Mapping[str, Any]) -> tuple[str, ...]:
    out: list[str] = []
    for key in ("next_atomic_target", "baseline_file"):
        raw = str(selected.get(key) or "").strip()
        if not raw:
            continue
        try:
            norm = normalize_lease_path(raw)
        except ValueError:
            continue
        if norm not in out:
            out.append(norm)
    return tuple(out)


def plan_entropy_gc_dispatch(
    cfg: DevKitConfig,
    lease_store: LeaseStore,
    *,
    policy: EntropyGcPolicy = EntropyGcPolicy(),
    weekly_dispatched: int = 0,
    active_pr_paths: Sequence[str] = (),
    active_wip_paths: Sequence[str] = (),
    env: Mapping[str, str] | None = None,
    lease_ttl_seconds: int = 3600,
    now: int | None = None,
) -> dict[str, Any]:
    """Select at most one highest-ROI debt item when unpaused, under quota, and conflict-free."""
    paused, pause_key = is_merge_queue_paused(cfg, env=env)
    if paused:
        return {"ok": False, "action": "paused", "pause_key": pause_key}
    if int(weekly_dispatched) >= max(0, int(policy.weekly_quota)):
        return {"ok": False, "action": "quota_exhausted"}

    plan = plan_next_gc_item(cfg)
    if not plan.get("has_debt"):
        return {"ok": True, "action": "no_debt"}

    selected = plan["selected"]
    debt_class = str(selected.get("debt_class") or "debt")
    target = str(selected.get("next_atomic_target") or "")
    paths = _candidate_paths(selected)
    if not paths:
        return {"ok": False, "action": "deferred_invalid_paths", "target": target}

    ext_paths = (*active_pr_paths, *active_wip_paths)
    if any(paths_overlap(p, ext) for p in paths for ext in ext_paths if str(ext or "").strip()):
        return {"ok": False, "action": "deferred_external_conflict", "target": target}

    now_ts = int(time.time()) if now is None else int(now)
    expires_at = now_ts + max(1, int(lease_ttl_seconds)) if lease_ttl_seconds > 0 else 0
    work_item = f"GC:{debt_class}:{target}"
    if any(item.work_item == work_item for item in lease_store.list_active(now=now_ts)):
        return {"ok": False, "action": "deferred_lease_conflict", "conflicts": [work_item], "target": target}
    acquired, conflicts = lease_store.acquire(
        PathLease(work_item=work_item, paths=paths, owner=policy.agent, created_at=now_ts, expires_at=expires_at),
        now=now_ts,
    )
    if not acquired:
        return {"ok": False, "action": "deferred_lease_conflict", "conflicts": conflicts, "target": target}

    cap = min(int(cfg.max_gc_diff_lines), max(1, int(policy.max_diff_lines)))
    repo_slug = cfg.github_repo or cfg.project_slug or cfg.repo_root.name
    task = TaskSpec(
        task_id=work_item,
        kind="entropy_gc",
        repo=repo_slug,
        ref=cfg.default_branch,
        title=f"[Entropy GC] {debt_class}: {target}",
        description=f"Shrink `{selected.get('baseline_file')}` for `{target}` (diff <= {cap}L). {selected.get('detail', '')}",
        agent=policy.agent,
        priority="low",
        allowed_paths=paths,
        metadata={"debt_class": debt_class, "target": target, "max_diff_lines": cap},
    )
    return {
        "ok": True,
        "action": "dispatch",
        "task": task,
        "selected": selected,
        "max_diff_lines": cap,
        "auto_enqueue_tier1": bool(policy.enabled_tier1_auto_enqueue),
    }


def verify_gc_enqueue_eligibility(
    cfg: DevKitConfig,
    *,
    base_ref: str = "origin/main",
    policy: EntropyGcPolicy = EntropyGcPolicy(),
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Gate Tier-1 auto-enqueue on kill switch, strict baseline shrink, and explicit policy opt-in."""
    paused, pause_key = is_merge_queue_paused(cfg, env=env)
    shrink_ok, report = verify_strict_shrink(cfg, base_ref=base_ref)
    allow = (not paused) and shrink_ok and bool(policy.enabled_tier1_auto_enqueue)
    return {
        "ok": allow,
        "paused": paused,
        "pause_key": pause_key,
        "shrink_ok": shrink_ok,
        "allow_tier1_enqueue": allow,
        "report": report,
    }
