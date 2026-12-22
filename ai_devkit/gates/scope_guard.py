"""`Allowed-Paths` scope-creep guard for PR/MR bodies & `.agent-state/handoff.json` (stdlib-only)."""
from __future__ import annotations

import fnmatch
import json
import os
from pathlib import Path
import re
from typing import Mapping

from ..config import DevKitConfig
from .two_team_sod import clean_meta_value, is_placeholder, is_truthy_flag

_ALLOWED_FIELD_RE = re.compile(
    r"^[ \t]*(?:[-*][ \t]*)?(?:\*{0,2})(?:[^:\n：]*[（(])?Allowed-Paths(?:[）)])?(?:\*{0,2})[ \t]*[:：][ \t]*([^\n]*?)[ \t]*$",
    re.M | re.I,
)
_TOKEN_SPLIT_RE = re.compile(r"[,;\s]+")


def _strip_path_token(raw: str) -> str:
    tok = str(raw or "").strip().strip("`'\"")
    return tok.strip().replace("\\", "/").lstrip("./")


def parse_allowed_paths_from_text(text: str) -> list[str]:
    """Extract normalized non-placeholder `Allowed-Paths` patterns from PR/MR body text."""
    patterns: list[str] = []
    seen: set[str] = set()
    for match in _ALLOWED_FIELD_RE.finditer(text or ""):
        raw = match.group(1)
        for tok in _TOKEN_SPLIT_RE.split(raw):
            cleaned = _strip_path_token(tok)
            if not cleaned or is_placeholder(cleaned):
                continue
            if cleaned not in seen:
                seen.add(cleaned)
                patterns.append(cleaned)
    return patterns


def load_allowed_paths_from_handoff(repo_root: Path | None) -> list[str]:
    """Load `allowed_paths` list from `.agent-state/handoff.json` if present."""
    if repo_root is None:
        return []
    fp = repo_root / ".agent-state" / "handoff.json"
    if not fp.is_file():
        return []
    try:
        data = json.loads(fp.read_text(encoding="utf-8"))
    except Exception:
        return []
    raw_list = data.get("allowed_paths") if isinstance(data, dict) else None
    if not isinstance(raw_list, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in raw_list:
        cleaned = clean_meta_value(str(item)).replace("\\", "/").lstrip("./")
        if cleaned and not is_placeholder(cleaned) and cleaned not in seen:
            seen.add(cleaned)
            out.append(cleaned)
    return out


def resolve_allowed_paths(repo_root: Path | None, pr_body: str = "") -> tuple[list[str], str]:
    """Resolve `(patterns, source)` preferring PR/MR body over `.agent-state/handoff.json`."""
    from_body = parse_allowed_paths_from_text(pr_body)
    if from_body:
        return from_body, "pr_body"
    from_handoff = load_allowed_paths_from_handoff(repo_root)
    if from_handoff:
        return from_handoff, "handoff"
    return [], "none"


def path_matches_allowed(rel: str, pattern: str) -> bool:
    """Return True if repo-relative file matches exact path, directory prefix, or glob pattern."""
    norm_rel = rel.replace("\\", "/").lstrip("./")
    norm_pat = pattern.replace("\\", "/").lstrip("./")
    if not norm_rel or not norm_pat:
        return False
    if norm_pat.endswith("/"):
        return norm_rel.startswith(norm_pat)
    if any(ch in norm_pat for ch in ("*", "?", "[")):
        return fnmatch.fnmatch(norm_rel, norm_pat)
    if norm_rel == norm_pat or norm_rel.startswith(norm_pat + "/"):
        return True
    return False


def _is_ignorable_non_business(rel: str) -> bool:
    low = rel.replace("\\", "/").lower()
    return (
        low.startswith(("tests/", "docs/", ".github/", ".gitlab/", ".agents/", "tools/gates/baselines/"))
        or low.endswith(".md")
    )


_OVERLY_BROAD_PATTERNS = frozenset({"", ".", "*", "**", "*/*", "**/*", "*/**", "**/**"})


def is_overly_broad_pattern(pattern: str) -> bool:
    """Return True if an `Allowed-Paths` pattern matches essentially the entire repository."""
    norm = pattern.strip().replace("\\", "/").strip("/")
    while norm.startswith("./"):
        norm = norm[2:]
    return norm in _OVERLY_BROAD_PATTERNS or bool(re.fullmatch(r"[\*/]+", norm))


def check_allowed_paths_scope(
    changed_files: list[str],
    allowed_paths: list[str],
    *,
    ignore_non_business: bool = False,
) -> tuple[bool, list[str], str]:
    """Check whether changed files stay within declared `Allowed-Paths` patterns."""
    if not allowed_paths:
        return True, [], "no Allowed-Paths declared"
    for pat in allowed_paths:
        if is_overly_broad_pattern(pat):
            return False, list(changed_files), f"overly broad Allowed-Paths wildcard pattern rejected: {pat!r}"
    out_of_scope: list[str] = []
    for rel in changed_files:
        norm = rel.replace("\\", "/").lstrip("./")
        if not norm:
            continue
        if ignore_non_business and _is_ignorable_non_business(norm):
            continue
        if not any(path_matches_allowed(norm, pat) for pat in allowed_paths):
            out_of_scope.append(norm)
    if out_of_scope:
        sample = ", ".join(out_of_scope[:5])
        return False, out_of_scope, f"out-of-scope file(s) outside Allowed-Paths ({', '.join(allowed_paths[:4])}): {sample}"
    return True, [], f"all {len(changed_files)} file(s) within Allowed-Paths"


def evaluate_pr_scope_for_mq(
    cfg: DevKitConfig,
    desc_text: str,
    changed_files: list[str],
    *,
    env: Mapping[str, str] | None = None,
) -> tuple[bool, str]:
    """Return `(scope_violation, reason)` for merge-queue Tier-2 auto-enqueue decisions."""
    pats = parse_allowed_paths_from_text(desc_text)
    if pats:
        ok, _, msg = check_allowed_paths_scope(changed_files, pats)
        return (not ok), ("" if ok else msg)
    if is_allowed_paths_required(cfg, env=env):
        return True, "Allowed-Paths declaration missing (required by config)"
    return False, ""


def is_allowed_paths_required(
    cfg: DevKitConfig | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> bool:
    """Return True if `Allowed-Paths` declaration is mandatory on `ai/*` branches."""
    src = env if env is not None else os.environ
    p = (cfg.env_prefix if cfg is not None else "AI_DEVKIT").upper().strip("_")
    keys: list[str] = ["AI_DEVKIT_REQUIRE_ALLOWED_PATHS"]
    if p and p != "AI_DEVKIT":
        keys.insert(0, f"{p}_REQUIRE_ALLOWED_PATHS")
    if any(is_truthy_flag(src.get(k)) for k in keys):
        return True
    if cfg is not None:
        if is_truthy_flag(getattr(cfg, "require_allowed_paths", False)):
            return True
        if is_truthy_flag(cfg.gate_option("mr_hygiene", "require_allowed_paths", None)):
            return True
    return False
