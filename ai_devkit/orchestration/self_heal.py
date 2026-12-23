"""Main-branch red triage, HMAC-signed event emission, and evolution ledger reflow."""
from __future__ import annotations

from dataclasses import dataclass
import fnmatch
import json
import re
import time
from typing import Any, Mapping, Sequence

from ..ci.failure_diagnoser import classify_and_extract_job_failure
from ..ci.mq_safety import is_freeze_on_main_red_enabled
from ..config import DevKitConfig
from ..evolution import record_evolution_entry
from ..multica_kb import publish_report_to_multica
from .contracts import EventEnvelope, sign_hmac_sha256
from .leases import paths_overlap

_SHA_RE = re.compile(r"^[0-9a-f]{7,40}$", re.I)
_TRANSIENT_KEYWORDS: tuple[str, ...] = (
    "etimedout",
    "connection reset",
    "502",
    "503",
    "504",
    "runner lost",
    "rate limit",
    "socket hang up",
    "temporary failure",
)


@dataclass(frozen=True)
class MainRedFailure:
    commit_sha: str
    job_name: str
    trace: str
    changed_paths: tuple[str, ...] = ()
    tier: str = "Tier-2"
    rerun_count: int = 0
    hotfix_round: int = 0
    run_url: str = ""


@dataclass(frozen=True)
class TriageAction:
    action: str
    freeze_non_hotfix: bool
    reason: str
    category: str
    draft_revert: bool = False
    labels: tuple[str, ...] = ()
    detail: str = ""


def _touches_tier3(changed_paths: Sequence[str], patterns: Sequence[str]) -> str:
    for raw_path in changed_paths:
        path_low = str(raw_path or "").strip().replace("\\", "/").lower()
        for raw_pat in patterns:
            pat_low = str(raw_pat or "").strip().replace("\\", "/").lower()
            if pat_low and (pat_low in path_low or fnmatch.fnmatch(path_low, pat_low)):
                return raw_path
    return ""


def _all_preauthorized(changed_paths: Sequence[str], preauthorized: Sequence[str]) -> bool:
    clean_changed = [p for p in changed_paths if str(p or "").strip()]
    clean_allowed = [p for p in preauthorized if str(p or "").strip()]
    if not (clean_changed and clean_allowed):
        return False
    return all(any(paths_overlap(cp, ap) for ap in clean_allowed) for cp in clean_changed)


def triage_main_red(
    cfg: DevKitConfig,
    failure: MainRedFailure,
    *,
    preauthorized_paths: Sequence[str] = (),
    max_hotfix_rounds: int = 2,
    env: Mapping[str, str] | None = None,
) -> TriageAction:
    """Classify a main-branch CI failure into a bounded, fail-closed remediation action."""
    freeze = is_freeze_on_main_red_enabled(cfg, env=env)
    diag = classify_and_extract_job_failure(
        failure.job_name,
        failure.trace,
        job_url=failure.run_url,
        target_branch=cfg.default_branch,
    )
    category = str(diag.get("category") or "unknown")
    hit = _touches_tier3(failure.changed_paths, cfg.tier3_patterns)
    if str(failure.tier or "").strip().upper() == "TIER-3" or hit:
        detail = f"tier3_path:{hit}" if hit else "tier3_label"
        return TriageAction("escalate_human", freeze, "tier3_requires_human", category, detail=detail)

    blob_low = str(failure.trace or "").lower()
    if failure.rerun_count < 1 and any(k in blob_low for k in _TRANSIENT_KEYWORDS):
        return TriageAction("rerun_once", freeze, "transient_infra_flake", category)

    sha = str(failure.commit_sha or "").strip()
    if _SHA_RE.match(sha):
        if _all_preauthorized(failure.changed_paths, preauthorized_paths) and failure.hotfix_round < max(0, int(max_hotfix_rounds)):
            return TriageAction("dispatch_hotfix", freeze, "preauthorized_low_risk_hotfix", category, labels=("ci:hotfix",))
        return TriageAction("open_draft_revert", freeze, "deterministic_regression", category, draft_revert=True, labels=("revert",))

    return TriageAction("escalate_human", freeze, "unknown_or_exhausted", category)


def build_signed_event_request(
    event: EventEnvelope,
    *,
    secret: str = "",
    now: int | None = None,
) -> tuple[dict[str, str], bytes]:
    """Serialize an EventEnvelope deterministically and attach HMAC-SHA256 headers when secret is set."""
    ts = str(int(time.time()) if now is None else int(now))
    body = json.dumps(event.to_dict(), ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    headers = {"Content-Type": "application/json", "X-DevKit-Timestamp": ts}
    if secret:
        headers["X-DevKit-Signature-256"] = sign_hmac_sha256(secret, ts, body)
    return headers, body


def reflow_evolution_event(
    cfg: DevKitConfig,
    *,
    defect_class: str,
    summary: str,
    source: str = "human-veto",
    level: str = "E2",
    gate_paths: Sequence[str] = (),
    pr_ref: str = "",
    work_item: str = "",
    dry_run: bool = False,
    publish_kb: bool = False,
    allow_missing_paths: bool = False,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Deduplicate an intercept/veto/rollback event into the evolution ledger and optional Multica KB."""
    res = record_evolution_entry(
        cfg,
        defect_class=defect_class,
        summary=summary,
        level=level,
        gate_paths=gate_paths,
        source=source,
        pr_ref=pr_ref,
        work_item=work_item,
        allow_missing_paths=allow_missing_paths,
        dry_run=dry_run,
    )
    if publish_kb and not dry_run and res.get("ok"):
        url, ws_id, tok = cfg.resolve_multica_auth(env)
        if url and ws_id and tok:
            title = f"[Evolution] {defect_class}: {summary[:60]}"
            body = f"- **Source**: `{source}`\n- **Level**: `{level}`\n- **Summary**: {summary}\n"
            res["kb"] = publish_report_to_multica(cfg, title=title, markdown_body=body, env=env)
        else:
            res["kb"] = {"ok": False, "skipped": True, "reason": "kb_skipped"}
    return res
