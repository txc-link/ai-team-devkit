"""5 North-Star AI Engineering KPIs Weekly Digest Generator (GitLab + GitHub + real KPI #3)."""
from __future__ import annotations

import datetime as dt
import json
import math
import re
import statistics
from typing import Any, Mapping
import urllib.request

from ..config import DevKitConfig
from ..forge.github import GitHubClient
from ..forge.gitlab import gitlab_get_paginated, gitlab_request
from ..gates.two_team_sod import (
    TRAILER_REVIEWER_RE,
    TRAILER_VERDICT_RE,
    VALID_REVIEW_VERDICTS,
    clean_meta_value,
    is_placeholder,
)
from ..telemetry import backfill_review_scores, backfill_two_team_metrics, load_observability_summary, normalize_observability_summary, _safe_tag
from .entropy_gc import count_baseline_items, summarize_debt_inventory
from .northstar_escape import (
    compute_auto_merge_escape_metrics,
    is_auto_merged_candidate,
    is_revert_or_hotfix_pr,
    post_northstar_gitlab_issue as _post_northstar_gitlab_issue,
    post_risk_advisory_github_issue,
    post_risk_advisory_gitlab_issue,
    render_escape_markdown_section,
)
from .review_feedback import collect_ai_review_feedback, collect_ai_review_feedback_github

_FIX_DISPATCH_COMMENT_RE = re.compile(r"<!--\s*(?:ai-devkit-fix-(?:review|dispatch)|[a-z0-9_-]+-fix-review):", re.I)


def _gitlab_get(api: str, token: str, path: str) -> Any:
    return gitlab_request(api, token, path, timeout=15)


def _parse_iso(ts: str | None) -> dt.datetime | None:
    if not ts:
        return None
    try:
        parsed = dt.datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        return parsed.replace(tzinfo=dt.timezone.utc) if parsed.tzinfo is None else parsed
    except ValueError:
        return None


def _baseline_snapshot(cfg: DevKitConfig) -> dict[str, int]:
    bdir = cfg.repo_root / cfg.baselines_dir
    if not bdir.is_dir():
        return {
            "py_undefined_symbol_files": 0,
            "py_max_scc_size": 0,
            "broken_doc_links": 0,
            "oversized_files": 0,
        }

    def _load(name: str) -> dict[str, Any]:
        p = bdir / name
        if not p.is_file():
            return {}
        try:
            loaded = json.loads(p.read_text(encoding="utf-8"))
            return loaded if isinstance(loaded, dict) else {}
        except Exception:
            return {}

    undef = _load("py-undefined-symbols-baseline.json")
    cyc = _load("py-cycles-baseline.json")
    hyg = _load("repo-hygiene-baseline.json")
    sizes = _load("file-sizes-baseline.json")
    snap: dict[str, int] = {
        "py_undefined_symbol_files": len(undef.get("files") or {}),
        "py_max_scc_size": int(cyc.get("max_scc_size") or 0),
        "broken_doc_links": len(hyg.get("broken_doc_links") or []),
        "oversized_files": len(sizes.get("oversized_files") or sizes.get("files") or []),
    }
    known = {
        "py-undefined-symbols-baseline.json",
        "py-cycles-baseline.json",
        "repo-hygiene-baseline.json",
        "file-sizes-baseline.json",
        "reachability-baseline.json",
    }
    reach_path = bdir / "reachability-baseline.json"
    if reach_path.is_file():
        reach = _load("reachability-baseline.json")
        if isinstance(reach.get("unreachable_count"), int):
            snap["reachability"] = int(reach["unreachable_count"])
        else:
            snap["reachability"] = len(reach.get("unreachable") or [])
    for fp in sorted(bdir.glob("*.json")):
        if fp.name in known:
            continue
        key = fp.stem.removesuffix("-baseline").replace("-", "_")
        snap[key] = count_baseline_items(_load(fp.name))
    return snap


def probe_langfuse_health(url: str) -> str:
    base = str(url or "").strip().rstrip("/")
    if not base:
        return "not_configured"
    try:
        with urllib.request.urlopen(f"{base}/api/public/health", timeout=4) as resp:
            body = json.loads(resp.read().decode("utf-8"))
            if isinstance(body, dict):
                return f"{body.get('status', 'OK')} (v{body.get('version', '?')})"
            return "OK"
    except Exception as exc:
        return f"unreachable ({exc})"


def _compute_first_pass_rate(items: list[dict[str, Any]], *, sha_key: str, status_fn: Any) -> tuple[float | None, int]:
    first_by_sha: dict[str, dict[str, Any]] = {}
    for entry in sorted(items, key=lambda x: int(x.get("id") or 0)):
        sha = str(entry.get(sha_key) or entry.get("id") or "")
        if sha and sha not in first_by_sha:
            first_by_sha[sha] = entry
    total = len(first_by_sha)
    passed = sum(1 for entry in first_by_sha.values() if status_fn(entry))
    return (round((passed / total) * 100.0, 1) if total else None), total


