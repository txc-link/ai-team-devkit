"""Gate: Shrink-only file-size budget ratchet (default <= 800 lines per source file)."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess

from ..config import DevKitConfig

CODE_SUFFIXES = frozenset({".py", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".go", ".rs", ".java", ".kt"})
SKIP_DIRS = frozenset({".git", "node_modules", ".venv", "venv", "dist", "build", ".next", "__pycache__", ".agent-state"})
TEST_FILE_SUFFIXES = (
    ".test.ts",
    ".test.tsx",
    ".test.js",
    ".test.cjs",
    ".test.mjs",
    ".spec.ts",
    ".spec.tsx",
    ".spec.js",
    ".spec.cjs",
    ".spec.mjs",
)


def is_test_path(rel: str) -> bool:
    norm = rel.replace("\\", "/")
    name = Path(norm).name.lower()
    parts = norm.split("/")
    return name.startswith("test_") or name.endswith(TEST_FILE_SUFFIXES) or "tests" in parts or "__tests__" in parts


def _tracked_files(repo_root: Path, scan_prefixes: tuple[str, ...] = ()) -> list[str]:
    cmd = ["git", "-C", str(repo_root), "ls-files"]
    if scan_prefixes:
        cmd.extend(scan_prefixes)
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode == 0 and proc.stdout.strip():
        files = [ln.strip().replace("\\", "/") for ln in proc.stdout.splitlines() if ln.strip()]
    else:
        files = [
            str(p.relative_to(repo_root)).replace("\\", "/")
            for p in repo_root.rglob("*")
            if p.is_file() and not (SKIP_DIRS & set(p.relative_to(repo_root).parts))
        ]
    if scan_prefixes:
        norm = tuple(pfx.replace("\\", "/").strip("/") + "/" for pfx in scan_prefixes if pfx.strip("/"))
        files = [f for f in files if any(f.startswith(pfx) for pfx in norm)]
    return sorted(set(f for f in files if not (SKIP_DIRS & set(Path(f).parts))))


def _read_options(cfg: DevKitConfig) -> tuple[tuple[str, ...], bool, str]:
    raw_scan = cfg.gate_option("file_sizes", "scan_prefixes", [])
    scan_prefixes = tuple(str(x).strip() for x in raw_scan if str(x).strip()) if isinstance(raw_scan, (list, tuple)) else ()
    exclude_tests = bool(cfg.gate_option("file_sizes", "exclude_tests", False))
    tsconfig_prefix = str(cfg.gate_option("file_sizes", "tsconfig_prefix", "") or "").replace("\\", "/").strip("/")
    return scan_prefixes, exclude_tests, (tsconfig_prefix + "/" if tsconfig_prefix else "")


def collect_state(cfg: DevKitConfig) -> dict[str, object]:
    scan_prefixes, exclude_tests, tsconfig_prefix = _read_options(cfg)
    oversized: dict[str, int] = {}
    tsconfigs: list[str] = []

    for rel in _tracked_files(cfg.repo_root, scan_prefixes):
        name = Path(rel).name
        if tsconfig_prefix and rel.startswith(tsconfig_prefix) and name.startswith("tsconfig") and name.endswith(".json"):
            tsconfigs.append(rel)
        if exclude_tests and is_test_path(rel):
            continue
        fp = cfg.repo_root / rel
        if fp.suffix.lower() not in CODE_SUFFIXES or not fp.is_file():
            continue
        try:
            lines = len(fp.read_text(encoding="utf-8", errors="ignore").splitlines())
        except OSError:
            continue
        if lines > cfg.max_file_lines:
            oversized[rel] = lines

    return {
        "oversized": dict(sorted(oversized.items())),
        "frontend_tsconfigs": sorted(set(tsconfigs)),
    }


def collect_oversized(cfg: DevKitConfig) -> dict[str, int]:
    return collect_state(cfg)["oversized"]  # type: ignore[return-value]


def check(cfg: DevKitConfig, *, write_baseline: bool = False) -> tuple[bool, str]:
    bpath = cfg.repo_root / cfg.baselines_dir / "file-sizes-baseline.json"
    _, _, tsconfig_prefix = _read_options(cfg)
    state = collect_state(cfg)
    current: dict[str, int] = state["oversized"]  # type: ignore[assignment]
    tsconfigs: list[str] = state["frontend_tsconfigs"]  # type: ignore[assignment]

    existing: dict[str, object] = {}
    if bpath.is_file():
        loaded = json.loads(bpath.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            existing = loaded

    if write_baseline:
        bpath.parent.mkdir(parents=True, exist_ok=True)
        if "oversized_files" in existing or tsconfig_prefix:
            payload: dict[str, object] = {
                "max_lines_ceiling": cfg.max_file_lines,
                "oversized_files": current,
                "frontend_tsconfigs": tsconfigs,
            }
        else:
            payload = {"max_lines": cfg.max_file_lines, "files": current}
        bpath.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        return True, f"wrote baseline ({len(current)} grandfathered file(s))"

    baseline_files: dict[str, int] = {}
    raw_files = existing.get("oversized_files") if isinstance(existing.get("oversized_files"), dict) else existing.get("files", existing)
    if isinstance(raw_files, dict):
        baseline_files = {str(k): int(v) for k, v in raw_files.items() if isinstance(v, int)}

    violations: list[str] = []
    for rel, count in current.items():
        if rel not in baseline_files:
            violations.append(f"NEW oversized file: {rel} ({count}L > {cfg.max_file_lines}L)")
        elif count > baseline_files[rel]:
            violations.append(f"GREW past baseline: {rel} ({count}L > baseline {baseline_files[rel]}L)")

    if tsconfig_prefix or "frontend_tsconfigs" in existing:
        base_tsconfigs = set(existing.get("frontend_tsconfigs", [])) if isinstance(existing.get("frontend_tsconfigs"), list) else set()
        new_tsconfigs = sorted(set(tsconfigs) - base_tsconfigs)
        if new_tsconfigs:
            violations.append(f"new frontend tsconfig(s) outside baseline: {new_tsconfigs}")

    if violations:
        return False, "; ".join(violations[:10])
    return True, f"PASS: {len(current)} oversized file(s) within baseline (limit={cfg.max_file_lines}L)"
