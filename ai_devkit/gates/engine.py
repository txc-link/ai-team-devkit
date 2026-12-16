"""Pluggable mechanical gate runner with human, JSON, and `[AGENT_REPAIR]` output formats."""
from __future__ import annotations

import json
from typing import Any, Callable

from ..config import DevKitConfig
from . import (
    anti_cheat,
    evolution_sync,
    file_sizes,
    module_boundaries,
    mr_hygiene,
    py_cycles,
    py_undefined_symbols,
    repo_hygiene,
)

GateFn = Callable[..., tuple[bool, str]]

GATE_REGISTRY: dict[str, tuple[GateFn, str]] = {
    "file_sizes": (
        file_sizes.check,
        "Split oversized files into cohesive submodules instead of inflating file-sizes-baseline.json.",
    ),
    "repo_hygiene": (
        repo_hygiene.check,
        "Remove tracked build/venv/node_modules/.sqlite artifacts or blobs exceeding max_blob_bytes.",
    ),
    "py_undefined_symbols": (
        py_undefined_symbols.check,
        "Define or explicitly import every referenced Python symbol (do not rely on `from mod import *` for private _symbols).",
    ),
    "py_cycles": (
        py_cycles.check,
        "Break newly introduced Python import cycles by extracting shared interfaces into lower layers.",
    ),
    "module_boundaries": (
        module_boundaries.check,
        "Respect configured boundary_rules in .ai-devkit.yml and invert cross-layer dependencies.",
    ),
    "evolution_sync": (
        evolution_sync.check,
        "Keep AGENTS.md <= max_root_agents_lines, sync ledger.jsonl defect_class entries into AGENTS.md, and avoid private home paths.",
    ),
    "anti_cheat": (
        anti_cheat.check,
        "Revert baseline inflation in baselines/*.json, remove gate-bypass comments, and do not edit gates on ai/* branches.",
    ),
    "mr_hygiene": (
        mr_hygiene.check,
        "Ensure .gitlab templates exist, include `AI-Author-Model:` and `Work-Item:` trailers, and stay within ai/* diff caps.",
    ),
}


def run_gates(
    cfg: DevKitConfig,
    *,
    only: list[str] | None = None,
    write_baselines: bool = False,
) -> dict[str, Any]:
    names = only if only else list(cfg.enabled_gates)
    records: list[dict[str, Any]] = []
    failed = 0
    for name in names:
        entry = GATE_REGISTRY.get(name)
        if entry is None:
            failed += 1
            records.append(
                {
                    "rule_id": name,
                    "ok": False,
                    "why": f"Unknown gate '{name}'",
                    "exact_fix_pattern": f"Choose from {sorted(GATE_REGISTRY)}",
                    "reverify_cmd": "ai-devkit gates",
                }
            )
            continue
        fn, fix_pattern = entry
        ok, detail = fn(cfg, write_baseline=write_baselines)
        if not ok:
            failed += 1
        records.append(
            {
                "rule_id": name,
                "ok": ok,
                "why": detail,
                "exact_fix_pattern": fix_pattern,
                "reverify_cmd": f"ai-devkit gates --only {name}",
            }
        )
    return {"ok": failed == 0, "total": len(records), "failed": failed, "gates": records}


def format_gate_output(report: dict[str, Any], fmt: str = "human") -> str:
    if fmt == "json":
        return json.dumps(report, indent=2, ensure_ascii=False)
    if fmt == "agent":
        if report["ok"]:
            return f"[ai-devkit gates] PASS: all {report['total']} mechanical gates green"
        lines: list[str] = []
        for rec in report["gates"]:
            if not rec["ok"]:
                lines += [
                    "[AGENT_REPAIR]",
                    f"rule_id: {rec['rule_id']}",
                    f"why: {rec['why']}",
                    f"exact_fix_pattern: {rec['exact_fix_pattern']}",
                    f"reverify_cmd: {rec['reverify_cmd']}",
                    "---",
                ]
        lines.append(f"[ai-devkit gates] FAIL: {report['failed']}/{report['total']} gate(s) failed")
        return "\n".join(lines)
    lines = [
        f"[{'PASS' if r['ok'] else 'FAIL'}] {r['rule_id']}: {r['why']}"
        for r in report["gates"]
    ]
    summary = (
        f"[ai-devkit gates] PASS: all {report['total']} mechanical gates green"
        if report["ok"]
        else f"[ai-devkit gates] FAIL: {report['failed']}/{report['total']} gate(s) failed"
    )
    lines.append(summary)
    return "\n".join(lines)