def _compute_wait_hours(items: list[dict[str, Any]], now: dt.datetime) -> float:
    waits: list[float] = []
    for it in items:
        created = _parse_iso(it.get("created_at"))
        merged = _parse_iso(it.get("merged_at"))
        end = merged if (it.get("state") == "merged" or merged is not None) else now
        if created and end:
            waits.append(round(max(0.0, (end - created).total_seconds()) / 3600.0, 2))
    return round(statistics.median(waits), 2) if waits else 0.0


def _compute_ci_run_trends(
    items: list[dict[str, Any]],
    *,
    sha_key: str,
    start_keys: tuple[str, ...] = ("run_started_at", "created_at"),
    end_keys: tuple[str, ...] = ("updated_at", "finished_at"),
    duration_key: str = "duration",
) -> dict[str, Any]:
    """Compute CI duration median/P95 (seconds) and SHA retry rate from workflow/pipeline runs."""
    durs: list[float] = []
    sha_runs: dict[str, int] = {}
    sha_retried: set[str] = set()
    for it in items:
        if not isinstance(it, Mapping):
            continue
        raw_dur = it.get(duration_key)
        dur_f: float | None = None
        if isinstance(raw_dur, (int, float)) and not isinstance(raw_dur, bool):
            try:
                dur_f = float(raw_dur) if math.isfinite(float(raw_dur)) and 0.0 <= float(raw_dur) <= 1e15 else None
            except OverflowError:
                dur_f = None
        if dur_f is not None:
            durs.append(dur_f)
        else:
            t0 = next((p for k in start_keys if (p := _parse_iso(it.get(k))) is not None), None)
            t1 = next((p for k in end_keys if (p := _parse_iso(it.get(k))) is not None), None)
            if t0 is not None and t1 is not None and t1 >= t0:
                durs.append((t1 - t0).total_seconds())
        sha = str(it.get(sha_key) or "").strip()
        if sha:
            sha_runs[sha] = sha_runs.get(sha, 0) + 1
            att = it.get("run_attempt")
            if isinstance(att, int) and not isinstance(att, bool) and att > 1:
                sha_retried.add(sha)
    s_durs = sorted(durs)
    unique_shas = len(sha_runs)
    retried_shas = len(sha_retried | {s for s, c in sha_runs.items() if c > 1})
    retry_runs = sum(max(0, c - 1) for c in sha_runs.values())
    return {
        "duration_median_s": round(statistics.median(s_durs), 1) if s_durs else None,
        "duration_p95_s": round(s_durs[max(0, math.ceil(0.95 * len(s_durs)) - 1)], 1) if s_durs else None,
        "unique_shas": unique_shas,
        "retried_shas": retried_shas,
        "retry_runs": retry_runs,
        "retry_rate_pct": round((retried_shas / unique_shas) * 100.0, 1) if unique_shas else None,
    }


def count_ledger_incidents(cfg: DevKitConfig, *, days: int = 7) -> dict[str, Any]:
    ledger = cfg.repo_root / cfg.ledger_path
    total = 0
    recent = 0
    recent_rules: list[str] = []
    cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)
    if ledger.is_file():
        for raw in ledger.read_text(encoding="utf-8").splitlines():
            if not raw.strip():
                continue
            try:
                entry = json.loads(raw)
            except json.JSONDecodeError:
                continue
            total += 1
            ts = _parse_iso(str(entry.get("date") or entry.get("created_at") or ""))
            if ts is not None and ts >= cutoff:
                recent += 1
                summary = re.sub(r"\s+", " ", str(entry.get("summary") or entry.get("defect_class") or "")).strip().lstrip("#-*` ")
                eid = re.sub(r"\s+", " ", str(entry.get("id") or "EVO")).strip()
                if summary:
                    recent_rules.append(f"{eid}: {summary[:80]}")
    return {"total_entries": total, "recent_entries": recent, "recent_rules": recent_rules[-5:]}


def _parse_body_two_team(text: str) -> tuple[str, str]:
    body = text or ""
    rev_m = TRAILER_REVIEWER_RE.search(body)
    ver_m = TRAILER_VERDICT_RE.search(body)
    reviewer = clean_meta_value(rev_m.group(1)) if rev_m else ""
    verdict = clean_meta_value(ver_m.group(1)).upper() if ver_m else ""
    if is_placeholder(reviewer):
        reviewer = ""
    if is_placeholder(verdict) or verdict not in VALID_REVIEW_VERDICTS:
        verdict = ""
    return reviewer, verdict


