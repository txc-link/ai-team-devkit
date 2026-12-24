"""Pure-stdlib `t3-context:v1` HTML-comment anchor protocol and merge helpers."""
from __future__ import annotations

import datetime as dt
import json
import re
from typing import Any, Mapping, Sequence

T3_CONTEXT_MARKER_PREFIX = "t3-context:v1"
T3_CONTEXT_URI_PREFIXES: tuple[str, ...] = ("viking://resources/t3-context/",)
_T3_CONTEXT_KEYS = frozenset({"thread_id", "branch", "pr", "context_uri", "updated_at"})
_T3_CONTEXT_RE = re.compile(r"<!--\s*t3-context:v1\s+((?:(?!-->).)*?)\s*-->", re.S)
_T3_URI_SAFE_RE = re.compile(r"^[A-Za-z0-9._/@:-]+$")
_T3_URI_BAD_PCT_RE = re.compile(r"%2e|%2f|%5c|%00", re.I)


def validate_t3_context_uri(uri: Any, *, allowed_prefixes: Sequence[str] = T3_CONTEXT_URI_PREFIXES) -> tuple[bool, str]:
    """Validate OpenViking `t3-context:v1` URI against strict prefix allowlist and traversal checks."""
    if not isinstance(uri, str) or not uri or len(uri) > 512:
        return False, "URI must be a non-empty string <= 512 chars"
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in uri) or "\\" in uri:
        return False, "URI contains forbidden whitespace, control char, or backslash"
    if "-->" in uri or "<!--" in uri or ".." in uri or _T3_URI_BAD_PCT_RE.search(uri):
        return False, "URI contains forbidden comment or traversal token"
    pfx = next((p for p in allowed_prefixes if p and uri.startswith(p)), "")
    if not pfx:
        return False, "URI prefix not in allowlist"
    tail = uri[len(pfx):]
    if not tail or not _T3_URI_SAFE_RE.fullmatch(tail):
        return False, "URI suffix contains disallowed characters"
    if any(seg in ("", ".", "..") for seg in tail.split("/")):
        return False, "URI path contains empty or dot segments"
    return True, ""


def _parse_t3_ts(raw: Any) -> dt.datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        parsed = dt.datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
        return parsed.replace(tzinfo=dt.timezone.utc) if parsed.tzinfo is None else parsed.astimezone(dt.timezone.utc)
    except ValueError:
        return None


def _norm_pr_num(val: Any) -> tuple[bool, int | None]:
    if val is None or val == "":
        return True, None
    if isinstance(val, int) and not isinstance(val, bool):
        return (True, val) if 0 < val <= 999_999_999_999 else (False, None)
    if isinstance(val, str):
        s = val.strip().lstrip("#!")
        if s.isascii() and s.isdigit() and len(s) <= 12 and int(s) > 0:
            return True, int(s)
    return False, None


