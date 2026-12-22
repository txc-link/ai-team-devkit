"""Native cross-vendor two-team Separation of Duties (SoD) metadata validation (stdlib-only)."""
from __future__ import annotations

import os
import re
from typing import Any, Iterable, Mapping

from ..config import DevKitConfig

VALID_REVIEW_VERDICTS: tuple[str, ...] = ("APPROVE", "MINOR_REVISION", "MAJOR_REVISION", "REJECT")
TWO_TEAM_TEMPLATE_MARKERS: tuple[str, ...] = ("Independent-Reviewer", "Review-Verdict")
TRUTHY_FLAG_VALUES: frozenset[str] = frozenset({"1", "true", "yes", "on"})

_FIELD_PATTERN = (
    r"^[ \t]*(?:[-*][ \t]*)?(?:\*{0,2})(?:[^:\n：]*[（(])?%s(?:[）)])?(?:\*{0,2})[ \t]*[:：][ \t]*([^\n]*?)[ \t]*$"
)
TRAILER_REVIEWER_RE = re.compile(_FIELD_PATTERN % "Independent-Reviewer", re.M | re.I)
TRAILER_VERDICT_RE = re.compile(_FIELD_PATTERN % "Review-Verdict", re.M | re.I)
TRAILER_AUTHOR_MODEL_FIELD_RE = re.compile(_FIELD_PATTERN % "AI-Author-Model", re.M | re.I)
TRAILER_COMMIT_MODEL_RE = re.compile(r"^AI-Author-Model:\s*([a-zA-Z0-9._-]+)\s*$", re.M | re.I)

_MODEL_FAMILIES: dict[str, str] = {
    **dict.fromkeys(("claude", "opus", "sonnet", "haiku", "anthropic"), "anthropic"),
    **dict.fromkeys(("gpt", "openai", "codex", "chatgpt", "o1", "o3", "o4"), "openai"),
    "gemini": "google",
    "google": "google",
    "llama": "meta",
    "meta": "meta",
    "deepseek": "deepseek",
    "qwen": "qwen",
    "glm": "glm",
    "zhipu": "glm",
    "bigmodel": "glm",
    "mistral": "mistral",
    "human": "human",
}
_PLACEHOLDERS: frozenset[str] = frozenset(
    {"tbd", "todo", "n/a", "na", "none", "pending", "待评审", "待审阅", "待定", "无", "-", "..."}
)


def is_truthy_flag(val: object) -> bool:
    """Return True for canonical truthy env/config values (`1`, `true`, `yes`, `on`)."""
    if isinstance(val, bool):
        return val
    if isinstance(val, int):
        return val == 1
    return str(val or "").strip().lower() in TRUTHY_FLAG_VALUES


def clean_meta_value(raw: str) -> str:
    """Strip surrounding whitespace and inline markdown quoting characters."""
    return str(raw or "").strip().strip("`*'\"").strip()


def is_placeholder(val: str) -> bool:
    """Return True when metadata text is empty, angle-bracketed placeholder, or a TBD token."""
    cleaned = clean_meta_value(val)
    return not cleaned or (cleaned.startswith("<") and cleaned.endswith(">")) or cleaned.lower() in _PLACEHOLDERS


def model_families(raw: str) -> set[str]:
    """Normalize a free-form model/reviewer identifier to canonical vendor family set."""
    low = clean_meta_value(raw).lower()
    alnum_tokens = re.findall(r"[a-z0-9]+", low)
    alpha_tokens = re.findall(r"[a-z]+", low)
    known = {_MODEL_FAMILIES[tok] for tok in (*alnum_tokens, *alpha_tokens) if tok in _MODEL_FAMILIES}
    return known if known else ({alnum_tokens[0]} if alnum_tokens else set())


def is_two_team_review_required(
    cfg: DevKitConfig | None = None,
    *,
    env: Mapping[str, str] | None = None,
    env_prefix: str = "",
) -> bool:
    """Return True if strict two-team SoD review is enabled by env or `.ai-devkit.yml`.

    Monotonic fail-closed: an unset or falsy env fallback never downgrades a `true` config value.
    """
    src = env if env is not None else os.environ
    p = (env_prefix or (cfg.env_prefix if cfg is not None else "") or "AI_DEVKIT").upper().strip("_")
    keys: list[str] = []
    if p and p != "AI_DEVKIT":
        keys.append(f"{p}_REQUIRE_TWO_TEAM_REVIEW")
    keys.append("AI_DEVKIT_REQUIRE_TWO_TEAM_REVIEW")
    if any(is_truthy_flag(src.get(key)) for key in keys):
        return True
    if cfg is not None:
        if is_truthy_flag(cfg.require_two_team_review):
            return True
        if is_truthy_flag(cfg.gate_option("mr_hygiene", "require_two_team_review", None)):
            return True
    return False


