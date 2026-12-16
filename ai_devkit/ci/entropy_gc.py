"""Weekly Single-Debt Entropy GC Planner & Strict Baseline-Shrink Verifier.

Four Iron Laws of Entropy GC:
  1. Exactly ONE atomic debt item per run (highest ROI first).
  2. Net diff strictly <= `cfg.max_gc_diff_lines` (default 200L).
  3. All enabled mechanical gates pass.
  4. Target baseline file under `cfg.baselines_dir/*.json` strictly net-decreased.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from ..config import DevKitConfig


def _load_json(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
        return loaded if isinstance(loaded, dict) else {}
    except Exception:
        return {}


def summarize_debt_inventory(cfg: DevKitConfig) -> list[dict[str, Any]]:
    bdir = cfg.repo_root / cfg.baselines_dir
    inventory: list[dict[str, Any]] = []

    undef = _load_json(bdir / "py-undefined-symbols-baseline.json").get("files") or {}
    if isinstance(undef, dict) and undef:
        first = sorted(undef.keys())[0]
        inventory.append(
            {
                "priority": 1,
                "debt_class": "py-undefined-symbols",
                "baseline_file": f"{cfg.baselines_dir}/py-undefined-symbols-baseline.json",
                "remaining_count": len(undef),
                "next_atomic_target": first,
                "detail": f"{len(undef)} legacy file(s) remaining ({len(undef[first])} symbol(s) in {first}).",
                "reverify_cmd": "ai-devkit gates --only py_undefined_symbols",
            }
        )

    sizes = _load_json(bdir / "file-sizes-baseline.json").get("files") or {}
    if isinstance(sizes, dict) and sizes:
        smallest_over = sorted(sizes.items(), key=lambda kv: (kv[1], kv[0]))[0]
        inventory.append(
            {
                "priority": 2,
                "debt_class": "file-sizes",
                "baseline_file": f"{cfg.baselines_dir}/file-sizes-baseline.json",
                "remaining_count": len(sizes),
                "next_atomic_target": smallest_over[0],
                "detail": f"{len(sizes)} oversized file(s); easiest split: {smallest_over[0]} ({smallest_over[1]}L).",
                "reverify_cmd": "ai-devkit gates --only file_sizes",
            }
        )

    cycles = _load_json(bdir / "py-cycles-baseline.json")
    sccs = cycles.get("sccs") or []
    if isinstance(sccs, list) and sccs:
        smallest_scc = sorted(sccs, key=lambda c: (len(c), c[0]))[0]
        inventory.append(
            {
                "priority": 3,
                "debt_class": "py-cycles",
                "baseline_file": f"{cfg.baselines_dir}/py-cycles-baseline.json",
                "remaining_count": len(sccs),
                "next_atomic_target": smallest_scc[0],
                "detail": f"{len(sccs)} import SCC(s); smallest cycle has {len(smallest_scc)} module(s).",
                "reverify_cmd": "ai-devkit gates --only py_cycles",
            }
        )

    return inventory


def plan_next_gc_item(cfg: DevKitConfig) -> dict[str, Any]:
    inv = summarize_debt_inventory(cfg)
    if not inv:
        return {"has_debt": False, "max_diff_lines": cfg.max_gc_diff_lines, "inventory": []}
    return {"has_debt": True, "max_diff_lines": cfg.max_gc_diff_lines, "selected": inv[0], "inventory": inv}
