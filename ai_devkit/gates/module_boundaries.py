"""Gate: Configurable layered architecture boundary guard (`gates.boundary_rules` in `.ai-devkit.yml`)."""
from __future__ import annotations

import ast
from pathlib import Path

from ..config import DevKitConfig


def _imported_modules(fp: Path) -> list[str]:
    try:
        tree = ast.parse(fp.read_text(encoding="utf-8", errors="ignore"))
    except SyntaxError:
        return []
    mods: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            mods.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            mods.append(node.module)
    return mods


def check(cfg: DevKitConfig, *, write_baseline: bool = False) -> tuple[bool, str]:
    del write_baseline
    if not cfg.boundary_rules:
        return True, "PASS: no custom boundary_rules configured"

    violations: list[str] = []
    for rule in cfg.boundary_rules:
        if not isinstance(rule, dict):
            continue
        name = str(rule.get("name") or "unnamed-rule")
        src_prefix = str(rule.get("source_prefix") or "").strip().strip("/")
        forbidden = [str(x).strip() for x in (rule.get("forbidden_prefixes") or []) if str(x).strip()]
        if not src_prefix or not forbidden:
            continue
        src_dir = cfg.repo_root / src_prefix
        if not src_dir.is_dir():
            continue
        for fp in sorted(src_dir.rglob("*.py")):
            rel = str(fp.relative_to(cfg.repo_root)).replace("\\", "/")
            for mod in _imported_modules(fp):
                for bad in forbidden:
                    if mod == bad.rstrip(".") or mod.startswith(bad):
                        violations.append(f"[{name}] {rel} imports forbidden '{mod}'")
                        break
    if violations:
        return False, "; ".join(violations[:10])
    return True, f"PASS: {len(cfg.boundary_rules)} boundary rule(s) satisfied"
