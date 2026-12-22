"""Pluggable mechanical gate runner with parallel execution, custom plugins & `[AGENT_REPAIR]` output."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import os
import subprocess
import sys
from typing import Any, Callable

from ..config import DevKitConfig
from .anti_cheat import check as _anti_cheat_check
from .evolution_sync import check as _evolution_sync_check
from .file_sizes import check as _file_sizes_check
from .filenames import check as _filenames_check
from .module_boundaries import check as _module_boundaries_check
from .mr_hygiene import check as _mr_hygiene_check
from .py_cycles import check as _py_cycles_check
from .py_undefined_symbols import check as _py_undefined_symbols_check
from .repo_hygiene import check as _repo_hygiene_check

GateFn = Callable[..., tuple[bool, str]]

GATE_REGISTRY: dict[str, tuple[GateFn, str]] = {
    "filenames": (
        _filenames_check,
        "Rename versioned/dated/backup files and remove hardcoded local machine paths outside shrink-only baselines.",
    ),
    "file_sizes": (
        _file_sizes_check,
        "Split oversized files into cohesive submodules instead of inflating file-sizes-baseline.json.",
    ),
    "repo_hygiene": (
        _repo_hygiene_check,
        "Remove tracked build/venv/node_modules/.sqlite artifacts, blobs exceeding max_blob_bytes, or broken doc links.",
    ),
    "py_undefined_symbols": (
        _py_undefined_symbols_check,
        "Define or explicitly import every referenced Python symbol (do not rely on `from mod import *` for private _symbols).",
    ),
    "py_cycles": (
        _py_cycles_check,
        "Break newly introduced Python import cycles by extracting shared interfaces into lower layers.",
    ),
    "module_boundaries": (
        _module_boundaries_check,
        "Respect configured boundary_rules in .ai-devkit.yml and invert cross-layer dependencies.",
    ),
    "evolution_sync": (
        _evolution_sync_check,
        "Keep AGENTS.md <= max_root_agents_lines, sync ledger.jsonl defect_class entries into AGENTS.md, and avoid private home paths.",
    ),
    "anti_cheat": (
        _anti_cheat_check,
        "Revert baseline inflation in baselines/*.json, remove gate-bypass comments, and do not edit gates on ai/* branches.",
    ),
    "mr_hygiene": (
        _mr_hygiene_check,
        "Ensure PR/MR templates exist, include `AI-Author-Model:` and `Work-Item:` trailers, satisfy cross-vendor `Independent-Reviewer:` / `Review-Verdict:` two-team SoD when populated or required, and stay within ai/* diff caps.",
    ),
}


def _resolve_workers(cfg: DevKitConfig, workers: int | None, count: int) -> int:
    if workers is not None:
        return max(1, min(int(workers), max(1, count)))
    p = cfg.env_prefix.upper().strip("_")
    env_raw = os.environ.get("AI_DEVKIT_GATES_WORKERS", "").strip()
    if not env_raw and p and p != "AI_DEVKIT":
        env_raw = os.environ.get(f"{p}_GATES_WORKERS", "").strip()
    if env_raw:
        try:
            return max(1, min(int(env_raw), max(1, count)))
        except ValueError:
            pass
    if cfg.gate_workers > 0:
        return max(1, min(int(cfg.gate_workers), max(1, count)))
    return min(6, max(1, os.cpu_count() or 1), max(1, count))


def _format_command(command: Any) -> Any:
    if isinstance(command, list):
        return [sys.executable if str(part) == "{python}" else str(part) for part in command]
    return str(command).replace("{python}", sys.executable)


def _run_custom_gate(cfg: DevKitConfig, spec: dict[str, Any], *, write_baselines: bool = False) -> dict[str, Any]:
    name = str(spec.get("name") or "custom").strip()
    command = spec.get("command")
    fix_pattern = str(spec.get("fix_pattern") or f"Fix violations reported by custom gate '{name}'.").strip()
    timeout_s = int(spec.get("timeout_seconds") or 120)
    reverify_cmd = str(spec.get("reverify_cmd") or "").strip()
    max_output_chars = max(120, int(spec.get("max_output_chars") or 1200))
    cwd_raw = str(spec.get("cwd") or "").strip()
    cwd = (cfg.repo_root / cwd_raw).resolve() if cwd_raw else cfg.repo_root

    if write_baselines:
        wb_cmd = spec.get("write_baseline_command")
        if wb_cmd:
            command = wb_cmd
        elif spec.get("supports_write_baseline") and command:
            if isinstance(command, list):
                command = [*command, "--write-baseline"]
            else:
                command = f"{command} --write-baseline"
        else:
            return {
                "rule_id": name,
                "ok": True,
                "why": "SKIP: custom gate does not declare baseline writer",
                "exact_fix_pattern": fix_pattern,
                "reverify_cmd": reverify_cmd or f"ai-devkit gates --only {name}",
            }

    if not command:
        return {
            "rule_id": name,
            "ok": False,
            "why": f"Custom gate '{name}' missing 'command' in .ai-devkit.yml",
            "exact_fix_pattern": "Define `command` for this entry under `gates.custom_gates`.",
            "reverify_cmd": reverify_cmd or f"ai-devkit gates --only {name}",
        }

    eff_env = os.environ.copy()
    extra_env = spec.get("env")
    if isinstance(extra_env, dict):
        for k, v in extra_env.items():
            eff_env[str(k)] = str(v)

    formatted = _format_command(command)
    try:
        if isinstance(formatted, list):
            cmd_str = " ".join(formatted)
            proc = subprocess.run(formatted, cwd=str(cwd), env=eff_env, capture_output=True, text=True, timeout=timeout_s)
        else:
            cmd_str = formatted
            proc = subprocess.run(
                formatted, shell=True, cwd=str(cwd), env=eff_env, capture_output=True, text=True, timeout=timeout_s
            )
        combined = "\n".join(s for s in (proc.stdout.strip(), proc.stderr.strip()) if s).strip()
        ok = proc.returncode == 0
        detail = combined[-max_output_chars:] if combined else ("PASS" if ok else f"exit code {proc.returncode}")
    except Exception as exc:
        ok = False
        detail = f"custom gate execution error: {exc}"
        cmd_str = str(formatted)
    return {
        "rule_id": name,
        "ok": ok,
        "why": detail,
        "exact_fix_pattern": fix_pattern,
        "reverify_cmd": reverify_cmd or cmd_str,
    }


def _run_builtin_gate(cfg: DevKitConfig, name: str, *, write_baselines: bool) -> dict[str, Any]:
    entry = GATE_REGISTRY.get(name)
    if entry is None:
        return {
            "rule_id": name,
            "ok": False,
            "why": f"Unknown gate '{name}'",
            "exact_fix_pattern": f"Choose from {sorted(GATE_REGISTRY)} or declare under gates.custom_gates",
            "reverify_cmd": "ai-devkit gates",
        }
    fn, fix_pattern = entry
    ok, detail = fn(cfg, write_baseline=write_baselines)
    return {
        "rule_id": name,
        "ok": ok,
        "why": detail,
        "exact_fix_pattern": fix_pattern,
        "reverify_cmd": f"ai-devkit gates --only {name}",
    }


def run_gates(
    cfg: DevKitConfig,
    *,
    only: list[str] | None = None,
    write_baselines: bool = False,
    workers: int | None = None,
) -> dict[str, Any]:
    custom_by_name = {
        str(spec.get("name") or "").strip(): spec
        for spec in (cfg.custom_gates or [])
        if isinstance(spec, dict) and str(spec.get("name") or "").strip()
    }
    if only:
        names = list(only)
    else:
        names = list(cfg.enabled_gates)
        for cname, spec in custom_by_name.items():
            if spec.get("enabled", True) is False:
                continue
            if cname not in names:
                names.append(cname)

    def _exec(name: str) -> dict[str, Any]:
        if name in GATE_REGISTRY:
            return _run_builtin_gate(cfg, name, write_baselines=write_baselines)
        if name in custom_by_name:
            return _run_custom_gate(cfg, custom_by_name[name], write_baselines=write_baselines)
        return _run_builtin_gate(cfg, name, write_baselines=write_baselines)

    eff_workers = 1 if write_baselines else _resolve_workers(cfg, workers, len(names))
    if eff_workers <= 1 or len(names) <= 1:
        records = [_exec(name) for name in names]
    else:
        with ThreadPoolExecutor(max_workers=eff_workers) as pool:
            records = list(pool.map(_exec, names))

    failed = sum(1 for rec in records if not rec["ok"])
    return {"ok": failed == 0, "total": len(records), "failed": failed, "workers": eff_workers, "gates": records}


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
    lines = [f"[{'PASS' if r['ok'] else 'FAIL'}] {r['rule_id']}: {r['why']}" for r in report["gates"]]
    summary = (
        f"[ai-devkit gates] PASS: all {report['total']} mechanical gates green"
        if report["ok"]
        else f"[ai-devkit gates] FAIL: {report['failed']}/{report['total']} gate(s) failed"
    )
    lines.append(summary)
    return "\n".join(lines)
