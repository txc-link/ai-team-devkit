"""Zero-dependency GitHub App RS256 JWT signing, downscoped tokens & git credential helper."""
from __future__ import annotations

import base64
import datetime as dt
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time
from typing import Any, Callable, Mapping
import urllib.request

API_VERSION = "2022-11-28"
REVIEW_ATTESTATION_MARKER_RE = re.compile(r"<!--\s*ai-devkit-review-sig:v1:([0-9a-f]{64})\s*-->", re.I)
REVIEW_PATCH_ATTESTATION_MARKER_RE = re.compile(r"<!--\s*ai-devkit-review-patch-sig:v1:([0-9a-f]{64})\s*-->", re.I)
APP_PERMISSION_SCOPES: dict[str, dict[str, str] | None] = {
    "bot": {"contents": "write", "pull_requests": "write", "issues": "write", "metadata": "read"},
    "radar": {"contents": "read", "pull_requests": "write", "issues": "write", "metadata": "read"},
    "mq": {"contents": "write", "pull_requests": "write", "issues": "write", "checks": "read", "actions": "read", "metadata": "read"},
    "review": {"contents": "read", "pull_requests": "write", "issues": "write", "checks": "read", "metadata": "read"},
    "reviewer": {"contents": "read", "pull_requests": "write", "checks": "read", "metadata": "read"},
    "full": None,
}
_TOKEN_CACHE: dict[tuple[str, str, str, str, tuple[str, ...], str], tuple[str, str, float, dict[str, Any]]] = {}


def clear_token_cache() -> None:
    _TOKEN_CACHE.clear()


def _b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def parse_iso_epoch(ts: str) -> float:
    """Parse an ISO-8601 timestamp string into UTC epoch seconds (0.0 on invalid input)."""
    try:
        parsed = dt.datetime.fromisoformat(str(ts or "").replace("Z", "+00:00"))
        return (parsed if parsed.tzinfo else parsed.replace(tzinfo=dt.timezone.utc)).timestamp()
    except ValueError:
        return 0.0


# Backward-compatible alias during Expand-Contract migration.
_parse_iso_epoch = parse_iso_epoch


def load_private_key_pem(raw: str = "", path: str = "") -> str:
    """Load an RSA PEM private key from a file path, raw PEM, escaped-newline PEM, or base64."""
    txt = ""
    if path and Path(path).is_file():
        txt = Path(path).read_text(encoding="utf-8")
    elif raw:
        cand = raw.strip()
        if "\n" not in cand and len(cand) < 512 and Path(cand).is_file():
            txt = Path(cand).read_text(encoding="utf-8")
        elif "-----BEGIN" in cand:
            txt = cand.replace("\\n", "\n")
        else:
            try:
                decoded = base64.b64decode(cand, validate=False).decode("utf-8", errors="ignore")
                txt = decoded if "-----BEGIN" in decoded else ""
            except Exception:
                txt = ""
    txt = txt.strip()
    return txt + "\n" if "-----BEGIN" in txt and "PRIVATE KEY-----" in txt else ""


def build_app_jwt(app_id: str, private_key_pem: str, *, now: int | None = None, ttl_seconds: int = 540) -> str:
    """Sign a GitHub App RS256 JWT using stdlib + system `openssl` (never leaks key bytes on error)."""
    aid = str(app_id or "").strip()
    pem = load_private_key_pem(private_key_pem)
    if not aid or not pem:
        raise ValueError("GitHub App ID and valid RSA PEM private key are required")
    ts = int(time.time()) if now is None else int(now)
    ttl = max(60, min(540, int(ttl_seconds)))
    hdr = _b64u(json.dumps({"alg": "RS256", "typ": "JWT"}, separators=(",", ":")).encode("utf-8"))
    pay = _b64u(json.dumps({"iat": ts - 60, "exp": ts + ttl, "iss": aid}, separators=(",", ":")).encode("utf-8"))
    with tempfile.TemporaryDirectory() as tmp:
        key_path = Path(tmp) / "app.pem"
        key_path.write_text(pem, encoding="utf-8")
        os.chmod(key_path, 0o600)
        proc = subprocess.run(
            ["openssl", "dgst", "-sha256", "-sign", str(key_path)],
            input=f"{hdr}.{pay}".encode("ascii"),
            capture_output=True,
            timeout=10,
        )
    if proc.returncode != 0 or not proc.stdout:
        raise RuntimeError(f"openssl JWT signing failed (rc={proc.returncode})")
    return f"{hdr}.{pay}.{_b64u(proc.stdout)}"