def compute_two_team_metrics(
    records: list[dict[str, Any]],
    *,
    kpi3_tp: int = 0,
    escaped_incidents: int = 0,
) -> dict[str, Any]:
    """Compute first-pass approval rate, avg rework rounds & P1 interception rate."""
    normalized: list[dict[str, Any]] = []
    first_pass_approved = 0
    total_rework = 0
    prs_with_p1 = 0
    sum_p1 = 0
    for rec in records:
        if not isinstance(rec, Mapping):
            continue
        verdict = str(rec.get("verdict") or "").strip().upper()
        rework = max(0, int(rec.get("rework_rounds") or 0))
        approved = (verdict == "APPROVE") or bool(rec.get("approved"))
        first_pass = bool(rec["first_pass_approved"]) if "first_pass_approved" in rec else (approved and rework == 0)
        raw_p1 = rec.get("p1_intercepted") if rec.get("p1_intercepted") is not None else rec.get("p1_count")
        p1 = max(0, int(raw_p1 or 0))
        first_pass_approved += 1 if first_pass else 0
        total_rework += rework
        if p1 > 0:
            prs_with_p1 += 1
        sum_p1 += p1
        normalized.append(
            {
                **dict(rec),
                "verdict": verdict,
                "rework_rounds": rework,
                "first_pass_approved": first_pass,
                "p1_intercepted": p1,
            }
        )
    reviewed = len(normalized)
    p1_intercepted = max(sum_p1, max(0, int(kpi3_tp or 0)))
    p1_escaped = max(0, int(escaped_incidents or 0))
    p1_denom = p1_intercepted + p1_escaped
    return {
        "reviewed_prs": reviewed,
        "first_pass_approved": first_pass_approved,
        "first_pass_approval_rate_pct": round((first_pass_approved / reviewed) * 100.0, 1) if reviewed else None,
        "total_rework_rounds": total_rework,
        "avg_rework_rounds": round(total_rework / reviewed, 2) if reviewed else None,
        "prs_with_p1": prs_with_p1,
        "p1_intercepted": p1_intercepted,
        "p1_escaped": p1_escaped,
        "p1_interception_rate_pct": round((p1_intercepted / p1_denom) * 100.0, 1) if p1_denom else None,
        "records": normalized,
    }


def collect_two_team_records_github(
    gh: Any,
    prs: list[dict[str, Any]],
    *,
    kpi3_items: list[dict[str, Any]] | None = None,
    max_prs: int = 25,
) -> list[dict[str, Any]]:
    """Extract two-team review records from GitHub PR bodies, reviews & fix-dispatch comments."""
    p1_by_pr: dict[int, int] = {}
    for item in kpi3_items or []:
        if not isinstance(item, Mapping) or item.get("verdict") == "fp":
            continue
        pnum = item.get("pr_number")
        if pnum is not None:
            p1_by_pr[int(pnum)] = p1_by_pr.get(int(pnum), 0) + 1

    records: list[dict[str, Any]] = []
    for pr in prs[:max_prs]:
        if not isinstance(pr, Mapping):
            continue
        raw_num = pr.get("number")
        if raw_num is None:
            continue
        num = int(raw_num)
        reviewer, verdict = _parse_body_two_team(str(pr.get("body") or pr.get("description") or ""))
        p1_cnt = p1_by_pr.get(num, 0)
        if not (reviewer or verdict or p1_cnt > 0):
            continue
        rework = 0
        if hasattr(gh, "list_pr_reviews"):
            try:
                reviews = gh.list_pr_reviews(num) or []
            except Exception:
                reviews = []
            for rv in reviews if isinstance(reviews, list) else []:
                if not isinstance(rv, Mapping):
                    continue
                st = str(rv.get("state") or "").upper()
                _, rv_verdict = _parse_body_two_team(str(rv.get("body") or ""))
                if st == "CHANGES_REQUESTED" or (rv_verdict and rv_verdict != "APPROVE"):
                    rework += 1
        if hasattr(gh, "list_issue_comments"):
            try:
                comments = gh.list_issue_comments(num) or []
            except Exception:
                comments = []
            for cm in comments if isinstance(comments, list) else []:
                if not isinstance(cm, Mapping):
                    continue
                cbody = str(cm.get("body") or "")
                _, cm_verdict = _parse_body_two_team(cbody)
                if _FIX_DISPATCH_COMMENT_RE.search(cbody) or (cm_verdict and cm_verdict != "APPROVE"):
                    rework += 1
        if verdict in ("MINOR_REVISION", "MAJOR_REVISION", "REJECT"):
            rework = max(rework, 1)
        records.append(
            {
                "pr_number": num,
                "reviewer": reviewer,
                "verdict": verdict,
                "rework_rounds": rework,
                "p1_intercepted": p1_cnt,
            }
        )
    return records


