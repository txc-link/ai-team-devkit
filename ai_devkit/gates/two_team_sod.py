"""Native cross-vendor two-team Separation of Duties (SoD) metadata validation (stdlib-only)."""
from __future__ import annotations

import os
import re
from typing import Any, Iterable, Mapping

from ..config import DevKitConfig
from ..forge.github_app import verify_review_attestation

VALID_REVIEW_VERDICTS: tuple[str, ...] = ("APPROVE", "MINOR_REVISION", "MAJOR_REVISION", "REJECT")
TWO_TEAM_TEMPLATE_MARKERS: tuple[str, ...] = ("Independent-Reviewer", "Review-Verdict")
TRUTHY_FLAG_VALUES: frozenset[str] = frozenset({"1", "true", "yes", "on"})

_FIELD_PATTERN = (
    r"^[ \t]*(?:[-*][ \t]*)?(?:\*{0,2})(?:[^:\n：]*[（(])?%s(?:[）)])?(?:\*{0,2})[ \t]*[:：][ \t]*([^\n]*?)[ \t]*$"
)
TRAILER_REVIEWER_RE = re.compile(_FIELD_PATTERN % "Independent-Reviewer", re.M | re.I)
TRAILER_VERDICT_RE = re.compile(_FIELD_PATTERN % "Review-Verdict", re.M | re.I)
TRAILER_REVIEWED_SHA_RE = re.compile(_FIELD_PATTERN % "Reviewed-SHA", re.M | re.I)
TRAILER_REVIEWED_PATCH_ID_RE = re.compile(_FIELD_PATTERN % "Reviewed-Patch-ID", re.M | re.I)
TRAILER_AUTHOR_MODEL_FIELD_RE = re.compile(_FIELD_PATTERN % "AI-Author-Model", re.M | re.I)
TRAILER_COMMIT_MODEL_RE = re.compile(r"^AI-Author-Model:\s*([a-zA-Z0-9._-]+)\s*$", re.M | re.I)
SHA_HEX_RE = re.compile(r"^[0-9a-f]{7,40}$", re.I)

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


def sha_matches(expected_sha: str, recorded_sha: str) -> bool:
    """Return True when two 7-40 hex SHA/patch-id strings match by full value or prefix."""
    exp = clean_meta_value(expected_sha).lower()
    rec = clean_meta_value(recorded_sha).lower()
    if not (SHA_HEX_RE.match(exp) and SHA_HEX_RE.match(rec)):
        return False
    return exp.startswith(rec) or rec.startswith(exp)


def is_reviewed_sha_required(
    cfg: DevKitConfig | None = None,
    *,
    env: Mapping[str, str] | None = None,
    env_prefix: str = "",
) -> bool:
    """Return True if `Reviewed-SHA` (or `Reviewed-Patch-ID`) is required for strict two-team review."""
    src = env if env is not None else os.environ
    p = (env_prefix or (cfg.env_prefix if cfg is not None else "") or "AI_DEVKIT").upper().strip("_")
    keys: list[str] = []
    if p and p != "AI_DEVKIT":
        keys.append(f"{p}_REQUIRE_REVIEWED_SHA")
    keys.append("AI_DEVKIT_REQUIRE_REVIEWED_SHA")
    if any(is_truthy_flag(src.get(key)) for key in keys):
        return True
    if cfg is not None:
        if is_truthy_flag(getattr(cfg, "require_reviewed_sha", False)):
            return True
        if is_truthy_flag(cfg.gate_option("mr_hygiene", "require_reviewed_sha", None)):
            return True
    return False


