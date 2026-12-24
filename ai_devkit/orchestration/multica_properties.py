"""Multica 0.17.3 typed custom issue properties & workflow handoffs with Markdown fallback (stdlib-only)."""
from __future__ import annotations

import os
import re
from typing import Any, Callable, Mapping
import urllib.error

STRUCTURED_PROPERTY_KEYS: tuple[str, ...] = ("risk_tier", "mr_iid", "work_item", "allowed_paths", "ci_status")
WORKFLOW_STATUSES: tuple[str, ...] = ("todo", "in_progress", "in_review", "blocked", "done", "cancelled")
TERMINAL_WORKFLOW_STATUSES: frozenset[str] = frozenset({"done", "cancelled"})

_FALSY = frozenset({"0", "false", "no", "off"})
_TIER_RE = re.compile(r"(?:tier[-:\s]*)([123])\b", re.I)
_MD_TIER_RE = re.compile(r"(?:\[[xX]\]\s*`?(Tier-[123])`?|(?:Risk\s*Tier|风险分级)[^\n:：]*[:：]\s*`?(Tier-[123])`?)", re.I)
_MD_MR_RE = re.compile(r"(?:<!--\s*(?:gitlab-mr-mirror|github-pr-mirror):[^:]+:(\d+)\s*-->|\[(?:MR\s*!|PR\s*#)(\d+)\])", re.I)
_MD_WORK_RE = re.compile(r"(?:^|\n)\s*(?:[-*]\s*)?(?:\*{0,2})Work-Item(?:\*{0,2})\s*[:：]\s*`?([A-Za-z0-9][A-Za-z0-9._-]*)`?", re.I)
_MD_CI_RE = re.compile(r"流水线\s*`([a-zA-Z0-9_-]+)`")
_MD_CONTRACT_PATHS_RE = re.compile(r"<!--\s*ai-devkit-contract\b[^>]*\ballowed_paths=([^\s;>]+)", re.I)
_MD_SCOPE_PATHS_RE = re.compile(r"允许修改目录\s*/\s*文件[^:：]*[:：]\s*(.+)")
_CI_STATUS_ALIASES = {"failure": "failed", "canceled": "cancelled", "timed_out": "failed"}
_VALID_CI_STATUSES = frozenset({"pending", "running", "passed", "success", "failed", "cancelled", "skipped", "completed"})


def is_typed_properties_enabled(env: Mapping[str, str] | None = None) -> bool:
    """Expand-Contract toggle for emitting Multica 0.17.3 `properties` payloads (default: True)."""
    src = env if env is not None else os.environ
    return str(src.get("AI_DEVKIT_MULTICA_TYPED_PROPERTIES") or "").strip().lower() not in _FALSY


def normalize_risk_tier(val: Any) -> str:
    s = str(val or "").strip()
    if s in ("1", "2", "3"):
        return f"Tier-{s}"
    m = _TIER_RE.search(s) if s else None
    return f"Tier-{m.group(1)}" if m else ""


def normalize_mr_iid(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, int):
        return val if val > 0 else None
    s = str(val).strip().lstrip("!#")
    return int(s) if s.isdigit() and int(s) > 0 else None


def normalize_allowed_paths(val: Any) -> list[str]:
    if val is None:
        return []
    raw_items = [str(x) for x in val] if isinstance(val, (list, tuple, set)) else re.split(r"[\n,;]+", str(val))
    seen: set[str] = set()
    out: list[str] = []
    for item in raw_items:
        cleaned = item.strip().strip("`'\" ")
        if cleaned and " " not in cleaned and cleaned not in seen:
            seen.add(cleaned)
            out.append(cleaned)
    return out


def normalize_ci_status(val: Any) -> str:
    low = _CI_STATUS_ALIASES.get(str(val or "").strip().lower(), str(val or "").strip().lower())
    return low if low in _VALID_CI_STATUSES else ""


def _coerce_property_mapping(raw: Any) -> dict[str, Any]:
    if isinstance(raw, Mapping):
        return {str(k).strip().lower(): v for k, v in raw.items() if str(k).strip()}
    if isinstance(raw, list):
        return {
            str(it.get("key") or it.get("name") or it.get("slug") or "").strip().lower(): it["value"]
            for it in raw
            if isinstance(it, Mapping) and str(it.get("key") or it.get("name") or it.get("slug") or "").strip() and "value" in it
        }
    return {}


def normalize_issue_properties(raw: Any) -> dict[str, Any]:
    """Validate and normalize Multica 0.17.3 structured custom properties."""
    src = _coerce_property_mapping(raw)
    if not src:
        return {}
    out: dict[str, Any] = {}
    if tier := normalize_risk_tier(src.get("risk_tier")):
        out["risk_tier"] = tier
    mr_iid = normalize_mr_iid(src.get("mr_iid") if "mr_iid" in src else src.get("pr_number"))
    if mr_iid is not None:
        out["mr_iid"] = mr_iid
    if wi := str(src.get("work_item") or "").strip():
        out["work_item"] = wi
    if paths := normalize_allowed_paths(src.get("allowed_paths")):
        out["allowed_paths"] = paths
    if ci_st := normalize_ci_status(src.get("ci_status")):
        out["ci_status"] = ci_st
    return out


