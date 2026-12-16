"""Gate: Repository hygiene (large tracked blobs > max_blob_bytes, nested venv/node_modules, SQLite artifacts)."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess

from ..config import DevKitConfig

FORBIDDEN_PARTS = frozenset({"node_modules", ".venv", "__pycache__", ".pytest_cache", ".next"})
FORBIDDEN_SUFFIXES = frozenset({".sqlite", ".sqlite3", ".pyc"})


def _tracked_files(repo_root: Path) -> list[str]:
    proc = subprocess.run(["git", "-C", str(repo_root), "ls-files"], capture_output=True, text=True)
    if proc.returncode == 0 and proc.stdout.strip():
        return sorted(ln.strip().replace("\\", "/") for ln in proc.stdout.splitlines() if ln.strip())
    return sorted(
        str(p.relative_to(repo_root)).replace("\\", "/")
        for p in repo_root.rglob("*")
        if p.is_file() and ".git" not in p.parts
    )


def collect_issues(cfg: DevKitConfig) -> dict[str, list[str]]:
    large_blobs: list[str] = []
    dirty_paths: list[str] = []
    for rel in _tracked_files(cfg.repo_root):
        fp = cfg.repo_root / rel
        if not fp.is_file():
            continue
        parts = set(Path(rel).parts)
        if parts & FORBIDDEN_PARTS or fp.suffix.lower() in FORBIDDEN_SUFFIXES:
            dirty_paths.append(rel)
        try:
            if fp.stat().st_size > cfg.max_blob_bytes:
                large_blobs.append(rel)
        except OSError:
            pass
    return {"large_blobs": sorted(large_blobs), "dirty_paths": sorted(dirty_paths)}


def check(cfg: DevKitConfig, *, write_baseline: bool = False) -> tuple[bool, str]:
    bpath = cfg.repo_root / cfg.baselines_dir / "repo-hygiene-baseline.json"
    state = collect_issues(cfg)
    if write_baseline:
        bpath.parent.mkdir(parents=True, exist_ok=True)
        bpath.write_text(json.dumps(state, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        return True, f"wrote baseline ({len(state['large_blobs'])} large, {len(state['dirty_paths'])} dirty)"

    baseline = json.loads(bpath.read_text(encoding="utf-8")) if bpath.is_file() else {}
    failures: list[str] = []
    for key in ("large_blobs", "dirty_paths"):
        added = sorted(set(state[key]) - set(baseline.get(key, [])))
        if added:
            failures.append(f"{key}: +{len(added)} new violation(s): {added[:5]}")
    if failures:
        return False, "; ".join(failures)
    return True, f"PASS: large_blobs={len(state['large_blobs'])}, dirty_paths={len(state['dirty_paths'])}"