def is_strict_reviewer_identity_enabled(
    cfg: DevKitConfig | None = None,
    *,
    explicit: bool | None = None,
    env: Mapping[str, str] | None = None,
) -> bool:
    """Return True if merge queue must verify independent non-author review identity on HEAD."""
    if explicit is not None:
        return bool(explicit)
    if cfg is not None and is_truthy_flag(getattr(cfg, "strict_reviewer_identity", False)):
        return True
    src = env if env is not None else os.environ
    p = (cfg.env_prefix if cfg is not None else "AI_DEVKIT").upper().strip("_")
    keys: list[str] = []
    if p and p != "AI_DEVKIT":
        keys.append(f"{p}_STRICT_REVIEWER_IDENTITY")
    keys.append("AI_DEVKIT_STRICT_REVIEWER_IDENTITY")
    return any(is_truthy_flag(src.get(key)) for key in keys)


def resolve_trusted_review_actors(
    cfg: DevKitConfig | None = None,
    *,
    extra: Iterable[str] = (),
    env: Mapping[str, str] | None = None,
) -> set[str]:
    """Return lowercased allowlist of trusted reviewer logins (empty means any non-author actor)."""
    actors: set[str] = {str(a).strip().lower() for a in extra if str(a).strip()}
    if cfg is not None:
        actors.update(str(a).strip().lower() for a in (getattr(cfg, "trusted_review_actors", ()) or ()) if str(a).strip())
    src = env if env is not None else os.environ
    p = (cfg.env_prefix if cfg is not None else "AI_DEVKIT").upper().strip("_")
    keys: list[str] = ["AI_DEVKIT_TRUSTED_REVIEW_ACTORS"]
    if p and p != "AI_DEVKIT":
        keys.insert(0, f"{p}_TRUSTED_REVIEW_ACTORS")
    for key in keys:
        for tok in str(src.get(key) or "").split(","):
            if tok.strip():
                actors.add(tok.strip().lower())
    return actors


