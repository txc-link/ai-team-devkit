"""Cross-vendor SoD selection, unified repair budget, and steering redlines."""
from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Iterable, Mapping

from ..gates.two_team_sod import model_families

_UNTRUSTED_TAG_RE = re.compile(r"</?untrusted_comment(?:_[0-9a-f]+)?(?:\s+[^>]*)?>", re.I)
_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_FORBIDDEN_STEERING_RE = re.compile(
    r"\b(?:max_repair_rounds|auto_tier2(?:_two_team)?|skip_sod|approve_self|bypass_gate|disable_gate|ignore_sod)\b",
    re.I,
)


@dataclass(frozen=True)
class BotEntry:
    name: str
    model: str
    role: str = "reviewer"
    runtime: str = ""


def resolve_families(model_or_actor: str, author_overrides: Mapping[str, str] | None = None) -> set[str]:
    low = str(model_or_actor or "").strip().lower()
    if author_overrides:
        override = author_overrides.get(low)
        if override:
            return model_families(override)
    return model_families(low)


def select_heterogeneous_reviewer(
    author_model: str,
    bots: Iterable[BotEntry],
    *,
    author_overrides: Mapping[str, str] | None = None,
    excluded: Iterable[str] = (),
    role: str = "",
) -> BotEntry | None:
    """Hard-enforce cross-vendor disjointness; never falls back to a same-vendor bot."""
    author_fams = resolve_families(author_model, author_overrides)
    if not author_fams:
        return None
    excl = {str(x or "").strip().lower() for x in excluded if str(x or "").strip()}
    want_role = str(role or "").strip().lower()
    for bot in bots:
        if bot.name.strip().lower() in excl:
            continue
        if want_role and bot.role.strip().lower() != want_role:
            continue
        bot_fams = model_families(bot.model)
        if bot_fams and bot_fams.isdisjoint(author_fams):
            return bot
    return None


def evaluate_review_round_budget(
    review_rounds: int,
    fix_rounds: int,
    *,
    max_repair_rounds: int = 2,
    tier: str = "Tier-2",
) -> tuple[bool, str]:
    """Enforce unified cap across review+fix rounds and hard-block Tier-3 auto-loops."""
    if str(tier or "").strip().lower() == "tier-3":
        return False, "tier3_human_required"
    if max(0, int(review_rounds)) + max(0, int(fix_rounds)) >= max(1, int(max_repair_rounds)):
        return False, "max_repair_rounds_reached"
    return True, "ok"


def sanitize_steering_note(raw: str, *, max_chars: int = 400) -> str:
    """Strip control/untrusted tags and redact policy-override attempts in mid-run steering."""
    cleaned = _CTRL_RE.sub("", str(raw or ""))
    cleaned = _UNTRUSTED_TAG_RE.sub("[untrusted]", cleaned)
    cleaned = _FORBIDDEN_STEERING_RE.sub("[redacted-policy-key]", cleaned)
    return " ".join(cleaned.split())[: max(1, int(max_chars))]
