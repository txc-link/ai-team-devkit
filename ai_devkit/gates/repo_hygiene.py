"""Gate: Repository hygiene (large tracked blobs, nested artifacts, top-level dir allowlist & broken doc links)."""
from __future__ import annotations

import json
from pathlib import Path
import re
import subprocess

from ..config import DevKitConfig

FORBIDDEN_PARTS = frozenset({".git", "node_modules", ".venv", "__pycache__", ".pytest_cache", ".next"})
FORBIDDEN_SUFFIXES = frozenset({".sqlite", ".sqlite3", ".pyc"})
MD_LINK_RE = re.compile(r"\[[^\]]+\]\(([^)#]+)(?:#[^)]*)?\)")
SKIP_LINK_PREFIXES = ("http://", "https://", "mailto:", "file://", "/", "data:", "conversation://")
DEFAULT_ALLOWED_TOP_DIRS = frozenset(
    {
        "docs",
        "tools",
        "packages",
        "plugins",
        "apps",
        "contracts",
        "deploy",
        "tests",
        ".gitlab",
        ".github",
        ".agents",
    }
)


def _tracked_files(repo_root: Path) -> list[str]:
    proc = subprocess.run(["git", "-C", str(repo_root), "ls-files"], capture_output=True, text=True)
    if proc.returncode == 0 and proc.stdout.strip():
        return sorted(ln.strip().replace("\\", "/") for ln in proc.stdout.splitlines() if ln.strip())
    return sorted(
        str(p.relative_to(repo_root)).replace("\\", "/")
        for p in repo_root.rglob("*")
        if p.is_file() and ".git" not in p.parts
    )


def _norm_prefixes(raw: object, default: tuple[str, ...]) -> tuple[str, ...]:
    if isinstance(raw, (list, tuple)):
        return tuple(str(x).replace("\\", "/").strip("/") + "/" for x in raw if str(x).strip("/"))
    return default


def collect_issues(cfg: DevKitConfig) -> dict[str, list[str]]:
    scan_prefixes = _norm_prefixes(cfg.gate_option("repo_hygiene", "scan_prefixes", None), ())
    doc_prefixes = _norm_prefixes(cfg.gate_option("repo_hygiene", "doc_prefixes", None), ("docs/",))

    large_blobs: list[str] = []
    dirty_paths: list[str] = []
    top_dirs: set[str] = set()
    broken_links: list[str] = []

    for rel in _tracked_files(cfg.repo_root):
        if "/" in rel:
            top_dirs.add(rel.split("/", 1)[0])
        fp = cfg.repo_root / rel
        if not fp.is_file():
            continue
        parts = set(Path(rel).parts[:-1])
        if parts & FORBIDDEN_PARTS or fp.suffix.lower() in FORBIDDEN_SUFFIXES:
            dirty_paths.append(rel)
        in_scan_scope = (not scan_prefixes) or any(rel.startswith(pfx) for pfx in scan_prefixes)
        if in_scan_scope:
            try:
                if fp.stat().st_size > cfg.max_blob_bytes:
                    large_blobs.append(rel)
            except OSError:
                pass
        if rel.lower().endswith(".md") and doc_prefixes and any(rel.startswith(pfx) for pfx in doc_prefixes):
            text = fp.read_text(encoding="utf-8", errors="ignore")
            for match in MD_LINK_RE.finditer(text):
                target = match.group(1).strip()
                if not target or target.startswith(SKIP_LINK_PREFIXES):
                    continue
                resolved = (fp.parent / target).resolve()
                if not resolved.exists():
                    broken_links.append(f"{rel} -> {target}")

    return {
        "large_blobs": sorted(set(large_blobs)),
        "dirty_paths": sorted(set(dirty_paths)),
        "top_level_dirs": sorted(top_dirs),
        "broken_doc_links": sorted(set(broken_links)),
    }


def check(cfg: DevKitConfig, *, write_baseline: bool = False) -> tuple[bool, str]:
    bpath = cfg.repo_root / cfg.baselines_dir / "repo-hygiene-baseline.json"
    state = collect_issues(cfg)
    raw_allowed = cfg.gate_option("repo_hygiene", "allowed_top_dirs", None)
    has_allowed_opt = isinstance(raw_allowed, (list, tuple))

    existing_base: dict[str, object] = {}
    if bpath.is_file():
        loaded = json.loads(bpath.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            existing_base = loaded

    if write_baseline:
        bpath.parent.mkdir(parents=True, exist_ok=True)
        if "large_files_gt_1mb" in existing_base:
            payload: dict[str, list[str]] = {
                "top_level_dirs": state["top_level_dirs"],
                "nested_forbidden": state["dirty_paths"],
                "large_files_gt_1mb": state["large_blobs"],
                "broken_doc_links": state["broken_doc_links"],
            }
        else:
            payload = {
                "large_blobs": state["large_blobs"],
                "dirty_paths": state["dirty_paths"],
                "broken_doc_links": state["broken_doc_links"],
            }
            if has_allowed_opt or "top_level_dirs" in existing_base:
                payload["top_level_dirs"] = state["top_level_dirs"]
        bpath.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        return (
            True,
            f"wrote baseline ({len(state['large_blobs'])} large, {len(state['dirty_paths'])} dirty, "
            f"{len(state['broken_doc_links'])} broken links)",
        )

    failures: list[str] = []
    if has_allowed_opt or "top_level_dirs" in existing_base:
        allowed_set = (
            {str(x).strip().strip("/") for x in raw_allowed if str(x).strip("/")}
            if has_allowed_opt
            else set(DEFAULT_ALLOWED_TOP_DIRS)
        )
        base_top = set(existing_base.get("top_level_dirs", [])) if isinstance(existing_base.get("top_level_dirs"), list) else set()
        new_top = sorted(set(state["top_level_dirs"]) - base_top - allowed_set)
        if new_top:
            failures.append(f"top_level_dirs: unexpected new top-level dir(s): {new_top[:5]}")

    base_large = set(existing_base.get("large_blobs", [])) | set(existing_base.get("large_files_gt_1mb", []))
    base_dirty = set(existing_base.get("dirty_paths", [])) | set(existing_base.get("nested_forbidden", []))
    base_broken = set(existing_base.get("broken_doc_links", []))

    for key, base_set in (
        ("large_blobs", base_large),
        ("dirty_paths", base_dirty),
        ("broken_doc_links", base_broken),
    ):
        added = sorted(set(state[key]) - base_set)
        if added:
            failures.append(f"{key}: +{len(added)} new violation(s): {added[:5]}")

    if failures:
        return False, "; ".join(failures)
    return (
        True,
        f"PASS: large_blobs={len(state['large_blobs'])}, dirty_paths={len(state['dirty_paths'])}, "
        f"broken_doc_links={len(state['broken_doc_links'])}",
    )