def check_two_team_review_metadata(
    text: str,
    *,
    author_model: str = "",
    commit_authors: Iterable[str] = (),
    require_verdict: bool | None = None,
    head_sha: str = "",
    patch_id: str = "",
    require_reviewed_sha: bool | None = None,
    env: Mapping[str, str] | None = None,
    env_prefix: str = "AI_DEVKIT",
    cfg: DevKitConfig | None = None,
) -> list[str]:
    """Validate two-team reviewer metadata, verdict, author consistency, anti-stale SHA, and vendor-family SoD."""
    must = (
        is_two_team_review_required(cfg, env=env, env_prefix=env_prefix)
        if require_verdict is None
        else bool(require_verdict)
    )
    must_sha = (
        is_reviewed_sha_required(cfg, env=env, env_prefix=env_prefix)
        if require_reviewed_sha is None
        else bool(require_reviewed_sha)
    )
    body = text or ""
    rev_matches = list(TRAILER_REVIEWER_RE.finditer(body))
    ver_matches = list(TRAILER_VERDICT_RE.finditer(body))
    sha_matches_list = list(TRAILER_REVIEWED_SHA_RE.finditer(body))
    pid_matches_list = list(TRAILER_REVIEWED_PATCH_ID_RE.finditer(body))
    auth_matches = list(TRAILER_AUTHOR_MODEL_FIELD_RE.finditer(body))

    errs = [
        f"duplicate {label} line(s) ({len(matches)}); only one allowed"
        for label, matches in (
            ("Independent-Reviewer", rev_matches),
            ("Review-Verdict", ver_matches),
            ("Reviewed-SHA", sha_matches_list),
            ("Reviewed-Patch-ID", pid_matches_list),
        )
        if len(matches) > 1
    ]

    auth_vals = [clean_meta_value(m.group(1)) for m in auth_matches if not is_placeholder(m.group(1))]
    auth_conflict = len({frozenset(model_families(v)) for v in auth_vals}) > 1
    if auth_conflict:
        errs.append(f"conflicting AI-Author-Model lines ({auth_vals}); entries must share one model family")

    reviewer = clean_meta_value(rev_matches[0].group(1)) if len(rev_matches) == 1 else ""
    verdict = clean_meta_value(ver_matches[0].group(1)) if len(ver_matches) == 1 else ""
    reviewed_sha = clean_meta_value(sha_matches_list[0].group(1)) if len(sha_matches_list) == 1 else ""
    reviewed_patch_id = clean_meta_value(pid_matches_list[0].group(1)) if len(pid_matches_list) == 1 else ""
    body_author = "" if (auth_conflict or not auth_vals) else auth_vals[0]

    has_rev = not is_placeholder(reviewer)
    has_ver = not is_placeholder(verdict)
    has_rsha = not is_placeholder(reviewed_sha)
    has_rpid = not is_placeholder(reviewed_patch_id)
    need_review = must or has_rev or has_ver
    if not need_review and not has_rsha and not has_rpid and not errs:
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

    rsha_fmt_ok = (not has_rsha) or bool(SHA_HEX_RE.match(reviewed_sha))
    rpid_fmt_ok = (not has_rpid) or bool(SHA_HEX_RE.match(reviewed_patch_id))
    if has_rsha and not rsha_fmt_ok:
        errs.append(f"Reviewed-SHA {reviewed_sha!r} invalid; expected 7-40 hex commit SHA")
    if has_rpid and not rpid_fmt_ok:
        errs.append(f"Reviewed-Patch-ID {reviewed_patch_id!r} invalid; expected 7-40 hex git patch-id")

    if must and must_sha and len(sha_matches_list) <= 1 and len(pid_matches_list) <= 1 and not (has_rsha or has_rpid):
        errs.append("Reviewed-SHA is missing, empty, or placeholder (required to prevent stale approval)")

    eff_head = clean_meta_value(head_sha)
    eff_pid = clean_meta_value(patch_id)
    if eff_head and (has_rsha or has_rpid) and rsha_fmt_ok and rpid_fmt_ok:
        sha_ok = has_rsha and sha_matches(eff_head, reviewed_sha)
        pid_ok = has_rpid and bool(eff_pid) and sha_matches(eff_pid, reviewed_patch_id)
        if not (sha_ok or pid_ok):
            if has_rsha:
                extra = " and Reviewed-Patch-ID mismatch" if has_rpid else ""
                errs.append(
                    f"stale approval: Reviewed-SHA ({reviewed_sha[:12]}) does not match HEAD ({eff_head[:12]}){extra}"
                )
            elif eff_pid:
                errs.append(
                    f"stale approval: Reviewed-Patch-ID ({reviewed_patch_id[:12]}) does not match current patch-id ({eff_pid[:12]})"
                )
            elif must_sha:
                errs.append(
                    "stale approval: Reviewed-Patch-ID cannot be verified without current patch-id (provide Reviewed-SHA matching HEAD)"
                )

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


def _extract_actor(obj: Mapping[str, Any]) -> tuple[int | None, str]:
    user = obj.get("user") if isinstance(obj.get("user"), Mapping) else obj.get("author")
    if not isinstance(user, Mapping):
        return None, ""
    raw_id = user.get("id")
    uid = raw_id if isinstance(raw_id, int) and not isinstance(raw_id, bool) else None
    login = str(user.get("login") or user.get("username") or "").strip()
    return uid, login


def _body_matches_head(body: str, head_sha: str, patch_id: str) -> bool:
    rshas = [clean_meta_value(m.group(1)) for m in TRAILER_REVIEWED_SHA_RE.finditer(body)]
    rpids = [clean_meta_value(m.group(1)) for m in TRAILER_REVIEWED_PATCH_ID_RE.finditer(body)]
    if any(not is_placeholder(s) and sha_matches(head_sha, s) for s in rshas):
        return True
    if patch_id and any(not is_placeholder(p) and sha_matches(patch_id, p) for p in rpids):
        return True
    return False


