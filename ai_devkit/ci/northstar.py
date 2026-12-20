"""5 North-Star AI Engineering KPIs Weekly Digest Generator (GitLab + GitHub + real KPI #3)."""
from __future__ import annotations

import datetime as dt
import json
from typing import Any, Mapping
import urllib.request

from ..config import DevKitConfig
from ..forge.github import GitHubClient
from ..telemetry import backfill_review_scores
from .entropy_gc import summarize_debt_inventory
from .review_feedback import collect_ai_review_feedback, collect_ai_review_feedback_github


def _gitlab_get(api: str, token: str, path: str) -> Any:
    req = urllib.request.Request(f"{api.rstrip('/')}/{path.lstrip('/')}", headers={"PRIVATE-TOKEN": token})
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8"))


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
            ts_str = str(entry.get("date") or entry.get("created_at") or "")
            try:
                ts = dt.datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
                if ts.tzinfo is None:
                    ts = ts.replace(tzinfo=dt.timezone.utc)
                if ts >= cutoff:
                    recent += 1
            except ValueError:
                pass
    return {"total_entries": total, "recent_entries": recent}


def build_weekly_digest(
    cfg: DevKitConfig,
    *,
    days: int = 7,
    forge: str = "auto",
    env: Mapping[str, str] | None = None,
    sync_telemetry: bool = True,
) -> dict[str, Any]:
    eff_forge = cfg.detect_forge(explicit="" if forge == "auto" else forge, env=env)
    merged_mrs = 0
    pipeline_total = 0
    pipeline_success = 0
    kpi3: dict[str, Any] = {
        "adoption_rate_pct": None, "fpr_pct": None, "fpr_alert": False,
        "tp": 0, "fp": 0, "pending": 0, "total_inline_p1": 0, "fp_hotspots": [], "items": [],
    }
    telemetry_repo = cfg.github_repo or cfg.project_name
    cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)

    if eff_forge == "github":
        gh_api, gh_repo, gh_tok = cfg.resolve_github_auth(env)
        if gh_repo and gh_tok:
            try:
                gh = GitHubClient(gh_repo, gh_tok, api_url=gh_api)
                closed_prs = gh.list_pull_requests(state="closed", max_pages=2, sort="updated", direction="desc")
                recent_merged = []
                for pr in closed_prs:
                    m_at = str(pr.get("merged_at") or "")
                    if not m_at:
                        continue
                    try:
                        ts = dt.datetime.fromisoformat(m_at.replace("Z", "+00:00"))
                        if ts >= cutoff:
                            recent_merged.append(pr)
                    except ValueError:
                        continue
                merged_mrs = len(recent_merged)
                runs = gh.list_workflow_runs(per_page=100)
                recent_runs = [r for r in runs if str(r.get("status") or "").lower() == "completed"]
                pipeline_total = len(recent_runs)
                pipeline_success = sum(1 for r in recent_runs if str(r.get("conclusion") or "").lower() == "success")
                kpi3 = collect_ai_review_feedback_github(gh, recent_merged)
            except Exception:
                pass
    else:
        api, proj, tok = cfg.resolve_gitlab_auth(env)
        if api and proj and tok:
            since = cutoff.isoformat()
            try:
                mrs = _gitlab_get(api, tok, f"projects/{proj}/merge_requests?state=merged&updated_after={since}&per_page=100")
                recent_mrs = mrs if isinstance(mrs, list) else []
                merged_mrs = len(recent_mrs)
                pipes = _gitlab_get(api, tok, f"projects/{proj}/pipelines?updated_after={since}&per_page=100")
                if isinstance(pipes, list):
                    pipeline_total = len(pipes)
                    pipeline_success = sum(1 for p in pipes if p.get("status") == "success")
                kpi3 = collect_ai_review_feedback(lambda p: _gitlab_get(api, tok, p), proj, recent_mrs)
            except Exception:
                pass

    debt = summarize_debt_inventory(cfg)
    incidents = count_ledger_incidents(cfg, days=days)
    pass_rate = round(pipeline_success / pipeline_total, 4) if pipeline_total else None
    telemetry_scores = backfill_review_scores(cfg, kpi3, repo=telemetry_repo, env=env) if sync_telemetry else {"enabled": False, "attempted": 0, "sent": 0, "failed": 0}

    return {
        "project": cfg.project_name,
        "forge": eff_forge,
        "window_days": days,
        "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "kpis": {
            "merged_mrs": merged_mrs,
            "ci_pipeline_total": pipeline_total,
            "ci_pipeline_pass_rate": pass_rate,
            "ai_review_adoption_rate_pct": kpi3.get("adoption_rate_pct"),
            "ai_review_fpr_pct": kpi3.get("fpr_pct"),
            "ai_review_fpr_alert": bool(kpi3.get("fpr_alert")),
            "ai_review_tp": int(kpi3.get("tp") or 0),
            "ai_review_fp": int(kpi3.get("fp") or 0),
            "ai_review_pending": int(kpi3.get("pending") or 0),
            "escaped_incidents_recent": incidents["recent_entries"],
            "evolution_ledger_total": incidents["total_entries"],
            "remaining_debt_classes": len(debt),
        },
        "review_feedback": kpi3,
        "telemetry_scores": telemetry_scores,
        "debt_inventory": debt,
    }


def render_weekly_markdown(digest: dict[str, Any]) -> str:
    k = digest["kpis"]
    rate = f"{k['ci_pipeline_pass_rate'] * 100:.1f}%" if k["ci_pipeline_pass_rate"] is not None else "N/A (offline)"
    adopt = f"{k['ai_review_adoption_rate_pct']:.1f}%" if k.get("ai_review_adoption_rate_pct") is not None else "N/A"
    fpr = f"{k['ai_review_fpr_pct']:.1f}%" if k.get("ai_review_fpr_pct") is not None else "N/A"
    fpr_badge = " 🚨 超过 15% 红线" if k.get("ai_review_fpr_alert") else ""
    lines = [
        f"# AI 工程效能北极星周报 — `{digest['project']}`（近 {digest['window_days']} 天）",
        "",
        "| 北极星指标 | 数值 |",
        "| :--- | :--- |",
        f"| 已合并 PR/MR 数 | **{k['merged_mrs']}** |",
        f"| CI 流水线一次通过率 | **{rate}** ({k['ci_pipeline_total']} 次) |",
        f"| AI 评审有效采纳率（KPI #3） | **{adopt}** |",
        f"| AI 评审误报率 FPR（Tricorder <=15%） | **{fpr}**{fpr_badge} (TP={k.get('ai_review_tp', 0)} / FP={k.get('ai_review_fp', 0)} / Pending={k.get('ai_review_pending', 0)}) |",
        f"| 近 {digest['window_days']} 天新增逃逸故障 | **{k['escaped_incidents_recent']}** |",
        f"| 演进账本沉淀规则总数 | **{k['evolution_ledger_total']}** |",
        f"| 剩余基线债务类别 | **{k['remaining_debt_classes']}** |",
    ]
    hotspots = (digest.get("review_feedback") or {}).get("fp_hotspots") or []
    if hotspots:
        lines += ["", "## AI 评审误报热点文件"]
        for hs in hotspots:
            lines.append(f"- `{hs['file']}`：FP={hs['fp_count']}")
    if digest["debt_inventory"]:
        lines += ["", "## 下周 Entropy GC 推荐单债务目标"]
        for item in digest["debt_inventory"]:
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
