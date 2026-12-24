"""Single source of truth for Risk Tier classification across CI, Merge Queue, and Dispatch.

All repo-specific patterns are loaded from `DevKitConfig` (zero hardcoded project paths).
"""
from __future__ import annotations

from pathlib import Path
import re
from typing import Any, Iterable

from .config import (
    DEFAULT_TIER2_PREFIXES,
    DEFAULT_TIER3_LOCKFILES,
    DEFAULT_TIER3_PATTERNS,
    DEFAULT_TIER3_TEXT_KEYWORDS,
    DevKitConfig,
)

TIER_RANK: dict[str, int] = {"Tier-1": 1, "Tier-2": 2, "Tier-3": 3}

TEST_FILE_SUFFIXES: tuple[str, ...] = (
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

TIER3_RUNTIME_AUTH_SEGMENT_RE = re.compile(
    r"(?:^|(?<=[/_.-]))(auth|oauth|oidc|session|rbac|jwt)(?=[/_.-]|$)"
)

_DECLARED_TIER_LINE_RE = re.compile(
    r"^\s*(?:"
    r"(?:[-*]\s*(?:\[[xX]\]\s*)?)?(?:\*{0,2})(?:风险分级(?:（Risk Tier）|\(Risk Tier\))?|Risk\s+Tier)(?:\*{0,2})\s*[:：]\s*(?:\*{0,2})[`']?(Tier-[123])[`']?"
    r"|"
    r"[-*]\s*\[[xX]\]\s*(?:\*{0,2})[`']?(Tier-[123])[`']?"
    r")(?:\*{0,2})(?:\b|（|\(|\s|$)",
    re.I,
)


def _normalize_rel(rel: str) -> str:
    norm = str(rel or "").replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    return norm.lstrip("/")


def is_test_or_doc_path(rel: str) -> bool:
    """Return True for pure documentation or automated test files (never Tier-3 business gates)."""
    low = _normalize_rel(rel).lower()
    if not low:
        return False
    name = Path(low).name
    if low.endswith(".md") or low.startswith(("docs/", "tests/", ".gitlab/", ".github/issue_template/", ".agents/")):
        return True
    if low in (".github/pull_request_template.md", ".github/labels.yml", ".github/codeowners"):
        return True
    if "/__tests__/" in f"/{low}" or "/tests/" in f"/{low}":
        return True
    if name.endswith(TEST_FILE_SUFFIXES):
        return True
    if name.endswith(".py") and (name.startswith("test_") or name.endswith("_test.py")):
        return True
    return False


def _cfg_patterns(cfg: DevKitConfig | None) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
    if cfg is None:
        return (
            DEFAULT_TIER3_PATTERNS,
            DEFAULT_TIER3_LOCKFILES,
            (),
            DEFAULT_TIER3_TEXT_KEYWORDS,
            DEFAULT_TIER2_PREFIXES,
        )
    return (
        cfg.tier3_patterns,
        cfg.tier3_lockfiles,
        cfg.tier3_auth_paths,
        cfg.tier3_text_keywords,
        cfg.tier2_prefixes,
    )


def _is_auth_segment_excluded(low: str, seg: str, cfg: DevKitConfig | None) -> bool:
    raw_map = getattr(cfg, "tier3_auth_segment_excludes", None) if cfg is not None else None
    if not isinstance(raw_map, dict) or not raw_map:
        return False
    for raw_key, raw_vals in raw_map.items():
        if str(raw_key or "").strip().lower() != seg or not isinstance(raw_vals, (list, tuple)):
            continue
        for raw_prefix in raw_vals:
            trimmed = str(raw_prefix or "").strip()
            if not trimmed or "*" in trimmed:
                continue
            ex = _normalize_rel(trimmed).lower()
            if not ex or ex == "." or ".." in ex.split("/"):
                continue
            if ex.endswith("/"):
                if low.startswith(ex):
                    return True
            elif low == ex or low.startswith(f"{ex}/"):
                return True
    return False


def _match_tier3_reason(norm: str, cfg: DevKitConfig | None = None) -> str:
    low = norm.lower()
    if not low:
        return ""
    patterns, lockfiles, auth_paths, _, _ = _cfg_patterns(cfg)
    if Path(low).name in {lf.lower() for lf in lockfiles}:
        return "lockfile"
    is_doc_or_test = is_test_or_doc_path(low)
    for pat in patterns:
        pl = pat.lower()
        # Keep infra prefixes enforced everywhere; let generic word patterns skip pure docs/tests.
        is_path_rule = "/" in pl or pl.endswith((".yml", ".yaml", ".json"))
        if is_path_rule:
            if low == pl or low.startswith(pl) or pl in low:
                if is_doc_or_test and pl in (".gitlab/", ".github/issue_template/", "docs/", "tests/"):
                    continue
                return f"tier3:{pat}"
        elif not is_doc_or_test and pl in low:
            return f"tier3:{pat}"
    if is_doc_or_test:
        return ""
    for path_rule in auth_paths:
        pr = path_rule.lower()
        if low == pr or (pr.endswith("/") and low.startswith(pr)):
            return f"core-auth:{path_rule}"
    for match in TIER3_RUNTIME_AUTH_SEGMENT_RE.finditer(low):
        seg = match.group(1)
        if not _is_auth_segment_excluded(low, seg, cfg):
            return f"runtime-auth-segment:{seg}"
    return ""


def is_tier3_file(rel: str, cfg: DevKitConfig | None = None) -> bool:
    return bool(_match_tier3_reason(_normalize_rel(rel), cfg))


def is_tier3_text(text: str, cfg: DevKitConfig | None = None) -> bool:
    low = str(text or "").lower()
    _, _, _, keywords, _ = _cfg_patterns(cfg)
    if any(kw.lower() in low for kw in keywords):
        return True
    return bool(TIER3_RUNTIME_AUTH_SEGMENT_RE.search(low))


def explain_files_tier(files: Iterable[str], cfg: DevKitConfig | None = None) -> tuple[str, list[str]]:
    """Return (tier, human-readable triggering reasons) derived strictly from changed file paths."""
    _, _, _, _, tier2_prefixes = _cfg_patterns(cfg)
    tier3_hits: list[str] = []
    tier2_hits: list[str] = []
    for raw in files:
        norm = _normalize_rel(raw)
        if not norm:
            continue
        t3_reason = _match_tier3_reason(norm, cfg)
        if t3_reason:
            tier3_hits.append(f"`{norm}` ({t3_reason})")
            continue
        if is_test_or_doc_path(norm):
            continue
        if norm.startswith(tier2_prefixes):
            tier2_hits.append(f"`{norm}`")
    if tier3_hits:
        return "Tier-3", tier3_hits[:5]
    if tier2_hits:
        return "Tier-2", tier2_hits[:5]
    return "Tier-1", ["纯文档/测试/模板改动"]


def classify_files_tier(files: Iterable[str], cfg: DevKitConfig | None = None) -> str:
    tier, _ = explain_files_tier(files, cfg)
    return tier


def parse_declared_mr_tier(mr: dict[str, Any]) -> str:
    """Parse explicit Tier declaration from MR/PR labels or structured description lines.

    Ignores template placeholders like `<Tier-1 | Tier-2 | Tier-3>`, unchecked boxes `- [ ] Tier-3`,
    and section headers like `## Tier-3` so default templates never self-poison into Tier-3.
    """
    best = "Tier-1"
    for raw_label in mr.get("labels") or []:
        low = str(raw_label or "").strip().lower()
        if low in ("tier-3", "tier:3"):
            return "Tier-3"
        if low in ("tier-2", "tier:2"):
            best = "Tier-2"

    desc = str(mr.get("description") or "")
    for raw_line in desc.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        low_line = line.lower()
        if sum(1 for tok in ("tier-1", "tier-2", "tier-3") if tok in low_line) > 1:
            continue
        if re.match(r"^[-*]\s*\[\s\]", line):
            continue
        match = _DECLARED_TIER_LINE_RE.match(line)
        if match:
            tok = match.group(1) or match.group(2)
            found = f"Tier-{tok[-1]}"
            if TIER_RANK[found] > TIER_RANK[best]:
                best = found
    return best


def explain_mr_tier(
    mr: dict[str, Any],
    changed_files: Iterable[str] | None = None,
    cfg: DevKitConfig | None = None,
) -> tuple[str, list[str]]:
    file_tier, reasons = explain_files_tier(changed_files or [], cfg)
    declared = parse_declared_mr_tier(mr)
    if TIER_RANK[file_tier] >= TIER_RANK[declared]:
        return file_tier, reasons
    return declared, [f"MR/PR 显式声明/标签 `{declared}`"]


def classify_mr_tier(
    mr: dict[str, Any],
    changed_files: Iterable[str] | None = None,
    cfg: DevKitConfig | None = None,
) -> str:
    """Return conservative Risk Tier: max(file-derived tier, explicit MR/PR declaration/label)."""
    tier, _ = explain_mr_tier(mr, changed_files, cfg)
    return tier
