"""Spec-First DAG validation, contract markers, and lease-aware dispatch planning."""
from __future__ import annotations

from dataclasses import dataclass
import json, re, time
from typing import Any, Sequence

from .leases import LeaseStore, PathLease, normalize_lease_path, paths_overlap

DEVKIT_CONTRACT_PREFIX = "devkit-contract:v1"
_CONTRACT_RE = re.compile(rf"<!--\s*{re.escape(DEVKIT_CONTRACT_PREFIX)}\s*(\{{.*?\}})\s*-->", re.S)


@dataclass(frozen=True)
class SpecCard:
    work_item: str; title: str; allowed_paths: tuple[str, ...]
    depends_on: tuple[str, ...] = (); spec_id: str = ""; skill_fingerprint: str = ""
    tier: str = "Tier-2"; status: str = "blocked"; description: str = ""


def format_devkit_contract_marker(*, allowed_paths: Sequence[str] = (), depends_on: Sequence[str] = (), spec_id: str = "", skill_fingerprint: str = "") -> str:
    payload: dict[str, Any] = {}
    clean_paths = [normalize_lease_path(p) for p in allowed_paths if str(p).strip()]
    clean_deps = [str(d).strip() for d in depends_on if str(d).strip()]
    if clean_paths: payload["allowed_paths"] = clean_paths
    if clean_deps: payload["depends_on"] = clean_deps
    if spec_id.strip(): payload["spec_id"] = spec_id.strip()
    if skill_fingerprint.strip(): payload["skill_fingerprint"] = skill_fingerprint.strip()
    return f"<!-- {DEVKIT_CONTRACT_PREFIX} {json.dumps(payload, ensure_ascii=False, sort_keys=True)} -->" if payload else ""


def parse_devkit_contract_marker(text: str) -> dict[str, Any] | None:
    match = _CONTRACT_RE.search(str(text or ""))
    if not match: return None
    try: data = json.loads(match.group(1))
    except json.JSONDecodeError: return None
    return data if isinstance(data, dict) else None


def validate_spec_dag(cards: Sequence[SpecCard], *, max_depth: int = 4, max_fan_out: int = 8) -> list[str]:
    """Validate bounded acyclic task graph with valid normalized allowed_paths."""
    errors: list[str] = []
    by_id: dict[str, SpecCard] = {}
    for card in cards:
        wid = str(card.work_item or "").strip()
        if not wid or wid in by_id:
            errors.append("empty_work_item" if not wid else f"duplicate_work_item:{wid}")
            continue
        by_id[wid] = card
        if not card.allowed_paths: errors.append(f"missing_allowed_paths:{wid}")
        for raw_path in card.allowed_paths:
            try: normalize_lease_path(raw_path)
            except ValueError: errors.append(f"invalid_allowed_path:{wid}:{raw_path}")
    dependents: dict[str, list[str]] = {wid: [] for wid in by_id}
    for wid, card in by_id.items():
        if len(card.depends_on) > max_fan_out: errors.append(f"fan_in_exceeded:{wid}")
        for dep in card.depends_on:
            if dep == wid or dep not in by_id:
                errors.append(f"self_dependency:{wid}" if dep == wid else f"unknown_dependency:{wid}:{dep}")
            else: dependents[dep].append(wid)
    errors.extend(f"fan_out_exceeded:{wid}" for wid, kids in dependents.items() if len(kids) > max_fan_out)
    state: dict[str, int] = {}; depths: dict[str, int] = {}

    def _visit(node: str) -> int:
        if state.get(node) == 1: errors.append(f"cycle_detected:{node}"); return 0
        if state.get(node) == 2: return depths[node]
        state[node] = 1
        depths[node] = max((_visit(d) for d in by_id[node].depends_on if d in by_id), default=0) + 1
        state[node] = 2
        return depths[node]

    for wid in by_id:
        depth = _visit(wid)
        if depth > max_depth: errors.append(f"max_depth_exceeded:{wid}:{depth}")
    return sorted(dict.fromkeys(errors))


def plan_dag_dispatch(
    cards: Sequence[SpecCard], lease_store: LeaseStore, *,
    completed_items: Sequence[str] = (), active_wip_paths: Sequence[str] = (), active_pr_paths: Sequence[str] = (),
    spec_approved: bool = False, owner: str = "dispatcher", lease_ttl_seconds: int = 3600, now: int | None = None,
) -> dict[str, Any]:
    """Fail-closed DAG dispatcher: requires Spec-Approved and serializes path conflicts."""
    if not spec_approved:
        return {"ok": False, "error": "spec_not_approved", "dispatch": [], "unlocked": [], "blocked": [c.work_item for c in cards], "deferred": []}
    errors = validate_spec_dag(cards)
    if errors: return {"ok": False, "errors": errors, "dispatch": [], "unlocked": [], "blocked": [], "deferred": []}
    now_ts = int(time.time()) if now is None else int(now)
    expires_at = now_ts + max(1, int(lease_ttl_seconds)) if lease_ttl_seconds > 0 else 0
    done = {str(w).strip() for w in completed_items if str(w).strip()}
    ext_paths = (*active_wip_paths, *active_pr_paths)
    dispatch, unlocked, blocked, deferred = [], [], [], []
    for card in cards:
        if card.work_item in done: continue
        missing = [d for d in card.depends_on if d not in done]
        if missing: blocked.append({"work_item": card.work_item, "reason": "waiting_deps", "missing": missing}); continue
        if card.status == "blocked": unlocked.append(card.work_item)
        if any(paths_overlap(p, ext) for p in card.allowed_paths for ext in ext_paths if str(ext).strip()):
            deferred.append({"work_item": card.work_item, "reason": "external_path_conflict"}); continue
        ok, conflicts = lease_store.acquire(PathLease(card.work_item, card.allowed_paths, owner=owner, created_at=now_ts, expires_at=expires_at), now=now_ts)
        dispatch.append(card.work_item) if ok else deferred.append({"work_item": card.work_item, "reason": "lease_conflict", "conflicts": conflicts})
    return {"ok": True, "dispatch": dispatch, "unlocked": unlocked, "blocked": blocked, "deferred": deferred}


def release_merged_leases(lease_store: LeaseStore, work_items: Sequence[str]) -> list[str]:
    """Release leases corresponding to merged Work-Item identifiers."""
    return [wid for wid in (str(w).strip() for w in work_items) if wid and lease_store.release(wid)]
