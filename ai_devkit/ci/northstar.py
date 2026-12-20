"""5 North-Star AI Engineering KPIs Weekly Digest Generator (GitLab + GitHub + real KPI #3)."""
from __future__ import annotations

import datetime as dt
import json
import statistics
from typing import Any, Mapping
import urllib.request

from ..config import DevKitConfig
from ..forge.github import GitHubClient
from ..forge.gitlab import gitlab_get_paginated, gitlab_request
from ..telemetry import backfill_review_scores
from .entropy_gc import count_baseline_items, summarize_debt_inventory
from .review_feedback import collect_ai_review_feedback, collect_ai_review_feedback_github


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


def count_ledger_incidents(cfg: DevKitConfig, *, days: int = 7) -> dict[str, int]:
    ledger = cfg.repo_root / cfg.ledger_path
    total = 0
    recent = 0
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
    return {"total_entries": total, "recent_entries": recent}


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
                kpi3 = collect_ai_review_feedback_github(gh, recent_merged or recent_prs)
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
                kpi3 = collect_ai_review_feedback(lambda path: _gitlab_get(eff_api, tok, path), eff_proj, recent_merged or recent_mrs)
                forge_status = "ok"
            except Exception as exc:
                forge_status = str(exc)

    debt = summarize_debt_inventory(cfg)
    baselines = _baseline_snapshot(cfg)
    incidents = count_ledger_incidents(cfg, days=days)
    pass_rate = round(pipeline_success / pipeline_total, 4) if pipeline_total else None
    merge_rate_pct = round((merged_mrs / mrs_in_window) * 100.0, 1) if mrs_in_window else None
    telemetry_scores = (
        backfill_review_scores(cfg, kpi3, repo=telemetry_repo, env=env)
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
            "median_review_wait_hours": median_wait_h,
            "escaped_incidents_recent": incidents["recent_entries"],
            "evolution_ledger_total": incidents["total_entries"],
            "remaining_debt_classes": len(debt),
            "baselines": baselines,
        },
        "baselines": baselines,
        "review_feedback": kpi3,
        "telemetry_scores": telemetry_scores,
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
    lines = [
        f"# AI 工程效能北极星周报 — `{digest.get('project', 'repo')}`（近 {digest.get('window_days', 7)} 天）",
        "",
    ]
    if digest.get("forge_status") or digest.get("langfuse_status"):
        lines.extend(
            [
                f"- **Forge 采集（`{digest.get('forge', 'auto')}`）**：`{digest.get('forge_status', 'n/a')}` | **Langfuse**：`{digest.get('langfuse_status', 'n/a')}`",
                "",
            ]
        )
    lines.extend(
        [
            "| 北极星指标 | 数值 |",
            "| :--- | :--- |",
            f"| 已合并 PR/MR 数 | {mr_cell} |",
            f"| CI 流水线一次通过率 | **{rate}** ({k.get('ci_pipeline_total', 0)} 次) / 首跑率 **{fp_rate}** (n={fp_samples}) |",
            f"| AI 评审有效采纳率（KPI #3） | **{adopt}** |",
            f"| AI 评审误报率 FPR（Tricorder <=15%） | **{fpr}**{fpr_badge} (TP={k.get('ai_review_tp', 0)} / FP={k.get('ai_review_fp', 0)} / Pending={k.get('ai_review_pending', 0)}) |",
            f"| Review 排队中位耗时（KPI #4） | {wait_cell} |",
            f"| 近 {digest.get('window_days', 7)} 天新增逃逸故障 | **{k.get('escaped_incidents_recent', 0)}** |",
            f"| 演进账本沉淀规则总数 | **{k.get('evolution_ledger_total', 0)}** |",
            f"| 剩余基线债务类别 | **{k.get('remaining_debt_classes', 0)}** |",
        ]
    )
    hotspots = (digest.get("review_feedback") or {}).get("fp_hotspots") or []
    if hotspots:
        lines += ["", "## AI 评审误报热点文件"]
        for hs in hotspots:
            lines.append(f"- `{hs['file']}`：FP={hs['fp_count']}")
    baselines = digest.get("baselines") or k.get("baselines") or {}
    if baselines:
        lines += ["", "## 历史棘轮基线水位"]
        for bname, bval in sorted(baselines.items()):
            lines.append(f"- `{bname}`: **{bval}**")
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
