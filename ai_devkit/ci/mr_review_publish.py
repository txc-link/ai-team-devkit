"""Dual-forge PR/MR review chunk merging, overlap detection, note/inline publishing & label sync."""
from __future__ import annotations

import ast
import json
import os
from pathlib import Path
import re
import sys
from typing import Any, Callable, Mapping

from ..config import DevKitConfig
from ..forge.github import GitHubClient
from ..forge.github_app import (
    format_review_attestation_marker,
    format_review_patch_attestation_marker,
    mint_installation_token,
    resolve_reviewer_app_credentials,
    sign_review_attestation,
)
from ..forge.gitlab import gitlab_get_paginated, gitlab_request
from ..forge.gitlab_client import GitLabClient
from .gitlab_suggestions import format_gitlab_inline_discussion_body, is_gitlab_suggestions_enabled

DIFF_FILE_RE = re.compile(r"^diff --git a/(.+?) b/(.+?)$", re.M)
DEFAULT_SKIP_PREFIXES = ("docs/", ".gitlab/", ".github/issue_template/", ".agents/", "tools/gates/baselines/")
DEFAULT_SKIP_SUFFIXES = (".md", ".lock", ".min.js", ".min.css", ".map", ".svg", ".png", ".jpg")
_UNDEFINED_CLAIM_RE = re.compile(r"(?:未定义|不存在|undefined|nameerror|not\s+defined|does\s+not\s+exist)", re.I)
_BACKTICK_IDENT_RE = re.compile(r"`([A-Za-z_][A-Za-z0-9_]*)`")
_IGNORE_CLAIM_TOKENS = frozenset(
    {"NameError", "TypeError", "ValueError", "KeyError", "AttributeError", "None", "True", "False", "self", "cls"}
)
_TIER_LABEL_RANK = {"tier:1": 1, "tier:2": 2, "tier:3": 3}


def _collect_py_defined_symbols(tree: ast.AST) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, ast.arg):
            names.add(node.arg)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            names.add(node.id)
        elif isinstance(node, ast.alias):
            names.add(node.asname or node.name.split(".", 1)[0])
        elif isinstance(node, ast.ExceptHandler) and node.name:
            names.add(node.name)
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            names.update(node.names)
    return names