def check_two_team_review_metadata(
    text: str,
    *,
    author_model: str = "",
    commit_authors: Iterable[str] = (),
    require_verdict: bool | None = None,
    env: Mapping[str, str] | None = None,
    env_prefix: str = "AI_DEVKIT",
    cfg: DevKitConfig | None = None,
) -> list[str]:
    """Validate two-team reviewer metadata, verdict, author consistency, and vendor-family SoD."""
    must = (
        is_two_team_review_required(cfg, env=env, env_prefix=env_prefix)
        if require_verdict is None
        else bool(require_verdict)
    )
    body = text or ""
    rev_matches = list(TRAILER_REVIEWER_RE.finditer(body))
    ver_matches = list(TRAILER_VERDICT_RE.finditer(body))
    auth_matches = list(TRAILER_AUTHOR_MODEL_FIELD_RE.finditer(body))

    errs = [
        f"duplicate {label} line(s) ({len(matches)}); only one allowed"
        for label, matches in (("Independent-Reviewer", rev_matches), ("Review-Verdict", ver_matches))
        if len(matches) > 1
    ]

    auth_vals = [clean_meta_value(m.group(1)) for m in auth_matches if not is_placeholder(m.group(1))]
    auth_conflict = len({frozenset(model_families(v)) for v in auth_vals}) > 1
    if auth_conflict:
        errs.append(f"conflicting AI-Author-Model lines ({auth_vals}); entries must share one model family")

    reviewer = clean_meta_value(rev_matches[0].group(1)) if len(rev_matches) == 1 else ""
    verdict = clean_meta_value(ver_matches[0].group(1)) if len(ver_matches) == 1 else ""
    body_author = "" if (auth_conflict or not auth_vals) else auth_vals[0]

    has_rev = not is_placeholder(reviewer)
    has_ver = not is_placeholder(verdict)
    need_review = must or has_rev or has_ver
    if not need_review and not errs:
        return []

    if need_review and len(rev_matches) <= 1 and not has_rev:
        errs.append("Independent-Reviewer is missing, empty, or placeholder")
    if need_review and len(ver_matches) <= 1 and not has_ver:
        errs.append(
            f"Review-Verdict is missing, empty, or placeholder (expected {', '.join(VALID_REVIEW_VERDICTS)})"
        )
    elif need_review and len(ver_matches) <= 1 and verdict.upper() not in VALID_REVIEW_VERDICTS:
        errs.append(f"Review-Verdict {verdict!r} invalid; expected {', '.join(VALID_REVIEW_VERDICTS)}")
    elif need_review and len(ver_matches) <= 1 and must and verdict.upper() != "APPROVE":
        errs.append(f"Review-Verdict must be APPROVE when two-team review is required (got {verdict.upper()})")

    commit_fams: set[str] = set()
    for entry in commit_authors:
        if not is_placeholder(entry):
            commit_fams.update(model_families(entry))
    body_fams = model_families(body_author) if not is_placeholder(body_author) else set()
    arg_fams = model_families(author_model) if not is_placeholder(author_model) else set()

    if body_fams and commit_fams and not (body_fams & commit_fams):
        errs.append(
            f"AI-Author-Model mismatch between PR body ({body_author!r}) and commit trailer ({sorted(commit_fams)})"
        )

    author_fams = commit_fams | arg_fams | body_fams
    if must and not author_fams:
        errs.append("AI-Author-Model missing for two-team SoD verification")
    if author_fams and has_rev and (author_fams & model_families(reviewer)):
        errs.append(
            f"two-team SoD violation: Independent-Reviewer ({reviewer!r}) shares vendor family with author ({sorted(author_fams)})"
        )
    return errs


def extract_commit_author_models(commit_messages: Iterable[str]) -> set[str]:
    """Extract non-placeholder `AI-Author-Model` trailer values from commit messages."""
    return {
        clean_meta_value(m.group(1))
        for msg in commit_messages
        for m in TRAILER_COMMIT_MODEL_RE.finditer(msg or "")
        if not is_placeholder(m.group(1))
    }


def is_auto_tier2_two_team_enabled(
    cfg: DevKitConfig | None = None,
    *,
    explicit: bool | None = None,
    env: Mapping[str, str] | None = None,
) -> bool:
    """Return True if L3 Tier-2 auto-enqueue with native two-team SoD is enabled (default False)."""
    if explicit is not None:
        return bool(explicit)
    if cfg is not None and is_truthy_flag(cfg.auto_tier2_two_team):
        return True
    src = env if env is not None else os.environ
    p = (cfg.env_prefix if cfg is not None else "AI_DEVKIT").upper().strip("_")
    keys: list[str] = []
    if p and p != "AI_DEVKIT":
        keys.append(f"{p}_AUTO_TIER2_TWO_TEAM")
    keys.append("AI_DEVKIT_AUTO_TIER2_TWO_TEAM")
    return any(is_truthy_flag(src.get(key)) for key in keys)


def verify_two_team_sod_for_mr(
    mr: Mapping[str, Any],
    *,
    commit_authors: Iterable[str] = (),
    commits_verified: bool = True,
) -> tuple[bool, str]:
    """Verify strict two-team SoD (`APPROVE` + cross-vendor + commit consistency) for a PR/MR."""
    if not commits_verified:
        return False, "unable to verify commit AI-Author-Model trailers for two-team SoD"
    desc = str(mr.get("description") or mr.get("body") or "")
    errs = check_two_team_review_metadata(desc, commit_authors=commit_authors, require_verdict=True)
    if errs:
        return False, "; ".join(errs[:4])
    return True, "two-team SoD APPROVE verified"