def _default_post_json(url: str, headers: dict[str, str], body: dict[str, Any]) -> dict[str, Any]:
    req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=20) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
        return json.loads(raw) if raw.strip() else {}


def mint_installation_token(
    app_id: str,
    installation_id: str,
    private_key_pem: str,
    *,
    api_url: str = "https://api.github.com",
    scope: str = "full",
    repositories: list[str] | None = None,
    permissions: dict[str, str] | None = None,
    force_refresh: bool = False,
    refresh_margin_seconds: int = 600,
    http_post_fn: Callable[[str, dict[str, str], dict[str, Any]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Mint (or reuse cached) downscoped GitHub App installation access token."""
    eff_scope = (scope or "full").strip().lower()
    if eff_scope not in APP_PERMISSION_SCOPES:
        raise ValueError(f"Unknown GitHub App scope: {eff_scope}")
    aid, iid = str(app_id or "").strip(), str(installation_id or "").strip()
    if not aid or not iid:
        raise ValueError("GitHub App ID and installation ID are required")
    eff_perms = dict(permissions) if permissions is not None else APP_PERMISSION_SCOPES[eff_scope]
    repo_names = tuple(sorted({r.strip().split("/", 1)[-1] for r in (repositories or []) if r and r.strip()}))
    base_api = api_url.rstrip("/")
    cache_key = (base_api, aid, iid, eff_scope, repo_names, json.dumps(eff_perms, sort_keys=True) if eff_perms else "")
    if not force_refresh and cache_key in _TOKEN_CACHE:
        tok, exp_str, exp_epoch, perms = _TOKEN_CACHE[cache_key]
        if exp_epoch - time.time() > refresh_margin_seconds:
            return {"token": tok, "expires_at": exp_str, "permissions": perms, "scope": eff_scope, "cached": True}

    jwt_tok = build_app_jwt(aid, private_key_pem)
    hdrs = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {jwt_tok}",
        "Content-Type": "application/json",
        "User-Agent": "ai-team-devkit-github-app",
        "X-GitHub-Api-Version": API_VERSION,
    }
    payload: dict[str, Any] = {}
    if repo_names:
        payload["repositories"] = list(repo_names)
    if eff_perms is not None:
        payload["permissions"] = eff_perms
    resp = (http_post_fn or _default_post_json)(f"{base_api}/app/installations/{iid}/access_tokens", hdrs, payload)
    tok = str((resp or {}).get("token") or "").strip()
    if not tok:
        raise RuntimeError("GitHub App access_tokens response missing token")
    exp_str = str(resp.get("expires_at") or "")
    perms = resp.get("permissions") if isinstance(resp.get("permissions"), dict) else (eff_perms or {})
    _TOKEN_CACHE[cache_key] = (tok, exp_str, parse_iso_epoch(exp_str) or (time.time() + 3600), perms)
    return {"token": tok, "expires_at": exp_str, "permissions": perms, "scope": eff_scope, "cached": False}


def _first_env(src: Mapping[str, str], names: tuple[str, ...]) -> str:
    return next((str(src.get(n) or "").strip() for n in names if str(src.get(n) or "").strip()), "")


def resolve_github_app_credentials(
    env_prefix: str = "AI_DEVKIT",
    env: Mapping[str, str] | None = None,
) -> tuple[str, str, str, str]:
    """Return `(app_id, installation_id, pem, scope)` from env, or empty tuple if disabled/incomplete."""
    src = env if env is not None else os.environ
    p = (env_prefix or "AI_DEVKIT").upper().strip("_")
    scope = (_first_env(src, (f"{p}_GITHUB_APP_SCOPE", "AI_DEVKIT_GITHUB_APP_SCOPE", "GITHUB_APP_SCOPE")) or "full").lower()
    if _first_env(src, (f"{p}_DISABLE_GITHUB_APP", "AI_DEVKIT_DISABLE_GITHUB_APP")).lower() in ("1", "true", "yes"):
        return "", "", "", scope
    app_id = _first_env(src, (f"{p}_GITHUB_APP_ID", "AI_DEVKIT_GITHUB_APP_ID", "GITHUB_APP_ID"))
    inst_id = _first_env(src, (f"{p}_GITHUB_APP_INSTALLATION_ID", "AI_DEVKIT_GITHUB_APP_INSTALLATION_ID", "GITHUB_APP_INSTALLATION_ID"))
    raw_key = _first_env(src, (f"{p}_GITHUB_APP_PRIVATE_KEY", "AI_DEVKIT_GITHUB_APP_PRIVATE_KEY", "GITHUB_APP_PRIVATE_KEY"))
    key_path = _first_env(src, (
        f"{p}_GITHUB_APP_PRIVATE_KEY_FILE", f"{p}_GITHUB_APP_PRIVATE_KEY_PATH",
        "AI_DEVKIT_GITHUB_APP_PRIVATE_KEY_FILE", "AI_DEVKIT_GITHUB_APP_PRIVATE_KEY_PATH",
        "GITHUB_APP_PRIVATE_KEY_FILE", "GITHUB_APP_PRIVATE_KEY_PATH",
    ))
    pem = load_private_key_pem(raw_key, key_path)
    return (app_id, inst_id, pem, scope) if (app_id and inst_id and pem) else ("", "", "", scope)


def handle_git_credential_helper(
    action: str, stdin_text: str, *, mint_fn: Callable[[], str], allowed_hosts: tuple[str, ...] = ("github.com",)
) -> str:
    """Git credential helper emitting short-lived `x-access-token` credentials on `get` only."""
    if (action or "").strip().lower() != "get":
        return ""
    fields = {k.strip().lower(): v.strip() for ln in (stdin_text or "").splitlines() if "=" in ln for k, _, v in [ln.partition("=")]}
    host, proto = fields.get("host", "").lower(), fields.get("protocol", "").lower()
    if proto not in ("", "https") or host not in {h.lower() for h in allowed_hosts}:
        return ""
    return f"protocol=https\nhost={host}\nusername=x-access-token\npassword={mint_fn()}\n"


def build_app_manifest_guide(app_name: str = "ai-devkit-devops-app") -> dict[str, Any]:
    """Return recommended least-privilege GitHub App creation manifest guide."""
    return {
        "name": app_name,
        "recommended_permissions": {
            "actions": "read", "administration": "write", "checks": "write",
            "contents": "write", "issues": "write", "pull_requests": "write", "metadata": "read",
        },
        "explicitly_excluded": ["workflows"],
        "scopes": APP_PERMISSION_SCOPES,
        "required_secrets": ["GITHUB_APP_ID", "GITHUB_APP_INSTALLATION_ID", "GITHUB_APP_PRIVATE_KEY"],
    }


def build_reviewer_app_manifest_guide(app_name: str = "ai-devkit-reviewer-app") -> dict[str, Any]:
    """Return least-privilege GitHub App manifest guide for an independent Reviewer Bot."""
    return {
        "name": app_name,
        "recommended_permissions": {
            "contents": "read",
            "pull_requests": "write",
            "checks": "read",
            "metadata": "read",
        },
        "explicitly_excluded": ["contents:write", "workflows", "administration"],
        "required_secrets": [
            "AI_DEVKIT_REVIEWER_APP_ID",
            "AI_DEVKIT_REVIEWER_APP_INSTALLATION_ID",
            "AI_DEVKIT_REVIEWER_APP_PRIVATE_KEY",
        ],
        "optional_secrets": ["AI_DEVKIT_REVIEW_HMAC_SECRET"],
    }


def resolve_reviewer_app_credentials(
    env_prefix: str = "AI_DEVKIT",
    env: Mapping[str, str] | None = None,
) -> tuple[str, str, str]:
    """Return `(app_id, installation_id, pem)` for the dedicated Reviewer App (never falls back to DevOps App)."""
    src = env if env is not None else os.environ
    p = (env_prefix or "AI_DEVKIT").upper().strip("_")
    app_id = _first_env(src, (f"{p}_REVIEWER_APP_ID", "AI_DEVKIT_REVIEWER_APP_ID", "GITHUB_REVIEWER_APP_ID"))
    inst_id = _first_env(
        src,
        (f"{p}_REVIEWER_APP_INSTALLATION_ID", "AI_DEVKIT_REVIEWER_APP_INSTALLATION_ID", "GITHUB_REVIEWER_APP_INSTALLATION_ID"),
    )
    raw_key = _first_env(src, (f"{p}_REVIEWER_APP_PRIVATE_KEY", "AI_DEVKIT_REVIEWER_APP_PRIVATE_KEY", "GITHUB_REVIEWER_APP_PRIVATE_KEY"))
    key_path = _first_env(
        src,
        (
            f"{p}_REVIEWER_APP_PRIVATE_KEY_FILE", f"{p}_REVIEWER_APP_PRIVATE_KEY_PATH",
            "AI_DEVKIT_REVIEWER_APP_PRIVATE_KEY_FILE", "AI_DEVKIT_REVIEWER_APP_PRIVATE_KEY_PATH",
            "GITHUB_REVIEWER_APP_PRIVATE_KEY_FILE", "GITHUB_REVIEWER_APP_PRIVATE_KEY_PATH",
        ),
    )
    pem = load_private_key_pem(raw_key, key_path)
    return (app_id, inst_id, pem) if (app_id and inst_id and pem) else ("", "", "")


def _review_attestation_payload(
    *,
    repo: str,
    pr_number: int | str,
    target_ref: str,
    verdict: str,
    reviewer: str,
) -> bytes:
    fields = [
        "v1",
        str(repo or "").strip().lower(),
        str(pr_number or "").strip(),
        str(target_ref or "").strip().lower(),
        str(verdict or "").strip().upper(),
        str(reviewer or "").strip().lower(),
    ]
    return "\n".join(fields).encode("utf-8")


def sign_review_attestation(
    secret: str,
    *,
    repo: str,
    pr_number: int | str,
    head_sha: str,
    verdict: str,
    reviewer: str,
    patch_id: str = "",
) -> str:
    """Compute HMAC-SHA256 hex digest binding a review verdict to repo, PR, SHA/patch-id, and reviewer."""
    key = str(secret or "").strip().encode("utf-8")
    if not key:
        raise ValueError("HMAC secret must not be empty")
    target = str(head_sha or "").strip() or str(patch_id or "").strip()
    if not target:
        raise ValueError("head_sha or patch_id is required to sign review attestation")
    msg = _review_attestation_payload(
        repo=repo,
        pr_number=pr_number,
        target_ref=target,
        verdict=verdict,
        reviewer=reviewer,
    )
    return hmac.new(key, msg, hashlib.sha256).hexdigest()


def format_review_attestation_marker(sig_hex: str) -> str:
    """Format an HMAC-SHA256 attestation marker for embedding in a PR review body."""
    return f"<!-- ai-devkit-review-sig:v1:{sig_hex.strip().lower()} -->"


def format_review_patch_attestation_marker(sig_hex: str) -> str:
    """Format an HMAC-SHA256 patch-id attestation marker for rebase-safe verification."""
    return f"<!-- ai-devkit-review-patch-sig:v1:{sig_hex.strip().lower()} -->"


def verify_review_attestation(
    body: str,
    secret: str,
    *,
    repo: str,
    pr_number: int | str,
    head_sha: str,
    verdict: str,
    reviewer: str,
    patch_id: str = "",
) -> tuple[bool, str]:
    """Verify embedded HMAC-SHA256 review attestation marker (HEAD SHA or rebase-safe patch-id)."""
    key = str(secret or "").strip()
    if not key:
        return False, "review HMAC secret is empty"
    sha_matches_list = REVIEW_ATTESTATION_MARKER_RE.findall(body or "")
    pid_matches_list = REVIEW_PATCH_ATTESTATION_MARKER_RE.findall(body or "")
    if len(sha_matches_list) > 1 or len(pid_matches_list) > 1:
        return False, "duplicate ai-devkit-review-sig:v1 attestation marker"
    if not sha_matches_list and not pid_matches_list:
        return False, "missing or duplicate ai-devkit-review-sig:v1 attestation marker"
    eff_sha = str(head_sha or "").strip()
    eff_pid = str(patch_id or "").strip()
    if not (eff_sha or eff_pid):
        return False, "head_sha or patch_id required to verify review attestation"
    if len(sha_matches_list) == 1 and eff_sha:
        expected_sha = sign_review_attestation(
            key, repo=repo, pr_number=pr_number, head_sha=eff_sha, verdict=verdict, reviewer=reviewer,
        )
        if hmac.compare_digest(sha_matches_list[0].lower(), expected_sha):
            return True, "verified HMAC-SHA256 review attestation"
    if eff_pid:
        expected_pid = sign_review_attestation(
            key, repo=repo, pr_number=pr_number, head_sha="", patch_id=eff_pid, verdict=verdict, reviewer=reviewer,
        )
        if len(pid_matches_list) == 1 and hmac.compare_digest(pid_matches_list[0].lower(), expected_pid):
            return True, "verified HMAC-SHA256 patch-id review attestation"
        if len(sha_matches_list) == 1 and hmac.compare_digest(sha_matches_list[0].lower(), expected_pid):
            return True, "verified HMAC-SHA256 patch-id review attestation"
    return False, "HMAC-SHA256 review attestation mismatch"
