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
import subprocess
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

    sizes_payload = _load_json(bdir / "file-sizes-baseline.json")
    sizes = sizes_payload.get("oversized_files") or sizes_payload.get("files") or {}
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

    filenames_payload = _load_json(bdir / "filenames-baseline.json")
    for category in ("versioned_py_files", "dated_code_files", "backup_artifact_files", "hardcoded_local_paths"):
        items = filenames_payload.get(category) or []
        if isinstance(items, list) and items:
            first_item = str(items[0])
            inventory.append(
                {
                    "priority": 4,
                    "debt_class": f"filenames:{category}",
                    "baseline_file": f"{cfg.baselines_dir}/filenames-baseline.json",
                    "remaining_count": len(items),
                    "next_atomic_target": first_item,
                    "detail": f"{len(items)} {category} item(s); first candidate: {first_item}.",
                    "reverify_cmd": "ai-devkit gates --only filenames",
                }
            )
            break

    return inventory


def plan_next_gc_item(cfg: DevKitConfig) -> dict[str, Any]:
    inv = summarize_debt_inventory(cfg)
    if not inv:
        return {"has_debt": False, "max_diff_lines": cfg.max_gc_diff_lines, "inventory": []}
    return {"has_debt": True, "max_diff_lines": cfg.max_gc_diff_lines, "selected": inv[0], "inventory": inv}


def count_baseline_items(obj: Any) -> int:
    """Recursively count tracked debt entries inside a JSON baseline payload."""
    if isinstance(obj, list):
        return len(obj)
    if isinstance(obj, dict):
        return sum(count_baseline_items(v) for v in obj.values())
    if isinstance(obj, (int, float)) and not isinstance(obj, bool):
        return int(obj)
    return 0


def verify_strict_shrink(cfg: DevKitConfig, base_ref: str = "origin/main") -> tuple[bool, dict[str, Any]]:
    """Enforce Entropy GC iron laws: diff <= cap, >=1 baseline modified, and every modified baseline shrunk."""
    def _git(*args: str) -> tuple[int, str]:
        proc = subprocess.run(["git", "-C", str(cfg.repo_root), *args], capture_output=True, text=True)
        return proc.returncode, proc.stdout

    bdir_prefix = cfg.baselines_dir.replace("\\", "/").strip("/") + "/"
    rc, ns = _git("diff", "--numstat", f"{base_ref}...HEAD")
    if rc != 0:
        return False, {"ok": False, "diff_lines": 0, "deltas": [], "errors": [f"git diff failed against {base_ref}"]}

    total_lines = 0
    changed_baselines: list[str] = []
    for line in ns.splitlines():
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        added_s, deleted_s, rel = parts[0], parts[1], parts[2].replace("\\", "/")
        if rel.startswith(bdir_prefix) and rel.endswith(".json"):
            changed_baselines.append(rel)
        elif added_s.isdigit() and deleted_s.isdigit():
            total_lines += int(added_s) + int(deleted_s)

    errors: list[str] = []
    if total_lines > cfg.max_gc_diff_lines:
        errors.append(f"GC diff size {total_lines} lines exceeds iron-law cap <= {cfg.max_gc_diff_lines}")
    if not changed_baselines:
        errors.append(f"No {bdir_prefix}*.json baseline was shrunk in this GC change")

    deltas: list[dict[str, Any]] = []
    for rel in changed_baselines:
        rc_old, old_raw = _git("show", f"{base_ref}:{rel}")
        if rc_old != 0:
            errors.append(f"Cannot read base baseline {base_ref}:{rel}")
            continue
        fp = cfg.repo_root / rel
        if not fp.is_file():
            errors.append(f"Baseline file missing on HEAD: {rel}")
            continue
        old_cnt = count_baseline_items(json.loads(old_raw))
        new_cnt = count_baseline_items(json.loads(fp.read_text(encoding="utf-8")))
        deltas.append({"baseline": rel, "before": old_cnt, "after": new_cnt, "delta": new_cnt - old_cnt})
        if new_cnt >= old_cnt:
            errors.append(f"{rel} did not strictly shrink ({old_cnt} -> {new_cnt})")

    return (not errors), {
        "ok": not errors,
        "base_ref": base_ref,
        "max_diff_lines": cfg.max_gc_diff_lines,
        "diff_lines": total_lines,
        "deltas": deltas,
        "errors": errors,
    }