def collect_two_team_records_gitlab(
    gitlab_get: Any,
    project_id: str,
    mrs: list[dict[str, Any]],
    *,
    kpi3_items: list[dict[str, Any]] | None = None,
    max_mrs: int = 25,
) -> list[dict[str, Any]]:
    """Extract two-team review records from GitLab MR descriptions & notes."""
    p1_by_mr: dict[int, int] = {}
    for item in kpi3_items or []:
        if not isinstance(item, Mapping) or item.get("verdict") == "fp":
            continue
        mid = item.get("mr_iid")
        if mid is not None:
            p1_by_mr[int(mid)] = p1_by_mr.get(int(mid), 0) + 1

    records: list[dict[str, Any]] = []
    for mr in mrs[:max_mrs]:
        if not isinstance(mr, Mapping):
            continue
        raw_iid = mr.get("iid")
        if raw_iid is None:
            continue
        iid = int(raw_iid)
        reviewer, verdict = _parse_body_two_team(str(mr.get("description") or ""))
        p1_cnt = p1_by_mr.get(iid, 0)
        if not (reviewer or verdict or p1_cnt > 0):
            continue
        rework = 0
        if reviewer or verdict:
            try:
                notes = gitlab_get(f"projects/{project_id}/merge_requests/{iid}/notes?per_page=100") or []
            except Exception:
                notes = []
            for note in notes if isinstance(notes, list) else []:
                if not isinstance(note, Mapping) or note.get("system"):
                    continue
                nbody = str(note.get("body") or "")
                _, n_verdict = _parse_body_two_team(nbody)
                if _FIX_DISPATCH_COMMENT_RE.search(nbody) or (n_verdict and n_verdict != "APPROVE"):
                    rework += 1
        if verdict in ("MINOR_REVISION", "MAJOR_REVISION", "REJECT"):
            rework = max(rework, 1)
        records.append(
            {
                "mr_iid": iid,
                "reviewer": reviewer,
                "verdict": verdict,
                "rework_rounds": rework,
                "p1_intercepted": p1_cnt,
            }
        )
    return records


