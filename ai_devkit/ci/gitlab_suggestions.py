"""Native GitLab Code Suggestions formatter for localized deterministic MR review fixes (stdlib-only)."""
from __future__ import annotations

import os
import re
from typing import Any, Mapping

from ..config import DevKitConfig

MAX_SUGGESTION_LINES = 30
MAX_SUGGESTION_CHARS = 2000
MAX_SUGGESTION_OFFSET = 15

_SUGGESTION_FENCE_RE = re.compile(
    r"(`{3,})suggestion(?::-(\d+)\+(\d+))?[ \t]*\r?\n(.*?)\r?\n\1",
    re.S,
)
_GENERIC_FENCE_RE = re.compile(r"^\s*(`{3,})[A-Za-z0-9_.:+-]*[ \t]*\r?\n(.*?)\r?\n\1\s*$", re.S)
_BACKTICK_RUN_RE = re.compile(r"`+")
_TRUTHY = frozenset({"1", "true", "yes", "on"})
_FALSY = frozenset({"0", "false", "no", "off"})


def is_gitlab_suggestions_enabled(
    cfg: DevKitConfig | None = None,
    *,
    explicit: bool | None = None,
    env: Mapping[str, str] | None = None,
) -> bool:
    """Return True when native GitLab ```suggestion blocks should be emitted (Expand-Contract default: True)."""
    if explicit is not None:
        return bool(explicit)
    src = env if env is not None else os.environ
    p = (cfg.env_prefix if cfg is not None else "AI_DEVKIT").upper().strip("_")
    keys = ["AI_DEVKIT_GITLAB_SUGGESTIONS", "GITLAB_SUGGESTIONS"]
    if p and p != "AI_DEVKIT":
        keys.insert(0, f"{p}_GITLAB_SUGGESTIONS")
    for key in keys:
        raw = src.get(key)
        if raw is None or not str(raw).strip():
            continue
        low = str(raw).strip().lower()
        if low in _FALSY:
            return False
        if low in _TRUTHY:
            return True
    return True


def _parse_offset(val: Any) -> int | None:
    if val is None or val == "":
        return 0
    if isinstance(val, bool):
        return None
    try:
        num = int(val)
    except (TypeError, ValueError):
        return None
    if num < 0 or num > MAX_SUGGESTION_OFFSET:
        return None
    return num


def _sanitize_code(raw: str) -> str | None:
    text = str(raw or "").replace("\r\n", "\n").replace("\r", "\n")
    m_sug = _SUGGESTION_FENCE_RE.search(text)
    if m_sug and text.strip().startswith("`"):
        text = m_sug.group(4)
    else:
        m_gen = _GENERIC_FENCE_RE.match(text)
        if m_gen:
            text = m_gen.group(2)
    code = text.rstrip("\n")
    if not code.strip():
        return None
    if len(code) > MAX_SUGGESTION_CHARS or len(code.splitlines()) > MAX_SUGGESTION_LINES:
        return None
    if "diff --git " in code or ("\n--- a/" in f"\n{code}" and "\n+++ b/" in f"\n{code}"):
        return None
    return code


def extract_suggestion_spec(finding: Mapping[str, Any]) -> dict[str, Any] | None:
    """Extract a validated `{code, lines_above, lines_below}` spec for localized deterministic fixes."""
    if not isinstance(finding, Mapping):
        return None
    raw_sug: Any = None
    for key in ("suggestion", "suggested_code", "replacement_code"):
        if finding.get(key):
            raw_sug = finding.get(key)
            break

    raw_above = finding.get("suggestion_lines_above")
    raw_below = finding.get("suggestion_lines_below")
    raw_code = ""

    if isinstance(raw_sug, Mapping):
        raw_code = str(raw_sug.get("code") or raw_sug.get("replacement") or "")
        if raw_above is None:
            raw_above = raw_sug.get("lines_above")
        if raw_below is None:
            raw_below = raw_sug.get("lines_below")
    elif isinstance(raw_sug, str) and raw_sug.strip():
        m_emb = _SUGGESTION_FENCE_RE.search(raw_sug)
        if m_emb:
            raw_code = m_emb.group(4)
            if raw_above is None and m_emb.group(2) is not None:
                raw_above = int(m_emb.group(2))
            if raw_below is None and m_emb.group(3) is not None:
                raw_below = int(m_emb.group(3))
        else:
            raw_code = raw_sug
    else:
        fix_txt = str(finding.get("fix") or "")
        m_fix = _SUGGESTION_FENCE_RE.search(fix_txt)
        if not m_fix:
            return None
        raw_code = m_fix.group(4)
        if raw_above is None and m_fix.group(2) is not None:
            raw_above = int(m_fix.group(2))
        if raw_below is None and m_fix.group(3) is not None:
            raw_below = int(m_fix.group(3))

    above = _parse_offset(raw_above)
    below = _parse_offset(raw_below)
    if above is None or below is None:
        return None
    code = _sanitize_code(raw_code)
    if code is None:
        return None
    return {"code": code, "lines_above": above, "lines_below": below}


def render_gitlab_suggestion_block(code: str, *, lines_above: int = 0, lines_below: int = 0) -> str:
    """Render a fence-safe GitLab Code Suggestion block (`suggestion:-A+B`)."""
    above = max(0, min(MAX_SUGGESTION_OFFSET, int(lines_above)))
    below = max(0, min(MAX_SUGGESTION_OFFSET, int(lines_below)))
    max_ticks = max((len(m.group(0)) for m in _BACKTICK_RUN_RE.finditer(code)), default=0)
    fence = "`" * max(3, max_ticks + 1)
    return f"{fence}suggestion:-{above}+{below}\n{code}\n{fence}"


def format_gitlab_inline_discussion_body(
    marker: str,
    rel: str,
    line_num: int,
    item: Mapping[str, Any],
    *,
    include_suggestion: bool = True,
    position_attached: bool = True,
) -> str:
    """Format an idempotent GitLab P1 discussion body with optional native ```suggestion block."""
    issue_txt = str(item.get("issue") or item.get("reason") or item.get("title") or "").strip()
    raw_fix = str(item.get("fix") or "").strip()
    spec = extract_suggestion_spec(item) if (include_suggestion and position_attached) else None
    clean_fix = _SUGGESTION_FENCE_RE.sub("", raw_fix).strip() if spec is not None else raw_fix
    fix_display = clean_fix or ("Apply the suggested change below." if spec is not None else "")
    body = f"{marker}\n**[AI P1 阻断项]** `{rel}:{line_num}` — {issue_txt}\n\n**修复建议**：{fix_display}"
    if spec is not None:
        block = render_gitlab_suggestion_block(
            spec["code"], lines_above=spec["lines_above"], lines_below=spec["lines_below"]
        )
        body = f"{body}\n\n{block}"
    return body
