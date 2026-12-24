"""Read-only RSI advisor: period-over-period Northstar deltas & recurring defect proposals (stdlib-only)."""
from __future__ import annotations

import datetime as dt
import json
import math
from pathlib import Path
import re
from typing import Any, Iterable, Mapping

from . import evolution
from .config import DevKitConfig

_METRIC_KEYS: tuple[str, ...] = (
    "auto_merge_escape_rate_pct",
    "avg_rework_rounds",
    "ci_failure_rate_pct",
    "cost_per_pr_usd",
    "ai_review_fpr_pct",
)
_SKILL_RULES: tuple[tuple[tuple[str, ...], str], ...] = (
    (("review", "sod", "trailer", "vendor", "reviewer"), "two-team-delivery"),
    (("escape", "incident", "revert", "ledger", "rollback"), "incident-evolution"),
    (("conflict", "rebase", "branch", "mr", "pr-"), "github-pr-delivery"),
    (("gate", "test", "ci", "lint", "verify", "coverage", "mypy"), "verify-repo"),
)
_GUARDRAILS: dict[str, bool] = {
    "read_only": True,
    "auto_modify_thresholds": False,
    "auto_relax_baselines": False,
    "auto_merge_tier3": False,
    "llm_judge_scoring": False,
}


def _safe_float(val: Any) -> float | None:
    if isinstance(val, bool) or val is None:
        return None
    try:
        num = float(val)
    except (ValueError, TypeError, OverflowError):
        return None
    return num if math.isfinite(num) else None


def _md_cell(val: Any) -> str:
    txt = " ".join(str("" if val is None else val).replace("\r", " ").replace("\n", " ").split()).replace("\\", "\\\\").replace("`", "'")
    for ch in ("|", "<", ">", "[", "]"): txt = txt.replace(ch, f"\\{ch}")
    return txt
