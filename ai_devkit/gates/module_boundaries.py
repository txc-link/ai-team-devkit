"""Gate: Configurable layered architecture boundary guard (`gates.boundary_rules` in `.ai-devkit.yml`)."""
from __future__ import annotations

import ast
from pathlib import Path

from ..config import DevKitConfig

SKIP_DIRS = frozenset({".git", "node_modules", ".next", "__pycache__", ".venv", "venv"})


def _imported_modules(fp: Path) -> list[str]:
    try:
        tree = ast.parse(fp.read_text(encoding="utf-8", errors="ignore"))
    except SyntaxError:
        return []
    mods: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            mods.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            mods.append(node.module)
    return mods


def _iter_rule_py_files(repo_root: Path, prefixes: list[str]) -> list[Path]:
    found: list[Path] = []
    seen: set[Path] = set()
    for pfx in prefixes:
        src_dir = repo_root / pfx
        if not src_dir.is_dir():
            continue
        for fp in sorted(src_dir.rglob("*.py")):
            rel_parts = fp.relative_to(repo_root).parts
            if SKIP_DIRS & set(rel_parts):
                continue
            if fp not in seen:
                seen.add(fp)
                found.append(fp)
    return found


def _matches_forbidden_prefix(mod: str, bad: str) -> bool:
    if bad.endswith("."):
        return mod == bad.rstrip(".") or mod.startswith(bad)
    top = mod.split(".", 1)[0]
    return top == bad or top.startswith(bad) or mod == bad or mod.startswith(bad + ".")


def check(cfg: DevKitConfig, *, write_baseline: bool = False) -> tuple[bool, str]:
    del write_baseline
    if not cfg.boundary_rules:
        return True, "PASS: no custom boundary_rules configured"

    violations: list[str] = []
    for rule in cfg.boundary_rules:
        if not isinstance(rule, dict):
            continue
        name = str(rule.get("name") or "unnamed-rule")
        hint = str(rule.get("hint") or "").strip()
        suffix = f" ({hint})" if hint else ""

        prefixes: list[str] = []
        single_src = str(rule.get("source_prefix") or "").replace("\\", "/").strip().strip("/")
        if single_src:
            prefixes.append(single_src)
        multi_src = rule.get("source_prefixes")
        if isinstance(multi_src, (list, tuple)):
            for item in multi_src:
                cleaned = str(item).replace("\\", "/").strip().strip("/")
                if cleaned and cleaned not in prefixes:
                    prefixes.append(cleaned)

        forbidden_prefixes = [str(x).strip() for x in (rule.get("forbidden_prefixes") or []) if str(x).strip()]
        forbidden_modules = [str(x).strip() for x in (rule.get("forbidden_modules") or []) if str(x).strip()]
        forbidden_tokens = [str(x) for x in (rule.get("forbidden_tokens") or []) if str(x)]
        raw_targets = rule.get("target_files")
        target_files = (
            [str(x).replace("\\", "/").strip("/") for x in raw_targets if str(x).strip("/")]
            if isinstance(raw_targets, (list, tuple))
            else []
        )

        py_files = _iter_rule_py_files(cfg.repo_root, prefixes) if (prefixes and (forbidden_prefixes or forbidden_modules)) else []
        for fp in py_files:
            rel = str(fp.relative_to(cfg.repo_root)).replace("\\", "/")
            for mod in _imported_modules(fp):
                matched = False
                for bad in forbidden_prefixes:
                    if _matches_forbidden_prefix(mod, bad):
                        violations.append(f"[{name}] {rel} imports forbidden '{mod}'{suffix}")
                        matched = True
                        break
                if matched:
                    continue
                for banned in forbidden_modules:
                    if mod == banned or mod.startswith(banned + "."):
                        violations.append(f"[{name}] {rel} imports forbidden module '{mod}'{suffix}")
                        break

        if forbidden_tokens:
            token_paths = (
                [cfg.repo_root / t for t in target_files]
                if target_files
                else _iter_rule_py_files(cfg.repo_root, prefixes)
            )
            for fp in token_paths:
                if not fp.is_file():
                    continue
                rel = str(fp.relative_to(cfg.repo_root)).replace("\\", "/")
                txt = fp.read_text(encoding="utf-8", errors="ignore")
                for token in forbidden_tokens:
                    if token in txt:
                        violations.append(f"[{name}] {rel} contains forbidden token {token!r}{suffix}")

    if violations:
        return False, "; ".join(violations[:10])
    return True, f"PASS: {len(cfg.boundary_rules)} boundary rule(s) satisfied"