def build_issue_properties(
    *, risk_tier: Any = "", mr_iid: Any = None, work_item: Any = "", allowed_paths: Any = (), ci_status: Any = ""
) -> dict[str, Any]:
    """Build normalized structured property dict omitting empty/unset keys."""
    return normalize_issue_properties(
        {"risk_tier": risk_tier, "mr_iid": mr_iid, "work_item": work_item, "allowed_paths": allowed_paths, "ci_status": ci_status}
    )


def extract_markdown_properties(issue: Mapping[str, Any], *, work_item_prefix: str = "") -> dict[str, Any]:
    """Expand-Contract fallback: extract structured fields from legacy Markdown issue title/description."""
    desc, title = str(issue.get("description") or ""), str(issue.get("title") or "")
    out: dict[str, Any] = {}
    if m_tier := _MD_TIER_RE.search(desc):
        out["risk_tier"] = normalize_risk_tier(m_tier.group(1) or m_tier.group(2))
    if m_mr := _MD_MR_RE.search(f"{title}\n{desc}"):
        out["mr_iid"] = normalize_mr_iid(m_mr.group(1) or m_mr.group(2))
    if m_wi := _MD_WORK_RE.search(desc):
        out["work_item"] = m_wi.group(1).strip()
    elif ident := str(issue.get("identifier") or "").strip():
        if not work_item_prefix or ident.upper().startswith(f"{work_item_prefix.upper()}-"):
            out["work_item"] = ident.upper()
    if m_cp := _MD_CONTRACT_PATHS_RE.search(desc):
        out["allowed_paths"] = normalize_allowed_paths(m_cp.group(1))
    elif m_sp := _MD_SCOPE_PATHS_RE.search(desc):
        out["allowed_paths"] = normalize_allowed_paths(re.findall(r"`([^`]+)`", m_sp.group(1)))
    if m_ci := _MD_CI_RE.search(desc):
        out["ci_status"] = normalize_ci_status(m_ci.group(1))
    return normalize_issue_properties(out)


def _read_structured_only(issue: Mapping[str, Any] | None) -> dict[str, Any]:
    if not isinstance(issue, Mapping):
        return {}
    for field_name in ("properties", "custom_properties", "property_values"):
        if issue.get(field_name):
            parsed = normalize_issue_properties(issue.get(field_name))
            if parsed:
                return parsed
    return {}


def read_issue_properties(issue: Mapping[str, Any], *, work_item_prefix: str = "") -> dict[str, Any]:
    """Read Multica 0.17.3 structured properties with Expand-Contract Markdown fallback."""
    if not isinstance(issue, Mapping):
        return {}
    return {**extract_markdown_properties(issue, work_item_prefix=work_item_prefix), **_read_structured_only(issue)}


def merge_issue_properties(existing_issue: Mapping[str, Any] | None, updates: Mapping[str, Any]) -> dict[str, Any]:
    """Merge normalized property updates onto existing structured properties without clobbering."""
    return {**_read_structured_only(existing_issue), **normalize_issue_properties(updates)}


def build_workflow_handoff(
    current_status: str, target_status: str, *, ci_status: str = "", risk_tier: str = ""
) -> dict[str, Any]:
    """Compute deterministic Multica 0.17.3 workflow handoff respecting terminal `done` state."""
    cur, tgt = str(current_status or "").strip().lower(), str(target_status or "").strip().lower()
    if cur == "done" and tgt != "done":
        return {"status": "done", "changed": False, "blocked_by_terminal": True, "workflow": {"from": cur, "to": "done"}}
    wf: dict[str, Any] = {"from": cur or "todo", "to": tgt or cur or "todo"}
    if norm_ci := normalize_ci_status(ci_status):
        wf["ci_status"] = norm_ci
    if norm_tier := normalize_risk_tier(risk_tier):
        wf["risk_tier"] = norm_tier
    return {"status": wf["to"], "changed": wf["to"] != cur, "blocked_by_terminal": False, "workflow": wf}


def send_issue_with_property_fallback(
    request_fn: Callable[..., Any], url: str, token: str, ws_id: str, method: str, path: str,
    payload: Mapping[str, Any], *, properties: Mapping[str, Any] | None = None, workflow: Mapping[str, Any] | None = None,
) -> Any:
    """Send Multica issue write with `properties`/`workflow` and seamless 400/422 legacy fallback."""
    base = dict(payload)
    enriched = {**base, **({"properties": dict(properties)} if properties else {}), **({"workflow": dict(workflow)} if workflow else {})}
    try:
        return request_fn(url, token, ws_id, method, path, enriched)
    except urllib.error.HTTPError as exc:
        if (properties or workflow) and exc.code in (400, 422):
            return request_fn(url, token, ws_id, method, path, base)
        raise
