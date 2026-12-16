"""Gate: Shrink-only file-size budget ratchet (default <= 800 lines per source file)."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess

from ..config import DevKitConfig

CODE_SUFFIXES = frozenset({".py", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".go", ".rs", ".java"})
SKIP_DIRS = frozenset({".git", "node_modules", ".venv", "venv", "dist", "build", ".next", "__pycache__", ".agent-state"})


def _tracked_code_files(repo_root: Path) -> list[str]:
    proc = subprocess.run(["git", "-C", str(repo_root), "ls-files"], capture_output=True, text=True)
    if proc.returncode == 0 and proc.stdout.strip():
        files = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
    else:
        files = [
            str(p.relative_to(repo_root)).replace("\\", "/")
            for p in repo_root.rglob("*")
            if p.is_file() and not (SKIP_DIRS & set(p.relative_to(repo_root).parts))
        ]
    out: list[str] = []
    for rel in files:
        p = Path(rel)
        if p.suffix.lower() in CODE_SUFFIXES and not (SKIP_DIRS & set(p.parts)):
            out.append(rel.replace("\\", "/"))
    return sorted(out)


def collect_oversized(cfg: DevKitConfig) -> dict[str, int]:
    oversized: dict[str, int] = {}
    for rel in _tracked_code_files(cfg.repo_root):
        fp = cfg.repo_root / rel
        if not fp.is_file():
            continue
        lines = len(fp.read_text(encoding="utf-8", errors="ignore").splitlines())
        if lines > cfg.max_file_lines:
            oversized[rel] = lines
    return dict(sorted(oversized.items()))


def check(cfg: DevKitConfig, *, write_baseline: bool = False) -> tuple[bool, str]:
    bpath = cfg.repo_root / cfg.baselines_dir / "file-sizes-baseline.json"
    current = collect_oversized(cfg)
    if write_baseline:
        bpath.parent.mkdir(parents=True, exist_ok=True)
        bpath.write_text(
            json.dumps({"max_lines": cfg.max_file_lines, "files": current}, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        return True, f"wrote baseline ({len(current)} grandfathered file(s))"

    baseline_files: dict[str, int] = {}
    if bpath.is_file():
        loaded = json.loads(bpath.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            raw_files = loaded.get("files", loaded)
            if isinstance(raw_files, dict):
                baseline_files = {str(k): int(v) for k, v in raw_files.items() if isinstance(v, int)}

    violations: list[str] = []
    for rel, count in current.items():
        if rel not in baseline_files:
            violations.append(f"NEW oversized file: {rel} ({count}L > {cfg.max_file_lines}L)")
        elif count > baseline_files[rel]:
            violations.append(f"GREW past baseline: {rel} ({count}L > baseline {baseline_files[rel]}L)")

    if violations:
        return False, "; ".join(violations[:10])
    return True, f"PASS: {len(current)} oversized file(s) within baseline (limit={cfg.max_file_lines}L)"