def resolve_review_hmac_secret(
    cfg: DevKitConfig | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> str:
    """Resolve optional HMAC-SHA256 secret for cryptographically binding reviewer approvals."""
    src = env if env is not None else os.environ
    p = (cfg.env_prefix if cfg is not None else "AI_DEVKIT").upper().strip("_")
    keys: list[str] = ["AI_DEVKIT_REVIEW_HMAC_SECRET"]
    if p and p != "AI_DEVKIT":
        keys.insert(0, f"{p}_REVIEW_HMAC_SECRET")
    for key in keys:
        val = str(src.get(key) or "").strip()
        if val:
            return val
    return ""


def has_pr_body_two_team_entries(text: str) -> bool:
    """Return True if text has duplicate or non-placeholder two-team review trailer lines."""
    body = text or ""
    for pat in (TRAILER_REVIEWER_RE, TRAILER_VERDICT_RE, TRAILER_REVIEWED_SHA_RE, TRAILER_REVIEWED_PATCH_ID_RE):
        matches = list(pat.finditer(body))
        if len(matches) > 1:
            return True
        if matches and not is_placeholder(matches[0].group(1)):
            return True
    return False


def has_patch_id_marker(
    desc: str,
    reviews: Iterable[Mapping[str, Any]] = (),
    comments: Iterable[Mapping[str, Any]] = (),
) -> bool:
    """Return True if any `Reviewed-Patch-ID` marker appears in PR/MR description, reviews, or comments."""
    if TRAILER_REVIEWED_PATCH_ID_RE.search(desc or ""):
        return True
    for group in (reviews, comments):
        for item in group or ():
            if isinstance(item, Mapping) and TRAILER_REVIEWED_PATCH_ID_RE.search(str(item.get("body") or "")):
                return True
    return False


def verify_reviewer_identity_evidence(
    *,
    pr_author_login: str = "",
    pr_author_id: int | None = None,
    head_sha: str = "",
    patch_id: str = "",
    reviews: Iterable[Mapping[str, Any]] = (),
    comments: Iterable[Mapping[str, Any]] = (),
    trusted_actors: Iterable[str] = (),
    hmac_secret: str = "",
    repo: str = "",
    pr_number: int | str = "",
    expected_reviewer: str = "",
    commit_authors: Iterable[str] = (),
    require_body_reviewer: bool = False,
) -> tuple[bool, str]:
    """Verify an independent non-author PR review approval or structured verdict comment on HEAD."""
    author_low = str(pr_author_login or "").strip().lower()
    allowlist = {str(a).strip().lower() for a in trusted_actors if str(a).strip()}
    eff_secret = str(hmac_secret or "").strip()
    author_fams = {fam for a in commit_authors if not is_placeholder(a) for fam in model_families(a)}
    exp_clean = clean_meta_value(expected_reviewer) if not is_placeholder(expected_reviewer) else ""
    exp_fams = model_families(exp_clean) if exp_clean else set()

    def _actor_allowed(uid: int | None, login: str) -> bool:
        if uid is None and not login:
            return False
        if pr_author_id is not None and uid is not None and uid == pr_author_id:
            return False
        if author_low and login.lower() == author_low:
            return False
        if allowlist and login.lower() not in allowlist:
            return False
        return True

    def _reviewer_check(body: str) -> tuple[bool, str, str]:
        matches = list(TRAILER_REVIEWER_RE.finditer(body or ""))
        if len(matches) > 1:
            return False, "duplicate Independent-Reviewer in review body", ""
        raw_rev = clean_meta_value(matches[0].group(1)) if len(matches) == 1 else ""
        body_rev = "" if is_placeholder(raw_rev) else raw_rev
        if require_body_reviewer and not body_rev:
            return False, "review attestation missing Independent-Reviewer", ""
        if body_rev:
            body_fams = model_families(body_rev)
            if author_fams and (author_fams & body_fams):
                return (
                    False,
                    f"two-team SoD violation: review Independent-Reviewer ({body_rev!r}) shares vendor family with author ({sorted(author_fams)})",
                    body_rev,
                )
            if exp_fams and not (exp_fams & body_fams):
                return (
                    False,
                    f"review Independent-Reviewer ({body_rev!r}) family conflicts with PR body ({exp_clean!r})",
                    body_rev,
                )
        return True, "", body_rev

    def _hmac_ok(body: str, body_rev: str) -> tuple[bool, str]:
        if not eff_secret:
            return True, ""
        candidates: list[str] = []
        if body_rev:
            candidates.append(body_rev)
        if exp_clean and exp_clean.lower() != body_rev.lower():
            if not body_rev or bool(model_families(body_rev) & exp_fams):
                candidates.append(exp_clean)
        if not (candidates and repo and str(pr_number or "").strip()):
            return False, "HMAC verification missing reviewer, repo, or pr_number metadata"
        last_err = ""
        for cand in candidates:
            ok_v, msg_v = verify_review_attestation(
                body,
                eff_secret,
                repo=repo,
                pr_number=pr_number,
                head_sha=head_sha,
                verdict="APPROVE",
                reviewer=cand,
                patch_id=patch_id,
            )
            if ok_v:
                return True, msg_v
            last_err = msg_v
        return False, last_err

    last_hmac_err = ""
    last_err = ""
    latest_reviews: dict[str, tuple[str, int | None, str, str, str]] = {}
    for rv in reviews or ():
        if not isinstance(rv, Mapping):
            continue
        state = str(rv.get("state") or "").upper()
        if state not in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
            continue
        uid, login = _extract_actor(rv)
        actor_key = f"id:{uid}" if uid is not None else (f"login:{login.lower()}" if login else "")
        if not actor_key:
            continue
        latest_reviews[actor_key] = (
            state,
            uid,
            login,
            str(rv.get("commit_id") or "").strip(),
            str(rv.get("body") or ""),
        )
    for state, uid, login, commit_id, rv_body in latest_reviews.values():
        if state != "APPROVED" or not _actor_allowed(uid, login):
            continue
        if head_sha and not (
            (commit_id and sha_matches(head_sha, commit_id)) or _body_matches_head(rv_body, head_sha, patch_id)
        ):
            continue
        ok_rev, rev_err, body_rev = _reviewer_check(rv_body)
        if not ok_rev:
            last_err = rev_err
            continue
        ok_sig, sig_err = _hmac_ok(rv_body, body_rev)
        if not ok_sig:
            last_hmac_err = sig_err
            continue
        return True, f"verified independent PR review approval by {login or uid}"

    latest_verdicts: dict[str, tuple[str, int | None, str, str]] = {}
    for cm in comments or ():
        if not isinstance(cm, Mapping):
            continue
        body = str(cm.get("body") or "")
        matches = list(TRAILER_VERDICT_RE.finditer(body))
        if len(matches) != 1:
            continue
        verdict = clean_meta_value(matches[0].group(1)).upper()
        if verdict not in VALID_REVIEW_VERDICTS:
            continue
        uid, login = _extract_actor(cm)
        actor_key = f"id:{uid}" if uid is not None else (f"login:{login.lower()}" if login else "")
        if not actor_key:
            continue
        latest_verdicts[actor_key] = (verdict, uid, login, body)
    for verdict, uid, login, cm_body in latest_verdicts.values():
        if verdict != "APPROVE" or not _actor_allowed(uid, login):
            continue
        if head_sha and not _body_matches_head(cm_body, head_sha, patch_id):
            continue
        ok_rev, rev_err, body_rev = _reviewer_check(cm_body)
        if not ok_rev:
            last_err = rev_err
            continue
        ok_sig, sig_err = _hmac_ok(cm_body, body_rev)
        if not ok_sig:
            last_hmac_err = sig_err
            continue
        return True, f"verified independent review comment by {login or uid}"

    if last_hmac_err:
        return False, f"strict_reviewer_identity: {last_hmac_err}"
    if last_err:
        return False, f"strict_reviewer_identity: {last_err}"
    return False, "strict_reviewer_identity: no independent non-author review/approval matching current HEAD SHA"


def resolve_canonical_review_repo(cfg: DevKitConfig | None, repo: str = "") -> str:
    """Resolve canonical repository identifier for cross-forge HMAC review attestation binding."""
    explicit = str(repo or "").strip().strip("/")
    if explicit:
        return explicit
    if cfg is None:
        return ""
    for cand in (cfg.github_repo, cfg.project_slug, cfg.gitlab_project_id):
        cleaned = str(cand or "").strip().strip("/")
        if cleaned:
            return cleaned
    return ""


def verify_two_team_sod_for_mr(
    mr: Mapping[str, Any],
    *,
    commit_authors: Iterable[str] = (),
    commits_verified: bool = True,
    cfg: DevKitConfig | None = None,
    head_sha: str = "",
    patch_id: str = "",
    require_reviewed_sha: bool | None = None,
    strict_reviewer_identity: bool | None = None,
    reviews: Iterable[Mapping[str, Any]] = (),
    comments: Iterable[Mapping[str, Any]] = (),
    trusted_review_actors: Iterable[str] = (),
    hmac_secret: str = "",
    repo: str = "",
    pr_number: int | str = "",
    env: Mapping[str, str] | None = None,
) -> tuple[bool, str]:
    """Verify strict two-team SoD (`APPROVE` + cross-vendor + anti-stale SHA + optional actor/HMAC identity)."""
    if not commits_verified:
        return False, "unable to verify commit AI-Author-Model trailers for two-team SoD"
    desc = str(mr.get("description") or mr.get("body") or "")
    eff_sha = head_sha or str(mr.get("sha") or "")
    strict_id = is_strict_reviewer_identity_enabled(cfg, explicit=strict_reviewer_identity, env=env)
    eff_secret = str(hmac_secret or "").strip() or resolve_review_hmac_secret(cfg, env=env)
    autonomous_bot_mode = strict_id and not has_pr_body_two_team_entries(desc)
    if autonomous_bot_mode:
        errs = check_two_team_review_metadata(
            desc,
            commit_authors=commit_authors,
            require_verdict=False,
            head_sha=eff_sha,
            patch_id=patch_id,
            require_reviewed_sha=False,
            cfg=cfg,
            env=env,
        )
        if errs:
            return False, "; ".join(errs[:4])
        author_fams = {fam for a in commit_authors if not is_placeholder(a) for fam in model_families(a)}
        if not author_fams:
            return False, "AI-Author-Model missing in commit trailers for autonomous two-team SoD"
    else:
        errs = check_two_team_review_metadata(
            desc,
            commit_authors=commit_authors,
            require_verdict=True,
            head_sha=eff_sha,
            patch_id=patch_id,
            require_reviewed_sha=require_reviewed_sha,
            cfg=cfg,
            env=env,
        )
        if errs:
            return False, "; ".join(errs[:4])
    if strict_id or eff_secret:
        author = mr.get("author") if isinstance(mr.get("author"), Mapping) else mr.get("user")
        author = author if isinstance(author, Mapping) else {}
        raw_aid = author.get("id")
        aid = raw_aid if isinstance(raw_aid, int) and not isinstance(raw_aid, bool) else None
        alogin = str(author.get("username") or author.get("login") or "").strip()
        actors = resolve_trusted_review_actors(cfg, extra=trusted_review_actors, env=env)
        rev_m = TRAILER_REVIEWER_RE.search(desc)
        exp_rev = clean_meta_value(rev_m.group(1)) if rev_m else ""
        eff_repo = resolve_canonical_review_repo(cfg, repo)
        eff_pr = pr_number if str(pr_number or "").strip() else (mr.get("number") or mr.get("iid") or "")
        id_ok, id_reason = verify_reviewer_identity_evidence(
            pr_author_login=alogin,
            pr_author_id=aid,
            head_sha=eff_sha,
            patch_id=patch_id,
            reviews=reviews,
            comments=comments,
            trusted_actors=actors,
            hmac_secret=eff_secret,
            repo=eff_repo,
            pr_number=eff_pr,
            expected_reviewer=exp_rev,
            commit_authors=commit_authors,
            require_body_reviewer=autonomous_bot_mode,
        )
        if not id_ok:
            return False, id_reason
    return True, "two-team SoD APPROVE verified"