def build_weekly_digest(
    cfg: DevKitConfig,
    *,
    days: int = 7,
    forge: str = "auto",
    offline: bool = False,
    api_url: str = "",
    project_id: str = "",
    repo_slug: str = "",
    langfuse_url: str = "",
    env: Mapping[str, str] | None = None,
    sync_telemetry: bool = True,
    two_team_records: list[dict[str, Any]] | None = None,
    merged_items: list[dict[str, Any]] | None = None,
    observability: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    eff_forge = cfg.detect_forge(explicit="" if forge == "auto" else forge, env=env)
    now = dt.datetime.now(dt.timezone.utc)
    cutoff = now - dt.timedelta(days=days)
    mrs_in_window = 0
    merged_mrs = 0
    pipeline_total = 0
    pipeline_success = 0
    first_pass_rate: float | None = None
    first_pass_samples = 0
    median_wait_h = 0.0
    forge_status = "offline-mode" if offline else "not_configured"
    eff_lf_url = (langfuse_url or cfg.langfuse_url or "").strip()
    lf_status = "offline-skipped" if offline else probe_langfuse_health(eff_lf_url)
    kpi3: dict[str, Any] = {
        "adoption_rate_pct": None, "fpr_pct": None, "fpr_alert": False,
        "tp": 0, "fp": 0, "pending": 0, "total_inline_p1": 0, "fp_hotspots": [], "items": [],
    }
    collected_two_team: list[dict[str, Any]] = []
    collected_merged: list[dict[str, Any]] = []
    ci_trends: dict[str, Any] = _compute_ci_run_trends([], sha_key="sha")
    telemetry_repo = repo_slug or cfg.github_repo or cfg.project_name

    if not offline and eff_forge == "github":
        cfg_api, cfg_repo, gh_tok = cfg.resolve_github_auth(env)
        eff_api = (api_url or cfg_api).rstrip("/")
        eff_repo = (repo_slug or cfg_repo).strip("/")
        telemetry_repo = eff_repo or telemetry_repo
        if eff_repo and gh_tok:
            try:
                gh = GitHubClient(eff_repo, gh_tok, api_url=eff_api)
                all_prs = gh.list_pull_requests(state="all", max_pages=2, sort="updated", direction="desc")
                recent_prs = [p for p in all_prs if (_parse_iso(p.get("created_at")) or now) >= cutoff]
                recent_merged = [
                    p for p in all_prs
                    if p.get("merged_at") and (_parse_iso(p.get("merged_at")) or dt.datetime.min.replace(tzinfo=dt.timezone.utc)) >= cutoff
                ]
                mrs_in_window = len(recent_prs)
                merged_mrs = len(recent_merged)
                collected_merged = recent_merged
                median_wait_h = _compute_wait_hours(recent_prs, now)
                runs = gh.list_workflow_runs(per_page=100)
                recent_runs = [
                    r for r in runs
                    if str(r.get("status") or "").lower() == "completed" and (_parse_iso(r.get("created_at")) or now) >= cutoff
                ]
                pipeline_total = len(recent_runs)
                pipeline_success = sum(1 for r in recent_runs if str(r.get("conclusion") or "").lower() == "success")
                first_pass_rate, first_pass_samples = _compute_first_pass_rate(
                    recent_runs,
                    sha_key="head_sha",
                    status_fn=lambda r: str(r.get("conclusion") or "").lower() == "success",
                )
                ci_trends = _compute_ci_run_trends(recent_runs, sha_key="head_sha")
                kpi3 = collect_ai_review_feedback_github(gh, recent_merged or recent_prs)
                if two_team_records is None:
                    collected_two_team = collect_two_team_records_github(
                        gh, recent_merged or recent_prs, kpi3_items=kpi3.get("items") or []
                    )
                forge_status = "ok"
            except Exception as exc:
                forge_status = str(exc)
    elif not offline:
        cfg_api, cfg_proj, tok = cfg.resolve_gitlab_auth(env)
        eff_api = (api_url or cfg_api).rstrip("/")
        eff_proj = str(project_id or cfg_proj).strip()
        if eff_api and eff_proj and tok:
            since = cutoff.isoformat()
            try:
                all_mrs = gitlab_get_paginated(
                    eff_api, tok, f"projects/{eff_proj}/merge_requests?state=all&updated_after={since}", per_page=100, max_pages=3
                )
                recent_mrs = [m for m in all_mrs if (_parse_iso(m.get("created_at")) or now) >= cutoff]
                recent_merged = [
                    m for m in all_mrs
                    if m.get("state") == "merged" and (_parse_iso(m.get("merged_at") or m.get("updated_at")) or now) >= cutoff
                ]
                mrs_in_window = len(recent_mrs)
                merged_mrs = len(recent_merged)
                collected_merged = recent_merged
                median_wait_h = _compute_wait_hours(recent_mrs, now)
                pipes = gitlab_get_paginated(
                    eff_api, tok, f"projects/{eff_proj}/pipelines?updated_after={since}", per_page=100, max_pages=3
                )
                recent_pipes = [p for p in pipes if (_parse_iso(p.get("created_at")) or now) >= cutoff]
                pipeline_total = len(recent_pipes)
                pipeline_success = sum(1 for p in recent_pipes if str(p.get("status") or "").lower() == "success")
                first_pass_rate, first_pass_samples = _compute_first_pass_rate(
                    recent_pipes,
                    sha_key="sha",
                    status_fn=lambda p: str(p.get("status") or "").lower() == "success",
                )
                ci_trends = _compute_ci_run_trends(recent_pipes, sha_key="sha")
                kpi3 = collect_ai_review_feedback(lambda path: _gitlab_get(eff_api, tok, path), eff_proj, recent_merged or recent_mrs)
                if two_team_records is None:
                    collected_two_team = collect_two_team_records_gitlab(
                        lambda path: _gitlab_get(eff_api, tok, path),
                        eff_proj,
                        recent_merged or recent_mrs,
                        kpi3_items=kpi3.get("items") or [],
                    )
                forge_status = "ok"
            except Exception as exc:
                forge_status = str(exc)

    debt = summarize_debt_inventory(cfg)
    baselines = _baseline_snapshot(cfg)
    incidents = count_ledger_incidents(cfg, days=days)
    obs = normalize_observability_summary(observability, "injected") if observability is not None else load_observability_summary(cfg, offline=offline, env=env)
    ci_trends = {
        **ci_trends,
        "duration_median_s": ci_trends["duration_median_s"] if ci_trends["duration_median_s"] is not None else obs.get("ci_duration_median_s"),
        "duration_p95_s": ci_trends["duration_p95_s"] if ci_trends["duration_p95_s"] is not None else obs.get("ci_duration_p95_s"),
        "retry_rate_pct": ci_trends["retry_rate_pct"] if ci_trends["retry_rate_pct"] is not None else obs.get("ci_retry_rate_pct"),
    }
    eff_two_team_records = two_team_records if two_team_records is not None else collected_two_team
    two_team_metrics = compute_two_team_metrics(
        eff_two_team_records,
        kpi3_tp=int(kpi3.get("tp") or 0),
        escaped_incidents=incidents["recent_entries"],
    )
    pass_rate = round(pipeline_success / pipeline_total, 4) if pipeline_total else None
    merge_rate_pct = round((merged_mrs / mrs_in_window) * 100.0, 1) if mrs_in_window else None
    eff_merged_items = merged_items if merged_items is not None else collected_merged
    auto_merge_escape = compute_auto_merge_escape_metrics(
        eff_merged_items,
        max_escape_rate_pct=float(getattr(cfg, "northstar_max_escape_rate_pct", 5.0) or 5.0),
        fpr_pct=kpi3.get("fpr_pct"),
        first_pass_ci_rate_pct=first_pass_rate,
        escape_window_days=days,
    )
    telemetry_scores = (
        backfill_review_scores(cfg, kpi3, repo=telemetry_repo, env=env)
        if (sync_telemetry and not offline)
        else {"enabled": False, "attempted": 0, "sent": 0, "failed": 0}
    )
    telemetry_two_team = (
        backfill_two_team_metrics(
            cfg,
            two_team_metrics,
            repo=telemetry_repo,
            window_days=days,
            week_key=now.isoformat(timespec="seconds")[:10],
            env=env,
        )
        if (sync_telemetry and not offline)
        else {"enabled": False, "attempted": 0, "sent": 0, "failed": 0}
    )

    return {
        "project": cfg.project_name,
        "forge": eff_forge,
        "forge_status": forge_status,
        "langfuse_status": lf_status,
        "window_days": days,
        "generated_at": now.isoformat(timespec="seconds"),
        "kpis": {
            "mrs_in_window": mrs_in_window,
            "merged_mrs": merged_mrs,
            "merge_rate_pct": merge_rate_pct,
            "ci_pipeline_total": pipeline_total,
            "ci_pipeline_pass_rate": pass_rate,
            "first_pass_ci_rate_pct": first_pass_rate,
            "first_pass_sample_shas": first_pass_samples,
            "ai_review_adoption_rate_pct": kpi3.get("adoption_rate_pct"),
            "ai_review_fpr_pct": kpi3.get("fpr_pct"),
            "ai_review_fpr_alert": bool(kpi3.get("fpr_alert")),
            "ai_review_tp": int(kpi3.get("tp") or 0),
            "ai_review_fp": int(kpi3.get("fp") or 0),
            "ai_review_pending": int(kpi3.get("pending") or 0),
            "two_team_reviewed_prs": two_team_metrics["reviewed_prs"],
            "two_team_first_pass_approval_rate_pct": two_team_metrics["first_pass_approval_rate_pct"],
            "two_team_avg_rework_rounds": two_team_metrics["avg_rework_rounds"],
            "two_team_p1_interception_rate_pct": two_team_metrics["p1_interception_rate_pct"],
            "auto_merged_prs": auto_merge_escape["auto_merged_prs"],
            "auto_merge_escaped_prs": auto_merge_escape["auto_merge_escaped_prs"],
            "auto_merge_escape_rate_pct": auto_merge_escape["auto_merge_escape_rate_pct"],
            "queue_lead_time_median_hours": auto_merge_escape["queue_lead_time_median_hours"],
            "auto_merge_downgrade_recommended": auto_merge_escape["downgrade_recommended"],
            "median_review_wait_hours": median_wait_h,
            "ci_duration_median_s": ci_trends["duration_median_s"],
            "ci_duration_p95_s": ci_trends["duration_p95_s"],
            "ci_retry_rate_pct": ci_trends["retry_rate_pct"],
            "observability_total_cost_usd": obs.get("total_cost_usd"),
            "observability_total_tokens": obs.get("total_tokens"),
            "escaped_incidents_recent": incidents["recent_entries"],
            "evolution_ledger_total": incidents["total_entries"],
            "remaining_debt_classes": len(debt),
            "baselines": baselines,
        },
        "baselines": baselines,
        "ci_trends": ci_trends,
        "observability": obs,
        "recent_evolution_rules": incidents["recent_rules"],
        "review_feedback": kpi3,
        "two_team_metrics": two_team_metrics,
        "auto_merge_escape": auto_merge_escape,
        "telemetry_scores": telemetry_scores,
        "telemetry_two_team": telemetry_two_team,
        "debt_inventory": debt,
    }


def render_weekly_markdown(digest: dict[str, Any]) -> str:
    k = digest.get("kpis") or {}
    rate = f"{k['ci_pipeline_pass_rate'] * 100:.1f}%" if k.get("ci_pipeline_pass_rate") is not None else "N/A (offline)"
    fp_rate = f"{k['first_pass_ci_rate_pct']:.1f}%" if k.get("first_pass_ci_rate_pct") is not None else "N/A"
    fp_samples = int(k.get("first_pass_sample_shas") or 0)
    mrs_total = k.get("mrs_in_window")
    merge_rate = f"{k['merge_rate_pct']:.1f}%" if k.get("merge_rate_pct") is not None else "N/A"
    mr_cell = (
        f"**{k.get('merged_mrs', 0)}/{mrs_total}** ({merge_rate})"
        if mrs_total is not None
        else f"**{k.get('merged_mrs', 0)}**"
    )
    adopt = f"{k['ai_review_adoption_rate_pct']:.1f}%" if k.get("ai_review_adoption_rate_pct") is not None else "N/A"
    fpr = f"{k['ai_review_fpr_pct']:.1f}%" if k.get("ai_review_fpr_pct") is not None else "N/A"
    fpr_badge = " 🚨 超过 15% 红线" if k.get("ai_review_fpr_alert") else ""
    wait_h = k.get("median_review_wait_hours")
    wait_cell = f"**{wait_h:.2f} h**" if isinstance(wait_h, (int, float)) else "N/A"
    tt = digest.get("two_team_metrics") or {}
    tt_fp_val = k.get("two_team_first_pass_approval_rate_pct")
    if tt_fp_val is None:
        tt_fp_val = tt.get("first_pass_approval_rate_pct")
    tt_rw_val = k.get("two_team_avg_rework_rounds")
    if tt_rw_val is None:
        tt_rw_val = tt.get("avg_rework_rounds")
    tt_p1_val = k.get("two_team_p1_interception_rate_pct")
    if tt_p1_val is None:
        tt_p1_val = tt.get("p1_interception_rate_pct")
    tt_fp_cell = f"**{tt_fp_val:.1f}%**" if isinstance(tt_fp_val, (int, float)) else "N/A"
    tt_rw_cell = f"**{tt_rw_val:.2f}**" if isinstance(tt_rw_val, (int, float)) else "N/A"
    tt_p1_cell = f"**{tt_p1_val:.1f}%**" if isinstance(tt_p1_val, (int, float)) else "N/A"
    esc_obj = digest.get("auto_merge_escape") or {}
    esc_rate_val = k.get("auto_merge_escape_rate_pct")
    if esc_rate_val is None:
        esc_rate_val = esc_obj.get("auto_merge_escape_rate_pct")
    esc_cell = (
        f"**{esc_rate_val:.1f}%** ({int(k.get('auto_merge_escaped_prs') or esc_obj.get('auto_merge_escaped_prs') or 0)}/{int(k.get('auto_merged_prs') or esc_obj.get('auto_merged_prs') or 0)})"
        if isinstance(esc_rate_val, (int, float))
        else "N/A"
    )
    lead_val = k.get("queue_lead_time_median_hours")
    if lead_val is None:
        lead_val = esc_obj.get("queue_lead_time_median_hours")
    lead_cell = f"**{lead_val:.2f} h**" if isinstance(lead_val, (int, float)) else "N/A"
    lines = [
        f"# AI 工程效能北极星周报 — `{digest.get('project', 'repo')}`（近 {digest.get('window_days', 7)} 天）",
        "",
    ]
    if digest.get("forge_status") or digest.get("langfuse_status"):
        obs = digest.get("observability") if isinstance(digest.get("observability"), Mapping) else {}
        obs_part = f" | **Observability**：`{_safe_tag(obs.get('status'), 'not_configured')}`" if obs else ""
        lines.extend(
            [
                f"- **Forge 采集（`{digest.get('forge', 'auto')}`）**：`{digest.get('forge_status', 'n/a')}` | **Langfuse**：`{digest.get('langfuse_status', 'n/a')}`{obs_part}",
                "",
            ]
        )
    d_med, d_p95, retry_pct = k.get("ci_duration_median_s"), k.get("ci_duration_p95_s"), k.get("ci_retry_rate_pct")
    dur_cell = f"**{d_med:.1f} s / {d_p95:.1f} s**" if isinstance(d_med, (int, float)) and isinstance(d_p95, (int, float)) else (f"**{d_med:.1f} s / N/A**" if isinstance(d_med, (int, float)) else "N/A")
    retry_cell = f"**{retry_pct:.1f}%**" if isinstance(retry_pct, (int, float)) else "N/A"
    lines.extend(
        [
            "| 北极星指标 | 数值 |",
            "| :--- | :--- |",
            f"| 已合并 PR/MR 数 | {mr_cell} |",
            f"| CI 流水线一次通过率 | **{rate}** ({k.get('ci_pipeline_total', 0)} 次) / 首跑率 **{fp_rate}** (n={fp_samples}) |",
            f"| CI 耗时中位 / P95 | {dur_cell} |",
            f"| CI 重试率 | {retry_cell} |",
            f"| AI 评审有效采纳率（KPI #3） | **{adopt}** |",
            f"| AI 评审误报率 FPR（Tricorder <=15%） | **{fpr}**{fpr_badge} (TP={k.get('ai_review_tp', 0)} / FP={k.get('ai_review_fp', 0)} / Pending={k.get('ai_review_pending', 0)}) |",
            f"| Review 排队中位耗时（KPI #4） | {wait_cell} |",
            f"| 双团队一次过审率 | {tt_fp_cell} (n={int(tt.get('reviewed_prs') or k.get('two_team_reviewed_prs') or 0)}) |",
            f"| 双团队平均返工轮次 | {tt_rw_cell} |",
            f"| 双团队 P1 拦截率 | {tt_p1_cell} |",
            f"| 7 日自动合入逃逸率 | {esc_cell} |",
            f"| 自动合入中位 Lead Time | {lead_cell} |",
            f"| 近 {digest.get('window_days', 7)} 天新增逃逸故障 | **{k.get('escaped_incidents_recent', 0)}** |",
            f"| 演进账本沉淀规则总数 | **{k.get('evolution_ledger_total', 0)}** |",
            f"| 剩余基线债务类别 | **{k.get('remaining_debt_classes', 0)}** |",
        ]
    )
    hotspots = (digest.get("review_feedback") or {}).get("fp_hotspots") or []
    lines.extend(render_escape_markdown_section(esc_obj))
    if hotspots:
        lines += ["", "## AI 评审误报热点文件"]
        for hs in hotspots:
            lines.append(f"- `{hs['file']}`：FP={hs['fp_count']}")
    baselines = digest.get("baselines") or k.get("baselines") or {}
    if baselines:
        lines += ["", "## 历史棘轮基线水位"]
        for bname, bval in sorted(baselines.items()):
            lines.append(f"- `{bname}`: **{bval}**")
    obs = digest.get("observability") if isinstance(digest.get("observability"), Mapping) else {}
    if obs.get("available"):
        tc, tt_tok = obs.get("total_cost_usd"), obs.get("total_tokens")
        tc_s = f"${tc:.4f}" if isinstance(tc, (int, float)) else "N/A"
        tt_s = f"{int(tt_tok)}" if isinstance(tt_tok, (int, float)) else "N/A"
        lines += ["", "## 可观测摘要与模型成本分布", f"- **总成本**：`{tc_s}` | **总 Tokens**：`{tt_s}` | **来源**：`{_safe_tag(obs.get('source'), 'n/a')}`"]
        if isinstance(obs.get("escape_rate_7d_pct"), (int, float)):
            lines.append(f"- **7 日自动合入逃逸率（观测）**：**{obs['escape_rate_7d_pct']:.1f}%**")
        models = [m for m in (obs.get("models") if isinstance(obs.get("models"), list) else ()) if isinstance(m, Mapping)]
        if models:
            lines += ["", "| 模型 | 调用次数 | Tokens | 成本 (USD) | 占比 |", "| :--- | :--- | :--- | :--- | :--- |"]
            for m in models:
                m_safe = re.sub(r"[^A-Za-z0-9._:/+@ -]+", "_", re.sub(r"\s+", " ", str(m.get("model") or ""))).strip()[:80]
                lines.append(f"| `{m_safe}` | {m.get('runs', 0)} | {m.get('tokens', 0)} | ${float(m.get('cost_usd') or 0.0):.4f} | {float(m.get('share_pct') or 0.0):.1f}% |")
    rules = digest.get("recent_evolution_rules") or []
    if rules:
        ws_re = re.compile(r"\s+")
        lines += ["", "## 近期演进账本摘要", *["- " + ws_re.sub(" ", str(r)).strip() for r in rules]]
    debt = digest.get("debt_inventory") or []
    if debt:
        lines += ["", "## 下周 Entropy GC 推荐单债务目标"]
        for item in debt:
            lines.append(f"- P{item['priority']} `{item['debt_class']}`：{item['detail']}")
    return "\n".join(lines) + "\n"


def post_northstar_github_issue(cfg: DevKitConfig, digest: dict[str, Any], *, env: Mapping[str, str] | None = None) -> dict[str, Any]:
    api, repo, tok = cfg.resolve_github_auth(env)
    if not (repo and tok):
        return {"posted": False, "reason": "Missing GitHub repo or token"}
    gh = GitHubClient(repo, tok, api_url=api)
    week_key = str(digest.get("generated_at") or "")[:10]
    marker = f"<!-- ai-devkit-northstar:{week_key} -->"
    body = f"{marker}\n{render_weekly_markdown(digest)}"
    title = f"[Northstar] {cfg.project_name} AI 工程效能周报（{week_key}）"
    res = gh.create_or_find_issue(title=title, body=body, labels=["northstar-report"], dedup_marker=marker)
    return {"posted": True, **res}


def post_northstar_gitlab_issue(
    cfg: DevKitConfig,
    digest: dict[str, Any],
    *,
    env: Mapping[str, str] | None = None,
    gitlab_client: Any = None,
    api_url: str = "",
    project_id: str = "",
) -> dict[str, Any]:
    return _post_northstar_gitlab_issue(
        cfg, digest, markdown=render_weekly_markdown(digest), env=env,
        gitlab_client=gitlab_client, api_url=api_url, project_id=project_id,
    )
