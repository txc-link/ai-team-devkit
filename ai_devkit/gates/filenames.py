"""Gate: Shrink-only ratchet for versioned filenames, dated code, backup dirs & hardcoded local paths."""
from __future__ import annotations

import json
from pathlib import Path
import re
import subprocess

from ..config import DevKitConfig

SKIP_DIRS = frozenset({".git", "node_modules", ".venv", "venv", "__pycache__", ".agent-state", "dist", "build"})
VERSION_SUFFIX_RE = re.compile(r"(?:^|/)[^/]*_v\d+(?:r\d+)*\.py$")
DATE_SUFFIX_RE = re.compile(r"(?:^|/)[^/]*(?:202\d{5})[^/]*\.(?:py|ps1|ts|tsx|js|cjs|mjs)$")
BACKUP_DIR_RE = re.compile(r"(?:^|/)(?:before-[^/]*|source-before|\.backup-[^/]*)(?:/|$)")
_MAC_HOME_TOKEN = "/" + "Users" + "/"
DEFAULT_HARDCODED_PATH_RE = re.compile(
    rf"(?:[A-Za-z]:[/\\](?:Projects|Users)[/\\]|{re.escape(_MAC_HOME_TOKEN)}[A-Za-z0-9_.-]+/)"
)
TEXT_EXTS = frozenset({".py", ".ts", ".tsx", ".js", ".cjs", ".mjs", ".ps1", ".sh", ".yml", ".yaml", ".json", ".md"})


def _tracked_files(repo_root: Path, scan_prefixes: tuple[str, ...]) -> list[str]:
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


def _path_regexes(cfg: DevKitConfig) -> list[re.Pattern[str]]:
    patterns = [DEFAULT_HARDCODED_PATH_RE]
    extra = cfg.gate_option("filenames", "extra_path_patterns", [])
    if isinstance(extra, (list, tuple)):
        for raw in extra:
            s = str(raw).strip()
            if s:
                patterns.append(re.compile(s))
    return patterns


def collect_findings(cfg: DevKitConfig) -> dict[str, list[str]]:
    raw_scan = cfg.gate_option("filenames", "scan_prefixes", [])
    scan_prefixes = tuple(str(x).strip() for x in raw_scan if str(x).strip()) if isinstance(raw_scan, (list, tuple)) else ()

    raw_excl = cfg.gate_option("filenames", "exclude_prefixes", None)
    if isinstance(raw_excl, (list, tuple)):
        exclude_prefixes = tuple(str(x).replace("\\", "/").strip("/") + "/" for x in raw_excl if str(x).strip("/"))
    else:
        bdir = cfg.baselines_dir.replace("\\", "/").strip("/") + "/"
        exclude_prefixes = ("tools/gates/", bdir)

    max_scan_bytes = int(cfg.gate_option("filenames", "max_scan_bytes", 2 * 1024 * 1024))
    path_regexes = _path_regexes(cfg)

    versioned: list[str] = []
    dated: list[str] = []
    backups: list[str] = []
    hardcoded_paths: list[str] = []

    for rel in _tracked_files(cfg.repo_root, scan_prefixes):
        if any(rel.startswith(pfx) for pfx in exclude_prefixes):
            continue
        if VERSION_SUFFIX_RE.search(rel):
            versioned.append(rel)
        if DATE_SUFFIX_RE.search(rel):
            dated.append(rel)
        if BACKUP_DIR_RE.search(rel):
            backups.append(rel)
        full = cfg.repo_root / rel
        if full.suffix.lower() in TEXT_EXTS and full.is_file():
            try:
                if full.stat().st_size > max_scan_bytes:
                    continue
                content = full.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            if any(rx.search(content) for rx in path_regexes):
                hardcoded_paths.append(rel)

    return {
        "versioned_py_files": sorted(set(versioned)),
        "dated_code_files": sorted(set(dated)),
        "backup_artifact_files": sorted(set(backups)),
        "hardcoded_local_paths": sorted(set(hardcoded_paths)),
    }


def check(cfg: DevKitConfig, *, write_baseline: bool = False) -> tuple[bool, str]:
    bpath = cfg.repo_root / cfg.baselines_dir / "filenames-baseline.json"
    findings = collect_findings(cfg)
    if write_baseline:
        bpath.parent.mkdir(parents=True, exist_ok=True)
        bpath.write_text(json.dumps(findings, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        counts = {k: len(v) for k, v in findings.items()}
        return True, f"wrote baseline ({counts})"

    require_baseline = bool(cfg.gate_option("filenames", "require_baseline", False))
    if not bpath.is_file() and require_baseline:
        return False, f"baseline missing at {bpath}"
    baseline = json.loads(bpath.read_text(encoding="utf-8")) if bpath.is_file() else {}

    failures: list[str] = []
    for category, current_list in findings.items():
        base_set = set(baseline.get(category, [])) if isinstance(baseline, dict) else set()
        added = sorted(set(current_list) - base_set)
        if added:
            failures.append(f"{category}: +{len(added)} new violation(s): {added[:10]}")

    if failures:
        return False, "; ".join(failures)
    counts = {k: len(v) for k, v in findings.items()}
    return True, f"PASS: {counts}"