def filter_false_undefined_symbol_p1s(
    findings: list[dict[str, Any]],
    repo_root: Path | None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Demote hallucinated 'undefined symbol / NameError' P1s when the symbol exists in the file's AST."""
    if repo_root is None or not findings:
        return list(findings), []
    root = repo_root.resolve()
    sym_cache: dict[str, set[str] | None] = {}
    real_p1s: list[dict[str, Any]] = []
    demoted: list[str] = []
    for item in findings:
        if not isinstance(item, dict):
            continue
        file_ref = str(item.get("file") or "").strip().split(":", 1)[0]
        claim_txt = " ".join(str(item.get(k) or "") for k in ("issue", "title", "reason"))
        if not file_ref.endswith(".py") or not _UNDEFINED_CLAIM_RE.search(claim_txt):
            real_p1s.append(item)
            continue
        claimed = list(
            dict.fromkeys(
                tok for tok in _BACKTICK_IDENT_RE.findall(claim_txt) if tok not in _IGNORE_CLAIM_TOKENS
            )
        )
        if not claimed:
            real_p1s.append(item)
            continue
        if file_ref not in sym_cache:
            fp = (root / file_ref).resolve()
            try:
                fp.relative_to(root)
                ok_file = fp.is_file() and fp.stat().st_size <= 512 * 1024
                sym_cache[file_ref] = (
                    _collect_py_defined_symbols(ast.parse(fp.read_text(encoding="utf-8", errors="ignore")))
                    if ok_file
                    else None
                )
            except (ValueError, SyntaxError, OSError):
                sym_cache[file_ref] = None
        defined = sym_cache[file_ref]
        if defined is not None and all(sym in defined for sym in claimed):
            sym_list = ", ".join(f"`{s}`" for s in claimed[:4])
            demoted.append(f"`{file_ref}` (demoted false undefined-symbol P1: {sym_list} exists in AST)")
            continue
        real_p1s.append(item)
    return real_p1s, demoted


def extract_visible_diff_files(diff_excerpt: str) -> set[str]:
    visible: set[str] = set()
    for m in DIFF_FILE_RE.finditer(diff_excerpt or ""):
        visible.add(m.group(1).strip())
        visible.add(m.group(2).strip())
    return visible


def filter_truncated_p1_findings(
    findings: list[dict[str, Any]],
    visible_files: set[str],
    diff_was_truncated: bool,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Demote speculative P1s on files truncated out of the diff excerpt into spot-check hints."""
    real_p1s: list[dict[str, Any]] = []
    spot_checks: list[str] = []
    for item in findings:
        if not isinstance(item, dict):
            continue
        file_ref = str(item.get("file") or "").strip().split(":", 1)[0]
        line_ref = str(item.get("line") or "").lower()
        issue_txt = str(item.get("issue") or item.get("reason") or "").lower()
        admits_truncated = any(
            tok in line_ref or tok in issue_txt
            for tok in ("truncated", "diff is truncated", "diff truncated", "截断", "未完整展示")
        )
        unseen_file = bool(diff_was_truncated and file_ref and visible_files and file_ref not in visible_files)
        if admits_truncated or unseen_file:
            spot_checks.append(f"`{file_ref or '?'}` (diff truncated — manual spot-check recommended)")
            continue
        real_p1s.append(item)
    return real_p1s, spot_checks


def merge_chunk_reviews(
    chunk_results: list[dict[str, Any]],
    *,
    reviewed_files: list[str],
    omitted_files: list[str],
    contracts: list[Any] | None = None,
    max_chunks: int = 8,
) -> dict[str, Any]:
    """Merge and deduplicate chunk-level AI review outputs into one cockpit verdict."""
    seen_p1: set[tuple[str, str, str]] = set()
    p1s: list[dict[str, Any]] = []
    spot_checks: list[str] = []
    reverse_questions: list[str] = []
    summaries: list[str] = []
    errors: list[str] = []
    any_ok = False
    any_err = False
    for res in chunk_results:
        st = str(res.get("status") or "")
        if st == "completed":
            any_ok = True
        elif st in ("error", "partial_llm_error"):
            any_err = True
            errors.append(str(res.get("summary") or "chunk error"))
        for f in res.get("p1_findings") or []:
            if not isinstance(f, dict):
                continue
            issue_txt = str(f.get("issue") or f.get("reason") or "").strip().lower()[:60]
            key = (str(f.get("file") or "").strip(), str(f.get("line") or "").strip(), issue_txt)
            if key not in seen_p1:
                seen_p1.add(key)
                p1s.append(f)
        for s in res.get("spot_checks") or []:
            ss = str(s).strip()
            if ss and ss not in spot_checks:
                spot_checks.append(ss)
        for q in (res.get("reverse_questions") or []) + (res.get("tier3_questions") or []):
            qs = str(q).strip()
            if qs and qs not in reverse_questions:
                reverse_questions.append(qs)
        sm = str(res.get("summary") or "").strip()
        if st == "completed" and sm and sm not in summaries:
            summaries.append(sm)
    for rel in omitted_files:
        hint = f"`{rel}` (exceeded {max_chunks}-chunk review budget — manual spot-check recommended)"
        if hint not in spot_checks:
            spot_checks.append(hint)
    contract_names: list[str] = []
    for c in contracts or []:
        if isinstance(c, tuple) and c:
            contract_names.append(str(c[0]))
        elif isinstance(c, str) and c.startswith("[") and "]" in c:
            contract_names.append(c[1 : c.index("]")])
    total = len(reviewed_files) + len(omitted_files)
    coverage = f"{len(reviewed_files)}/{total} files across {len(chunk_results)} chunk(s)"
    if contract_names:
        coverage += " | Contracts: " + ", ".join(dict.fromkeys(contract_names))
    if any_err and not any_ok:
        status = "error"
    elif any_err:
        status = "partial_llm_error"
    elif omitted_files:
        status = "incomplete"
    else:
        status = "completed"
    verdict = (
        (summaries[0] if len(summaries) == 1 else f"Reviewed {coverage}; {len(p1s)} P1 blocker(s) found.")
        if any_ok
        else ("; ".join(errors[:2]) or "Reviewer API call failed.")
    )
    return {
        "status": status,
        "p1_findings": p1s,
        "spot_checks": spot_checks,
        "reverse_questions": reverse_questions[:3],
        "tier3_questions": reverse_questions[:3],
        "summary": verdict,
        "coverage": coverage,
        "chunks_reviewed": len(chunk_results),
        "reviewed_files_count": len(reviewed_files),
        "omitted_files_count": len(omitted_files),
    }


def _default_skip(rel: str) -> bool:
    low = str(rel or "").strip().lower()
    return not low or low.startswith(DEFAULT_SKIP_PREFIXES) or low.endswith(DEFAULT_SKIP_SUFFIXES)


def find_overlapping_files(
    my_files: list[str],
    other_mr_files: dict[str, list[str]],
    *,
    skip_fn: Callable[[str], bool] | None = None,
) -> list[dict[str, Any]]:
    """Return active MR/PR file collisions excluding docs/lockfiles/baselines."""
    checker = skip_fn or _default_skip
    my_code = {f for f in my_files if f and not checker(f) and not f.lower().endswith(".md") and not f.lower().startswith(DEFAULT_SKIP_PREFIXES)}
    if not my_code:
        return []
    overlaps: list[dict[str, Any]] = []
    for label, files in other_mr_files.items():
        shared = sorted(my_code.intersection(files))
        if shared:
            overlaps.append({"mr": label, "files": shared})
    return overlaps


def detect_active_mr_overlaps(
    api_url: str,
    project_id: str,
    current_mr_iid: str | int,
    token: str,
    my_files: list[str],
    *,
    current_target_branch: str = "",
    current_source_branch: str = "",
    skip_fn: Callable[[str], bool] | None = None,
) -> list[dict[str, Any]]:
    """Query opened GitLab MRs (paginated `/diffs`) and warn on concurrent file overlaps."""
    cur_iid = str(current_mr_iid or "").strip().lstrip("!")
    if not (api_url and project_id and cur_iid and token and my_files):
        return []
    other_map: dict[str, list[str]] = {}
    try:
        open_mrs = gitlab_get_paginated(
            api_url, token, f"projects/{project_id}/merge_requests?state=opened", per_page=100, max_pages=3, timeout=10
        )
        for mr in open_mrs[:30]:
            iid = str(mr.get("iid") or "")
            if not iid or iid == cur_iid:
                continue
            if current_target_branch and str(mr.get("source_branch") or "") == current_target_branch:
                continue
            if current_source_branch and str(mr.get("target_branch") or "") == current_source_branch:
                continue
            diffs = gitlab_get_paginated(
                api_url, token, f"projects/{project_id}/merge_requests/{iid}/diffs", per_page=100, max_pages=3, timeout=10
            )
            paths = [str(c.get("new_path") or c.get("old_path") or "") for c in diffs if isinstance(c, dict)]
            other_map[f"[MR !{iid}]({mr.get('web_url', '')}) (`{mr.get('source_branch', '')}`)"] = paths
    except Exception:
        return []
    return find_overlapping_files(my_files, other_map, skip_fn=skip_fn)


def detect_active_pr_overlaps_github(
    gh_client: GitHubClient,
    current_pr_number: str | int,
    my_files: list[str],
    *,
    current_target_branch: str = "",
    current_source_branch: str = "",
    skip_fn: Callable[[str], bool] | None = None,
) -> list[dict[str, Any]]:
    cur_num = str(current_pr_number or "").strip().lstrip("#")
    if not (gh_client and cur_num and my_files):
        return []
    other_map: dict[str, list[str]] = {}
    try:
        open_prs = gh_client.list_pull_requests(state="open", max_pages=2)
        for pr in open_prs[:30]:
            num = str(pr.get("number") or "")
            if not num or num == cur_num:
                continue
            head_ref = str(((pr.get("head") or {}).get("ref")) or "")
            base_ref = str(((pr.get("base") or {}).get("ref")) or "")
            if current_target_branch and head_ref == current_target_branch:
                continue
            if current_source_branch and base_ref == current_source_branch:
                continue
            paths = gh_client.list_pr_files(num)
            other_map[f"[PR #{num}]({pr.get('html_url', '')}) (`{head_ref}`)"] = paths
    except Exception:
        return []
    return find_overlapping_files(my_files, other_map, skip_fn=skip_fn)


def parse_positive_line(line_val: Any) -> int | None:
    m = re.match(r"^\s*(\d+)", str(line_val or ""))
    if not m:
        return None
    num = int(m.group(1))
    return num if num > 0 else None


def upsert_gitlab_mr_note(
    cfg: DevKitConfig,
    mr_iid: int,
    body: str,
    *,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    api, proj, tok = cfg.resolve_gitlab_auth(env)
    if not (api and proj and tok):
        return {"posted": False, "reason": "GITLAB_API_URL / PROJECT_ID / TOKEN not configured"}
    notes = gitlab_get_paginated(
        api, tok, f"projects/{proj}/merge_requests/{mr_iid}/notes", per_page=100, max_pages=10, timeout=20
    )
    for note in notes:
        if cfg.review_marker in str(note.get("body") or ""):
            res = gitlab_request(
                api, tok, f"projects/{proj}/merge_requests/{mr_iid}/notes/{note['id']}",
                method="PUT", body={"body": body}, timeout=20,
            )
            return {"posted": True, "action": "updated", "note_id": res.get("id") if isinstance(res, dict) else note["id"]}
    created = gitlab_request(
        api, tok, f"projects/{proj}/merge_requests/{mr_iid}/notes",
        method="POST", body={"body": body}, timeout=20,
    )
    return {"posted": True, "action": "created", "note_id": created.get("id") if isinstance(created, dict) else None}


def post_gitlab_inline_p1_discussions(
    cfg: DevKitConfig,
    mr_iid: int | str,
    p1_findings: list[dict[str, Any]],
    *,
    marker_prefix: str = "",
    max_inline: int | None = None,
    enable_suggestions: bool | None = None,
    env: Mapping[str, str] | None = None,
) -> int:
    """Post idempotent inline GitLab diff discussions (with native ```suggestion blocks when localized)."""
    if not p1_findings:
        return 0
    api, proj, tok = cfg.resolve_gitlab_auth(env)
    mr_s = str(mr_iid or "").strip().lstrip("!")
    if not (api and proj and mr_s and tok):
        return 0
    prefix = marker_prefix or getattr(cfg, "inline_marker_prefix", "ai-devkit-inline")
    cap = cfg.max_inline_p1 if max_inline is None else max_inline
    eff_suggestions = is_gitlab_suggestions_enabled(cfg, explicit=enable_suggestions, env=env)
    try:
        mr = gitlab_request(api, tok, f"projects/{proj}/merge_requests/{mr_s}", timeout=15)
        refs = (mr.get("diff_refs") or {}) if isinstance(mr, dict) else {}
        discussions = gitlab_get_paginated(
            api, tok, f"projects/{proj}/merge_requests/{mr_s}/discussions", per_page=100, max_pages=10, timeout=15
        )
    except Exception:
        return 0
    pat = re.compile(rf"<!--\s*{re.escape(prefix)}:[^>\s]+\s*-->")
    existing = {
        m.group(0)
        for d in discussions
        for note in (d.get("notes") or [])
        if isinstance(note, dict)
        for m in pat.finditer(str(note.get("body") or ""))
    }
    posted = 0
    for item in p1_findings:
        if posted >= cap:
            break
        if not isinstance(item, dict):
            continue
        rel = str(item.get("file") or "").strip().split(":", 1)[0]
        line_num = parse_positive_line(item.get("line"))
        if not rel or not line_num:
            continue
        marker = f"<!-- {prefix}:{rel}:{line_num} -->"
        if marker in existing:
            continue
        inline_body = format_gitlab_inline_discussion_body(
            marker, rel, line_num, item, include_suggestion=eff_suggestions, position_attached=True
        )
        fallback_body = format_gitlab_inline_discussion_body(
            marker, rel, line_num, item, include_suggestion=False, position_attached=False
        )
        disc_path = f"projects/{proj}/merge_requests/{mr_s}/discussions"
        ok_post = False
        if refs.get("base_sha") and refs.get("start_sha") and refs.get("head_sha"):
            payload = {
                "body": inline_body,
                "position": {
                    "base_sha": refs["base_sha"],
                    "start_sha": refs["start_sha"],
                    "head_sha": refs["head_sha"],
                    "position_type": "text",
                    "new_path": rel,
                    "new_line": line_num,
                },
            }
            try:
                gitlab_request(api, tok, disc_path, method="POST", body=payload, timeout=15)
                ok_post = True
            except Exception:
                ok_post = False
        if not ok_post:
            try:
                gitlab_request(api, tok, disc_path, method="POST", body={"body": fallback_body}, timeout=15)
                ok_post = True
            except Exception:
                continue
        if ok_post:
            existing.add(marker)
            posted += 1
    return posted


def sync_github_pr_review_labels(
    gh_client: GitHubClient,
    pr_num: int | str,
    tier: str,
    p1_findings: list[dict[str, Any]],
    status: str,
    *,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Keep `tier:*` and `ai:fix-review` labels aligned with review output (respecting `ai:fixing`)."""
    src = env if env is not None else os.environ
    auto_fix = str(src.get("AI_REVIEW_AUTO_LABEL_FIX") or "1").strip() != "0"
    try:
        pr = gh_client.get_pull_request(pr_num)
        cur = [str(lb.get("name") or "") for lb in (pr.get("labels") or []) if isinstance(lb, dict)]
        want_tier = f"tier:{tier.split('-', 1)[1]}" if "-" in tier else tier.lower()
        existing_rank = max((_TIER_LABEL_RANK.get(lb.lower(), 0) for lb in cur), default=0)
        want_rank = _TIER_LABEL_RANK.get(want_tier, 0)
        eff_rank = max(existing_rank, want_rank)
        eff_tier = f"tier:{eff_rank}" if eff_rank in (1, 2, 3) else ""
        nxt = [lb for lb in cur if lb.lower() not in _TIER_LABEL_RANK]
        if eff_tier:
            nxt.append(eff_tier)
        low = {lb.lower() for lb in nxt}
        if p1_findings:
            if auto_fix and "ai:fixing" not in low and "ai:fix-review" not in low:
                nxt.append("ai:fix-review")
        elif status == "completed":
            stale_fix = [lb for lb in ("ai:fix-review", "ai:fixing", "ai:fix-failed") if lb in low]
            if stale_fix:
                threads = gh_client.list_review_threads(pr_num)
                if isinstance(threads, list) and (not threads or all(bool(t.get("isResolved")) for t in threads)):
                    nxt = [lb for lb in nxt if lb.lower() not in set(stale_fix)]
                elif not isinstance(threads, list):
                    nxt = [lb for lb in nxt if lb.lower() != "ai:fix-review"]
        if [x.lower() for x in nxt] != [x.lower() for x in cur]:
            if hasattr(gh_client, "req"):
                gh_client.req("PUT", f"repos/{gh_client.repo}/issues/{pr_num}/labels", {"labels": nxt})
            else:
                cur_low = {x.lower() for x in cur}
                nxt_low = {x.lower() for x in nxt}
                for lb in cur:
                    if lb.lower() not in nxt_low:
                        gh_client.set_pr_labels(pr_num, current_labels=cur, remove=lb)
                for lb in nxt:
                    if lb.lower() not in cur_low:
                        gh_client.set_pr_labels(pr_num, current_labels=cur, add=lb)
            return {"updated": True, "labels": nxt}
        return {"updated": False, "labels": cur}
    except Exception as exc:
        print(f"[mr_review] WARN: failed to sync GitHub PR #{pr_num} labels: {exc}", file=sys.stderr)
        return {"updated": False, "error": str(exc)}


def _resolve_bot_review_forge(
    cfg: DevKitConfig,
    forge: str,
    *,
    gh_client: Any,
    gitlab_client: Any,
    project_id: str,
    repo_slug: str,
) -> str:
    exp = str(forge or "auto").strip().lower()
    if exp in ("github", "gitlab"):
        return exp
    if gitlab_client is not None:
        return "gitlab"
    if gh_client is not None:
        return "github"
    if project_id and not repo_slug:
        return "gitlab"
    if (cfg.forge_provider or "").strip().lower() == "gitlab" or (cfg.gitlab_project_id and not cfg.github_repo):
        return "gitlab"
    return "github"


def _resolve_gitlab_reviewer_bot_token(env_prefix: str, src: Mapping[str, str]) -> str:
    """Resolve dedicated GitLab Reviewer Bot token without falling back to general GITLAB_TOKEN/CI_JOB_TOKEN."""
    p_pfx = (env_prefix or "AI_DEVKIT").upper().strip("_")
    keys = [f"{p_pfx}_REVIEWER_BOT_TOKEN", "AI_DEVKIT_REVIEWER_BOT_TOKEN", "GITLAB_REVIEWER_BOT_TOKEN"]
    for key in keys:
        val = str(src.get(key) or "").strip()
        if val:
            return val
    return ""


def submit_independent_bot_review(
    cfg: DevKitConfig,
    *,
    pr_number: int | str,
    artifact_path: str = "",
    forge: str = "auto",
    repo_slug: str = "",
    project_id: str = "",
    api_url: str = "",
    reviewer: str = "",
    head_sha: str = "",
    patch_id: str = "",
    approve_mr: bool = False,
    dry_run: bool = False,
    env: Mapping[str, str] | None = None,
    gh_client: GitHubClient | None = None,
    gitlab_client: Any = None,
) -> dict[str, Any]:
    """Submit a least-privilege independent bot APPROVED review (with optional HMAC attestation) from review artifact."""
    src = env if env is not None else os.environ
    eff_num = str(pr_number).strip().lstrip("#!")
    art_p = Path(artifact_path) if artifact_path else (cfg.repo_root / cfg.review_artifact_path)
    if not art_p.is_absolute():
        art_p = cfg.repo_root / art_p
    if not art_p.is_file():
        return {"submitted": False, "reason": f"review artifact missing: {art_p}"}
    try:
        data = json.loads(art_p.read_text(encoding="utf-8"))
    except Exception as exc:
        return {"submitted": False, "reason": f"unreadable review artifact: {exc}"}
    rev_obj = data.get("review") if isinstance(data, dict) and isinstance(data.get("review"), dict) else {}
    status = str(rev_obj.get("status") or (data.get("status") if isinstance(data, dict) else "") or "").strip()
    p1_count = int(data.get("p1_count") if isinstance(data, dict) and data.get("p1_count") is not None else len(rev_obj.get("p1_findings") or []))
    omitted = int(rev_obj.get("omitted_files_count") or (data.get("omitted_files_count") if isinstance(data, dict) else 0) or 0)
    eff_sha = str(head_sha or (data.get("commit_sha") if isinstance(data, dict) else "") or "").strip()
    eff_pid = str(patch_id or (data.get("patch_id") if isinstance(data, dict) else "") or "").strip()
    eff_reviewer = str(reviewer or (data.get("reviewer_model") if isinstance(data, dict) else "") or "").strip()
    if status != "completed":
        return {"submitted": False, "reason": f"review status is {status!r} (must be 'completed')"}
    if p1_count > 0:
        return {"submitted": False, "reason": f"review reported {p1_count} P1 blocker(s)"}
    if omitted > 0:
        return {"submitted": False, "reason": f"review omitted {omitted} file(s) (incomplete coverage)"}
    if not (eff_sha and eff_reviewer):
        return {"submitted": False, "reason": "commit_sha and reviewer_model are required in review artifact"}

    eff_forge = _resolve_bot_review_forge(
        cfg, forge, gh_client=gh_client, gitlab_client=gitlab_client, project_id=project_id, repo_slug=repo_slug
    )
    eff_proj = ""
    if eff_forge == "gitlab":
        cfg_api, cfg_proj, _ = cfg.resolve_gitlab_auth(src)
        eff_api = (api_url or cfg_api).rstrip("/")
        eff_proj = (project_id or cfg_proj or str(getattr(gitlab_client, "project_id", "") or "")).strip("/")
        if not eff_proj:
            return {"submitted": False, "reason": "GitLab project ID not configured"}
        eff_repo = (repo_slug or cfg.project_slug or eff_proj).strip("/")
    else:
        cfg_api, cfg_repo = cfg._github_target(src)
        eff_api = (api_url or cfg_api).rstrip("/")
        eff_repo = (repo_slug or cfg_repo).strip("/")
        if not eff_repo:
            return {"submitted": False, "reason": "GitHub repository slug not configured"}

    lines = [
        "### Independent Two-Team Review Attestation",
        f"- Independent-Reviewer: {eff_reviewer}",
        "- Review-Verdict: APPROVE",
        f"- Reviewed-SHA: {eff_sha}",
    ]
    if eff_pid:
        lines.append(f"- Reviewed-Patch-ID: {eff_pid}")
    p_pfx = (cfg.env_prefix or "AI_DEVKIT").upper().strip("_")
    hmac_secret = str(src.get(f"{p_pfx}_REVIEW_HMAC_SECRET") or src.get("AI_DEVKIT_REVIEW_HMAC_SECRET") or "").strip()
    signed = False
    if hmac_secret:
        sig = sign_review_attestation(
            hmac_secret, repo=eff_repo, pr_number=eff_num, head_sha=eff_sha,
            verdict="APPROVE", reviewer=eff_reviewer, patch_id=eff_pid,
        )
        lines.append(format_review_attestation_marker(sig))
        if eff_pid:
            pid_sig = sign_review_attestation(
                hmac_secret, repo=eff_repo, pr_number=eff_num, head_sha="",
                verdict="APPROVE", reviewer=eff_reviewer, patch_id=eff_pid,
            )
            lines.append(format_review_patch_attestation_marker(pid_sig))
        signed = True
    body = "\n".join(lines) + "\n"
    if dry_run:
        out: dict[str, Any] = {
            "submitted": False, "dry_run": True, "forge": eff_forge, "repo": eff_repo,
            "pr_number": eff_num, "head_sha": eff_sha, "signed": signed, "body": body,
        }
        if eff_forge == "gitlab":
            out["project_id"] = eff_proj
            out["mr_iid"] = eff_num
        return out

    if eff_forge == "gitlab":
        gl = gitlab_client
        if gl is None:
            if not eff_api:
                return {"submitted": False, "reason": "GitLab API URL not configured"}
            tok = _resolve_gitlab_reviewer_bot_token(cfg.env_prefix, src)
            if not tok:
                return {"submitted": False, "reason": "GitLab reviewer bot token not configured (AI_DEVKIT_REVIEWER_BOT_TOKEN or GITLAB_REVIEWER_BOT_TOKEN)"}
            gl = GitLabClient(eff_proj, tok, api_url=eff_api)
        resp = gl.submit_pr_review(eff_num, event="APPROVE", body=body, commit_id=eff_sha, approve_mr=approve_mr)
        return {
            "submitted": True, "forge": "gitlab", "repo": eff_repo, "project_id": eff_proj,
            "pr_number": eff_num, "mr_iid": eff_num, "head_sha": eff_sha, "signed": signed,
            "review_id": resp.get("id") if isinstance(resp, dict) else None,
            "approved": bool(resp.get("approved")) if isinstance(resp, dict) else False,
        }

    client = gh_client
    if client is None:
        app_id, inst_id, pem = resolve_reviewer_app_credentials(cfg.env_prefix, src)
        if app_id and inst_id and pem:
            tok = str(mint_installation_token(app_id, inst_id, pem, api_url=eff_api, scope="reviewer", repositories=[eff_repo])["token"])
        else:
            tok = str(src.get(f"{p_pfx}_REVIEWER_BOT_TOKEN") or src.get("AI_DEVKIT_REVIEWER_BOT_TOKEN") or "").strip()
        if not tok:
            return {"submitted": False, "reason": "reviewer bot credentials not configured (AI_DEVKIT_REVIEWER_APP_* or AI_DEVKIT_REVIEWER_BOT_TOKEN)"}
        client = GitHubClient(eff_repo, tok, api_url=eff_api)

    resp = client.submit_pr_review(eff_num, event="APPROVE", body=body, commit_id=eff_sha)
    return {"submitted": True, "forge": "github", "repo": eff_repo, "pr_number": eff_num, "head_sha": eff_sha, "signed": signed, "review_id": resp.get("id") if isinstance(resp, dict) else None}