def _slug_ident(defect_class: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", defect_class.lower()).strip("_") or "defect_guard"
def _round_opt(val: float | None) -> float | None:
    if val is None or not math.isfinite(val): return None
    try: return round(val, 4)
    except OverflowError: return None


def load_northstar_snapshot(path: Path) -> dict[str, Any]:
    """Load and validate a Northstar JSON snapshot file without mutating disk."""
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"Invalid Northstar snapshot {path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ValueError(f"Invalid Northstar snapshot {path}: expected JSON object")
    return raw


def _extract_kpis(snap: Mapping[str, Any] | None) -> dict[str, float | None]:
    if not isinstance(snap, Mapping):
        return {k: None for k in _METRIC_KEYS}
    sub = lambda name: snap.get(name) if isinstance(snap.get(name), Mapping) else {}
    kpis, esc, tt, rf, obs = sub("kpis"), sub("auto_merge_escape"), sub("two_team_metrics"), sub("review_feedback"), sub("observability")
    escape_pct = _safe_float(kpis.get("auto_merge_escape_rate_pct"))
    if escape_pct is None:
        escape_pct = _safe_float(esc.get("auto_merge_escape_rate_pct"))
    rework = _safe_float(kpis.get("two_team_avg_rework_rounds"))
    if rework is None:
        rework = _safe_float(tt.get("avg_rework_rounds"))
    ci_fail_pct = _safe_float(kpis.get("ci_failure_rate_pct"))
    if ci_fail_pct is None:
        pass_rate = _safe_float(kpis.get("ci_pipeline_pass_rate"))
        first_pass = _safe_float(kpis.get("first_pass_ci_rate_pct"))
        if pass_rate is not None and 0.0 <= pass_rate <= 1.0:
            ci_fail_pct = round((1.0 - pass_rate) * 100.0, 2)
        elif first_pass is not None and 0.0 <= first_pass <= 100.0:
            ci_fail_pct = round(100.0 - first_pass, 2)
    cost_per_pr = _safe_float(kpis.get("cost_per_pr_usd"))
    if cost_per_pr is None:
        total_cost = _safe_float(kpis.get("observability_total_cost_usd"))
        if total_cost is None:
            total_cost = _safe_float(obs.get("total_cost_usd"))
        denom = _safe_float(kpis.get("merged_mrs"))
        if denom is None or denom <= 0:
            denom = _safe_float(kpis.get("mrs_in_window"))
        if total_cost is not None and denom is not None and denom > 0:
            try: cost_per_pr = _round_opt(total_cost / denom)
            except OverflowError: cost_per_pr = None
    fpr_pct = _safe_float(kpis.get("ai_review_fpr_pct"))
    if fpr_pct is None:
        fpr_pct = _safe_float(rf.get("fpr_pct"))
    return {
        "auto_merge_escape_rate_pct": _round_opt(escape_pct),
        "avg_rework_rounds": _round_opt(rework),
        "ci_failure_rate_pct": _round_opt(ci_fail_pct),
        "cost_per_pr_usd": _round_opt(cost_per_pr),
        "ai_review_fpr_pct": _round_opt(fpr_pct),
    }


def compute_period_deltas(
    current: Mapping[str, Any] | None,
    previous: Mapping[str, Any] | None,
) -> dict[str, dict[str, float | None]]:
    """Compute current/previous/delta values for key Northstar KPIs across two snapshots."""
    cur_map, prev_map = _extract_kpis(current), _extract_kpis(previous)
    out: dict[str, dict[str, float | None]] = {}
    for key in _METRIC_KEYS:
        cv, pv = cur_map[key], prev_map[key]
        try: delta = _round_opt(cv - pv) if (cv is not None and pv is not None) else None
        except OverflowError: delta = None
        out[key] = {"current": cv, "previous": pv, "delta": delta}
    return out
def _pos_int(val: Any, name: str) -> int:
    if isinstance(val, bool): raise ValueError(f"{name} must be >= 1")
    try: iv = int(val)
    except (TypeError, ValueError) as exc: raise ValueError(f"{name} must be >= 1") from exc
    if iv < 1: raise ValueError(f"{name} must be >= 1")
    return iv
def cluster_recurring_defects(
    entries: Iterable[Mapping[str, Any]],
    *,
    min_count: int = 2,
    top_n: int = 5,
) -> dict[str, Any]:
    """Group ledger entries by normalized `defect_class` and return Top-N and recurring clusters."""
    eff_min, eff_top = _pos_int(min_count, "min_count"), _pos_int(top_n, "top_n")
    buckets: dict[str, dict[str, Any]] = {}
    valid, skipped = 0, 0
    for item in entries:
        if not isinstance(item, Mapping):
            skipped += 1
            continue
        try:
            cls = evolution.normalize_defect_class(str(item.get("defect_class") or "").strip())
        except ValueError:
            skipped += 1
            continue
        valid += 1
        b = buckets.setdefault(cls, {"defect_class": cls, "count": 0, "ids": set(), "levels": set(), "gate_paths": set(), "summaries": [], "sources": set()})
        b["count"] += 1
        for field, val in (("ids", item.get("id")), ("levels", item.get("level")), ("sources", item.get("source"))):
            if sval := str(val or "").strip():
                b[field].add(sval)
        gp_raw = item.get("gate_paths")
        if isinstance(gp_raw, (list, tuple)):
            for gp in gp_raw:
                if isinstance(gp, str) and (sgp := gp.strip().replace("\\", "/")):
                    b["gate_paths"].add(sgp)
        summ = " ".join(str(item.get("summary") or "").split())
        if summ and summ not in b["summaries"] and len(b["summaries"]) < 3:
            b["summaries"].append(summ)
    ranked = sorted(
        ({**b, "ids": sorted(b["ids"]), "levels": sorted(b["levels"]), "gate_paths": sorted(b["gate_paths"]), "sources": sorted(b["sources"])} for b in buckets.values()),
        key=lambda c: (-c["count"], c["defect_class"]),
    )
    return {
        "total_entries_scanned": valid,
        "skipped_entries": skipped,
        "min_count": eff_min,
        "top_defect_classes": ranked[:eff_top],
        "recurring_clusters": [c for c in ranked if c["count"] >= eff_min],
    }


def _safe_skills_rel_dir(cfg: DevKitConfig) -> str:
    raw = str(cfg.skills_authority_dir or ".agents/skills").strip().replace("\\", "/")
    p, root = Path(raw), cfg.repo_root.resolve()
    if not raw or p.is_absolute() or ".." in p.parts: return ".agents/skills"
    try: return (raw.strip("/") or ".agents/skills") if (root / p).resolve().is_relative_to(root) else ".agents/skills"
    except OSError: return ".agents/skills"


def _discover_skills(cfg: DevKitConfig) -> dict[str, str]:
    rel_dir = _safe_skills_rel_dir(cfg)
    base = cfg.repo_root / rel_dir
    if not base.is_dir():
        return {}
    return {c.name.lower(): f"{rel_dir}/{c.name}/SKILL.md" for c in sorted(base.iterdir()) if c.is_dir() and (c / "SKILL.md").is_file()}


def _pick_target_skill(defect_class: str, gate_paths: list[str], available: Mapping[str, str], rel_dir: str) -> str:
    hay = " ".join([defect_class, *gate_paths]).lower()
    for keywords, skill in _SKILL_RULES:
        if any(k in hay for k in keywords):
            return available.get(skill, f"{rel_dir}/{skill}/SKILL.md")
    for fallback in ("ai-autopilot", "two-team-delivery", "verify-repo"):
        if fallback in available:
            return available[fallback]
    return f"{rel_dir}/ai-autopilot/SKILL.md"


def build_rsi_advisory(
    cfg: DevKitConfig,
    *,
    current_snapshot: Mapping[str, Any] | None = None,
    previous_snapshot: Mapping[str, Any] | None = None,
    ledger_path: Path | None = None,
    min_count: int = 2,
    top_n: int = 5,
) -> dict[str, Any]:
    """Generate read-only Skill revision and E2 mechanical-gate proposals without modifying any file."""
    eff_ledger = Path(ledger_path) if ledger_path is not None else (cfg.repo_root / cfg.ledger_path)
    entries = evolution.load_ledger_entries(eff_ledger)
    clusters = cluster_recurring_defects(entries, min_count=min_count, top_n=top_n)
    deltas = compute_period_deltas(current_snapshot, previous_snapshot)
    rel_dir = _safe_skills_rel_dir(cfg)
    skills = _discover_skills(cfg)
    proposals: list[dict[str, Any]] = []
    for cl in clusters["recurring_clusters"]:
        cls, ident = cl["defect_class"], _slug_ident(cl["defect_class"])
        sample = cl["summaries"][0] if cl["summaries"] else cls
        gate_path, test_path = f"ai_devkit/gates/{ident}.py", f"tests/test_gate_{ident}.py"
        proposals.append({
            "id": f"RSI-SKILL-{ident.upper()}", "kind": "skill_revision", "defect_class": cls,
            "count": cl["count"], "evidence_ids": cl["ids"],
            "target_skill": _pick_target_skill(cls, cl["gate_paths"], skills, rel_dir),
            "checklist_item": f"Pre-PR guard for `{cls}` ({cl['count']}x): verify {sample}",
        })
        proposals.append({
            "id": f"RSI-GATE-{ident.upper()}", "kind": "e2_mechanical_gate", "defect_class": cls,
            "count": cl["count"], "evidence_ids": cl["ids"], "target_level": "E2",
            "suggested_gate_path": gate_path, "suggested_test_path": test_path,
            "contract_draft": {
                "scope": [gate_path, test_path],
                "io_contract": f"Detect `{cls}` regressions deterministically (exit non-zero with `[AGENT_REPAIR]`).",
                "regression_test_skeleton": f"test_{ident}_blocks_regression_and_allows_clean_repo",
            },
        })
    return {
        "schema": "devkit.rsi_advisory/v1",
        "project": cfg.project_name,
        "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "ledger_path": str(cfg.ledger_path if ledger_path is None else eff_ledger),
        "has_current_snapshot": isinstance(current_snapshot, Mapping),
        "has_previous_snapshot": isinstance(previous_snapshot, Mapping),
        "guardrails": dict(_GUARDRAILS),
        "deltas": deltas,
        "top_defect_classes": clusters["top_defect_classes"],
        "recurring_clusters": clusters["recurring_clusters"],
        "stats": {
            "total_entries_scanned": clusters["total_entries_scanned"],
            "skipped_entries": clusters["skipped_entries"],
            "min_count": clusters["min_count"],
            "proposal_count": len(proposals),
        },
        "proposals": proposals,
    }


def render_rsi_advisory_markdown(report: Mapping[str, Any]) -> str:
    """Render a read-only RSI advisory report as sanitized Markdown."""
    stats = report.get("stats") or {}
    lines = [
        f"# RSI Advisory Report — `{_md_cell(report.get('project', 'repo'))}`", "",
        "> **Read-Only Guardrails**: Proposals only. Never auto-modifies gate thresholds, relaxes baselines, auto-merges Tier-3, or uses LLM-as-judge reward scoring.", "",
        "## Period-over-Period KPI Deltas", "",
        "| Metric | Previous | Current | Delta |", "| :--- | ---: | ---: | ---: |",
    ]
    deltas = report.get("deltas") or {}
    fmt = lambda v: "n/a" if v is None else _md_cell(v)
    for key in _METRIC_KEYS:
        d = deltas.get(key) or {}
        lines.append(f"| `{_md_cell(key)}` | {fmt(d.get('previous'))} | {fmt(d.get('current'))} | {fmt(d.get('delta'))} |")
    lines.extend(["", f"## Top Defect Classes (scanned={_md_cell(stats.get('total_entries_scanned', 0))}, min_count={_md_cell(stats.get('min_count', 2))})", ""])
    top = report.get("top_defect_classes") or []
    if not top:
        lines.append("- None recorded in ledger.")
    else:
        lines.extend(["| Defect Class | Count | Levels | Evidence IDs |", "| :--- | ---: | :--- | :--- |"])
        for c in top:
            lines.append(f"| `{_md_cell(c.get('defect_class'))}` | {_md_cell(c.get('count'))} | {_md_cell(', '.join(c.get('levels') or []))} | {_md_cell(', '.join(c.get('ids') or []))} |")
    lines.extend(["", "## Controlled Evolution Proposals", ""])
    props = report.get("proposals") or []
    if not props:
        lines.append("- No recurring defect clusters reached the proposal threshold.")
    for p in props:
        if p.get("kind") == "skill_revision":
            lines.append(f"- **`{_md_cell(p.get('id'))}`** (Skill Revision → `{_md_cell(p.get('target_skill'))}`, {_md_cell(p.get('count'))}x): {_md_cell(p.get('checklist_item'))}")
        else:
            cd = p.get("contract_draft") or {}
            lines.append(f"- **`{_md_cell(p.get('id'))}`** (E2 Gate Contract → `{_md_cell(p.get('suggested_gate_path'))}`, test `{_md_cell(p.get('suggested_test_path'))}`): {_md_cell(cd.get('io_contract'))} (`{_md_cell(cd.get('regression_test_skeleton'))}`)")
    return "\n".join(lines) + "\n"
