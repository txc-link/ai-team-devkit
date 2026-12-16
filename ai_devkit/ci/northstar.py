"""5 North-Star AI Engineering KPIs Weekly Digest Generator (`ai-devkit ci northstar`)."""
from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
from typing import Any, Mapping
import urllib.request

from ..config import DevKitConfig
from .entropy_gc import summarize_debt_inventory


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
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    api, proj, tok = cfg.resolve_gitlab_auth(env)
    merged_mrs = 0
    pipeline_total = 0
    pipeline_success = 0
    if api and proj and tok:
        since = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)).isoformat()
        try:
            mrs = _gitlab_get(api, tok, f"projects/{proj}/merge_requests?state=merged&updated_after={since}&per_page=100")
            merged_mrs = len(mrs) if isinstance(mrs, list) else 0
            pipes = _gitlab_get(api, tok, f"projects/{proj}/pipelines?updated_after={since}&per_page=100")
            if isinstance(pipes, list):
                pipeline_total = len(pipes)
                pipeline_success = sum(1 for p in pipes if p.get("status") == "success")
        except Exception:
            pass

    debt = summarize_debt_inventory(cfg)
    incidents = count_ledger_incidents(cfg, days=days)
    pass_rate = round(pipeline_success / pipeline_total, 4) if pipeline_total else None

    return {
        "project": cfg.project_name,
        "window_days": days,
        "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "kpis": {
            "merged_mrs": merged_mrs,
            "ci_pipeline_total": pipeline_total,
            "ci_pipeline_pass_rate": pass_rate,
            "escaped_incidents_recent": incidents["recent_entries"],
            "evolution_ledger_total": incidents["total_entries"],
            "remaining_debt_classes": len(debt),
        },
        "debt_inventory": debt,
    }


def render_weekly_markdown(digest: dict[str, Any]) -> str:
    k = digest["kpis"]
    rate = f"{k['ci_pipeline_pass_rate'] * 100:.1f}%" if k["ci_pipeline_pass_rate"] is not None else "N/A (offline)"
    lines = [
        f"# AI 工程效能北极星周报 — `{digest['project']}`（近 {digest['window_days']} 天）",
        "",
        "| 北极星指标 | 数值 |",
        "| :--- | :--- |",
        f"| 已合并 MR 数 | **{k['merged_mrs']}** |",
        f"| CI 流水线一次通过率 | **{rate}** ({k['ci_pipeline_total']} 次) |",
        f"| 近 {digest['window_days']} 天新增逃逸故障 | **{k['escaped_incidents_recent']}** |",
        f"| 演进账本沉淀规则总数 | **{k['evolution_ledger_total']}** |",
        f"| 剩余基线债务类别 | **{k['remaining_debt_classes']}** |",
    ]
    if digest["debt_inventory"]:
        lines += ["", "## 下周 Entropy GC 推荐单债务目标"]
        for item in digest["debt_inventory"]:
            lines.append(f"- P{item['priority']} `{item['debt_class']}`：{item['detail']}")
    return "\n".join(lines) + "\n"