def validate_t3_context(
    payload: Any, *, allowed_prefixes: Sequence[str] = T3_CONTEXT_URI_PREFIXES
) -> tuple[bool, dict[str, Any], str]:
    """Validate and normalize a `t3-context:v1` payload (preserves literal `$&`/`\\1`)."""
    if not isinstance(payload, Mapping):
        return False, {}, "payload must be a mapping"
    extra = sorted({str(k) for k in payload} - _T3_CONTEXT_KEYS)
    if extra:
        return False, {}, f"unexpected t3-context key(s): {', '.join(extra)}"
    clean: dict[str, Any] = {}
    for key in ("thread_id", "branch", "updated_at"):
        raw = payload.get(key)
        if raw is None or raw == "":
            continue
        if not isinstance(raw, str) or len(raw) > 200 or any(ord(c) < 32 or ord(c) == 127 or c in "\u0085\u2028\u2029" for c in raw):
            return False, {}, f"{key} must be a single-line string <= 200 chars"
        if "-->" in raw or "<!--" in raw:
            return False, {}, f"{key} contains forbidden HTML comment delimiter"
        if s := raw.strip():
            if key == "updated_at":
                ts = _parse_t3_ts(s)
                if ts is None:
                    return False, {}, "updated_at must be a valid ISO-8601 timestamp"
                s = ts.strftime("%Y-%m-%dT%H:%M:%SZ")
            clean[key] = s
    ok_pr, pr_val = _norm_pr_num(payload.get("pr"))
    if not ok_pr:
        return False, {}, "pr must be a positive integer"
    if pr_val is not None:
        clean["pr"] = pr_val
    raw_uri = payload.get("context_uri")
    if raw_uri is not None and raw_uri != "":
        ok_uri, err = validate_t3_context_uri(raw_uri, allowed_prefixes=allowed_prefixes)
        if not ok_uri:
            return False, {}, err
        clean["context_uri"] = raw_uri
    if not (clean.get("thread_id") or clean.get("context_uri")):
        return False, {}, "t3-context requires thread_id or context_uri"
    encoded = json.dumps(clean, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    if "-->" in encoded or "<!--" in encoded:
        return False, {}, "encoded payload contains forbidden HTML comment delimiter"
    return True, clean, ""


def parse_t3_context_anchor(
    text: str, *, allowed_prefixes: Sequence[str] = T3_CONTEXT_URI_PREFIXES
) -> dict[str, Any] | None:
    """Return the first valid `t3-context:v1` anchor dict embedded in `text`, else None."""
    for m in _T3_CONTEXT_RE.finditer(str(text or "")):
        try:
            loaded = json.loads(m.group(1))
        except (ValueError, TypeError):
            continue
        ok, clean, _ = validate_t3_context(loaded, allowed_prefixes=allowed_prefixes)
        if ok:
            return clean
    return None


def format_t3_context_anchor(
    payload: Mapping[str, Any], *, allowed_prefixes: Sequence[str] = T3_CONTEXT_URI_PREFIXES
) -> str:
    """Validate and serialize a `t3-context:v1` HTML comment anchor."""
    ok, clean, err = validate_t3_context(payload, allowed_prefixes=allowed_prefixes)
    if not ok:
        raise ValueError(f"invalid t3-context:v1 anchor: {err}")
    encoded = json.dumps(clean, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    return f"<!-- {T3_CONTEXT_MARKER_PREFIX} {encoded} -->"


def upsert_t3_context_anchor(
    text: str, payload: Mapping[str, Any], *, allowed_prefixes: Sequence[str] = T3_CONTEXT_URI_PREFIXES
) -> str:
    """Insert or replace `t3-context:v1` using literal-safe replacement and deduplicating extras."""
    anchor = format_t3_context_anchor(payload, allowed_prefixes=allowed_prefixes)
    base = str(text or "")
    if _T3_CONTEXT_RE.search(base):
        seen = False

        def _repl(_m: re.Match[str]) -> str:
            nonlocal seen
            if not seen:
                seen = True
                return anchor
            return ""

        return re.sub(r"\n{3,}", "\n\n", _T3_CONTEXT_RE.sub(_repl, base)).strip()
    return (base.rstrip() + "\n\n" + anchor).strip() if base.strip() else anchor


def merge_t3_context_anchors(
    base: Mapping[str, Any] | None,
    incoming: Mapping[str, Any] | None,
    *,
    branch: str = "",
    pr: int | str | None = None,
    now: dt.datetime | None = None,
    allowed_prefixes: Sequence[str] = T3_CONTEXT_URI_PREFIXES,
) -> dict[str, Any] | None:
    """Merge two `t3-context:v1` anchors; newer (or un-timestamped incoming) wins without dropping fields."""
    ok_b, clean_b, _ = validate_t3_context(base, allowed_prefixes=allowed_prefixes) if isinstance(base, Mapping) else (False, {}, "")
    ok_i, clean_i, _ = validate_t3_context(incoming, allowed_prefixes=allowed_prefixes) if isinstance(incoming, Mapping) else (False, {}, "")
    b, i = (clean_b if ok_b else {}), (clean_i if ok_i else {})
    if not b and not i:
        return None
    tb, ti = _parse_t3_ts(b.get("updated_at")), _parse_t3_ts(i.get("updated_at"))
    if b and i:
        primary, secondary = (b, i) if (tb is not None and ti is not None and tb > ti) else (i, b)
    else:
        primary, secondary = (i, b) if i else (b, i)
    merged: dict[str, Any] = {**secondary, **primary}
    if branch and branch.strip():
        merged["branch"] = branch.strip()
    ok_pr, pr_val = _norm_pr_num(pr)
    if ok_pr and pr_val is not None:
        merged["pr"] = pr_val
    _no_ts = lambda d: {k: v for k, v in d.items() if k != "updated_at"}
    if b and _no_ts(merged) == _no_ts(b) and b.get("updated_at") and not (ti is not None and (tb is None or ti > tb)):
        merged["updated_at"] = b["updated_at"]
    elif primary.get("updated_at") and (_no_ts(merged) == _no_ts(primary) or now is None):
        merged["updated_at"] = primary["updated_at"]
    else:
        ts = (now or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc)
        merged["updated_at"] = ts.strftime("%Y-%m-%dT%H:%M:%SZ")
    ok_m, clean_m, _ = validate_t3_context(merged, allowed_prefixes=allowed_prefixes)
    return clean_m if ok_m else None
