"""Gate: MR/PR hygiene, Agent-Ready templates, Git trailers & `ai/*` diff budget ratchet."""
from __future__ import annotations

import os
from pathlib import Path
import re
import subprocess

from ..config import DevKitConfig
from ..forge.env import is_github_pr_env, resolve_github_pr_payload
from .scope_guard import check_allowed_paths_scope, is_allowed_paths_required, resolve_allowed_paths
from .two_team_sod import (
    TRAILER_AUTHOR_MODEL_FIELD_RE,
    TRAILER_REVIEWER_RE,
    TRAILER_VERDICT_RE,
    TWO_TEAM_TEMPLATE_MARKERS,
    VALID_REVIEW_VERDICTS,
    check_two_team_review_metadata,
    clean_meta_value,
    has_pr_body_two_team_entries,
    is_placeholder,
    is_reviewed_sha_required,
    is_strict_reviewer_identity_enabled,
    is_truthy_flag,
    is_two_team_review_required,
    model_families,
)

GITLAB_REQUIRED_TEMPLATES = {
    ".gitlab/issue_templates/agent_ready.md": ("Tier-1", "I/O"),
    ".gitlab/merge_request_templates/Default.md": ("Risk Tier", "Proof of Work", "Work-Item"),
}
GITHUB_REQUIRED_TEMPLATES = {
    ".github/ISSUE_TEMPLATE/agent_ready.md": ("Tier-1", "I/O"),
    ".github/PULL_REQUEST_TEMPLATE.md": ("Risk Tier", "Proof of Work", "Work-Item"),
}
REQUIRED_TEMPLATES = GITLAB_REQUIRED_TEMPLATES

NON_BUSINESS_PREFIXES = (
    "tests/",
    "docs/",
    ".gitlab/",
    ".github/issue_template/",
    ".agents/",
    "tools/gates/baselines/",
)
NON_BUSINESS_EXACT = (".github/pull_request_template.md", ".github/labels.yml", ".github/codeowners")
NON_BUSINESS_SUFFIXES = (
    ".md",
    ".lock",
    "package-lock.json",
    ".snap",
    ".json",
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

TRAILER_MODEL_RE = re.compile(r"^AI-Author-Model:\s*([a-zA-Z0-9._-]+)\s*$", re.M | re.I)
TRAILER_WORK_RE = re.compile(r"^Work-Item:\s*(\S+)\s*$", re.M | re.I)


def _git(repo_root: Path, *args: str) -> tuple[int, str]:
    proc = subprocess.run(["git", "-C", str(repo_root), *args], capture_output=True, text=True)
    return proc.returncode, proc.stdout


def _git_patch_id(repo_root: Path, base_sha: str, head_ref: str = "HEAD") -> str:
    diff_proc = subprocess.run(
        ["git", "-C", str(repo_root), "diff", "--no-ext-diff", "--binary", f"{base_sha}...{head_ref}"],
        capture_output=True,
    )
    if diff_proc.returncode != 0 or not diff_proc.stdout.strip():
        return ""
    pid_proc = subprocess.run(
        ["git", "-C", str(repo_root), "patch-id", "--stable"],
        input=diff_proc.stdout,
        capture_output=True,
    )
    if pid_proc.returncode != 0:
        return ""
    first = pid_proc.stdout.decode("utf-8", errors="ignore").strip().splitlines()
    if not first:
        return ""
    tok = first[0].split()[0].strip()
    return tok if len(tok) == 40 else ""


def _is_business_file(
    rel: str,
    *,
    extra_prefixes: tuple[str, ...] = (),
    extra_suffixes: tuple[str, ...] = (),
) -> bool:
    low = rel.replace("\\", "/").lower()
    all_prefixes = NON_BUSINESS_PREFIXES + tuple(p.lower() for p in extra_prefixes)
    all_suffixes = NON_BUSINESS_SUFFIXES + tuple(s.lower() for s in extra_suffixes)
    if low in NON_BUSINESS_EXACT or low.startswith(all_prefixes):
        return False
    if "/tests/" in f"/{low}" or "/__tests__/" in f"/{low}":
        return False
    if low.endswith(all_suffixes):
        return False
    return True


def check_commit_trailers(commit_messages: list[str]) -> list[str]:
    missing: list[str] = []
    for idx, msg in enumerate(commit_messages, start=1):
        has_model = bool(TRAILER_MODEL_RE.search(msg))
        has_work = bool(TRAILER_WORK_RE.search(msg))
        if not has_model or not has_work:
            first = msg.splitlines()[0] if msg.splitlines() else f"commit#{idx}"
            absent = [t for t, ok in (("AI-Author-Model", has_model), ("Work-Item", has_work)) if not ok]
            missing.append(f"commit {first!r} missing trailer(s): {', '.join(absent)}")
    return missing


def _numstat_effective_net(added_s: str, deleted_s: str) -> int:
    if added_s.isdigit() and deleted_s.isdigit():
        a, d = int(added_s), int(deleted_s)
        return abs(a - d) if d > a else a
    return 0


def _parse_numstat_map(lines: list[str]) -> dict[str, tuple[str, str]]:
    parsed: dict[str, tuple[str, str]] = {}
    for line in lines:
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        parsed[parts[2]] = (parts[0], parts[1])
    return parsed


def _intersect_numstat_excluding_main(base_lines: list[str], main_lines: list[str]) -> list[str]:
    base_map = _parse_numstat_map(base_lines)
    main_map = _parse_numstat_map(main_lines)
    out: list[str] = []
    for rel in sorted(set(base_map) & set(main_map)):
        ba, bd = base_map[rel]
        ma, md = main_map[rel]
        chosen = (ba, bd) if _numstat_effective_net(ba, bd) <= _numstat_effective_net(ma, md) else (ma, md)
        out.append(f"{chosen[0]}\t{chosen[1]}\t{rel}")
    return out


def check_ai_diff_budget(
    numstat_lines: list[str],
    *,
    max_files: int = 8,
    max_lines: int = 350,
    extra_prefixes: tuple[str, ...] = (),
    extra_suffixes: tuple[str, ...] = (),
) -> list[str]:
    files: set[str] = set()
    net_lines = 0
    for line in numstat_lines:
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        added_s, deleted_s, rel = parts[0], parts[1], parts[2]
        if not _is_business_file(rel, extra_prefixes=extra_prefixes, extra_suffixes=extra_suffixes):
            continue
        files.add(rel)
        net_lines += _numstat_effective_net(added_s, deleted_s)
    failures: list[str] = []
    if len(files) > max_files:
        failures.append(f"ai/* MR touches {len(files)} business files (limit <= {max_files})")
    if net_lines > max_lines:
        failures.append(f"ai/* MR adds {net_lines} business lines (limit <= {max_lines})")
    return failures


def resolve_preferred_base_ref(
    repo_root: Path,
    default_branch: str = "main",
    *,
    env_prefix: str = "AI_DEVKIT",
    explicit: str = "",
) -> str:
    """Prefer `origin/<default_branch>` over a stale local default branch in worktrees."""
    p = env_prefix.upper().strip("_")
    target = (os.environ.get("CI_DEFAULT_BRANCH") or os.environ.get("GITHUB_BASE_REF") or default_branch or "main").strip()
    candidates = [os.environ.get("AI_DEVKIT_MAIN_REF", "").strip()]
    if p and p != "AI_DEVKIT":
        candidates.append(os.environ.get(f"{p}_GATE_MAIN_REF", "").strip())
    candidates.extend((f"refs/remotes/origin/{target}", f"origin/{target}", "origin/main"))
    remote_ref = ""
    for cand in candidates:
        if not cand:
            continue
        rc, _ = _git(repo_root, "cat-file", "-e", f"{cand}^{{commit}}")
        if rc == 0:
            remote_ref = cand
            break
    if not explicit:
        return remote_ref
    rc_exp, exp_sha = _git(repo_root, "rev-parse", "--verify", f"{explicit}^{{commit}}")
    if rc_exp != 0 or not remote_ref:
        return explicit
    local_names = {target, "main", f"refs/heads/{target}", "refs/heads/main"}
    if explicit in local_names:
        rc_rem, rem_sha = _git(repo_root, "rev-parse", "--verify", f"{remote_ref}^{{commit}}")
        if rc_rem == 0 and exp_sha.strip() != rem_sha.strip():
            rc_anc, _ = _git(repo_root, "merge-base", "--is-ancestor", exp_sha.strip(), rem_sha.strip())
            if rc_anc == 0:
                return remote_ref
    return explicit


def _resolve_merged_main_ref(repo_root: Path, base_sha: str, default_branch: str = "main", env_prefix: str = "AI_DEVKIT") -> str:
    if not base_sha or base_sha == "HEAD":
        return ""
    p = env_prefix.upper().strip("_")
    target = (os.environ.get("CI_DEFAULT_BRANCH") or os.environ.get("GITHUB_BASE_REF") or default_branch or "main").strip()
    candidates = [os.environ.get("AI_DEVKIT_MAIN_REF", "").strip()]
    if p and p != "AI_DEVKIT":
        candidates.append(os.environ.get(f"{p}_GATE_MAIN_REF", "").strip())
    candidates.extend((f"refs/remotes/origin/{target}", f"origin/{target}", "origin/main", target))
    for cand in candidates:
        if not cand:
            continue
        rc, _ = _git(repo_root, "cat-file", "-e", f"{cand}^{{commit}}")
        if rc == 0:
            rc_mb, out_mb = _git(repo_root, "merge-base", "HEAD", cand)
            merged_main = out_mb.strip() if rc_mb == 0 else ""
            if merged_main:
                rc_anc, _ = _git(repo_root, "merge-base", "--is-ancestor", merged_main, base_sha)
                if rc_anc != 0:
                    return merged_main
            break
    return ""


def resolve_commit_author_models(
    repo_root: Path,
    *,
    default_branch: str = "main",
    env_prefix: str = "AI_DEVKIT",
    base_sha: str = "",
    merged_main: str = "",
) -> set[str]:
    """Extract non-placeholder `AI-Author-Model` commit trailer values on the current branch."""
    eff_base = base_sha.strip() or resolve_preferred_base_ref(repo_root, default_branch, env_prefix=env_prefix)
    args = ["log", "--no-merges", "--format=%B%x1e", "HEAD"]
    has_base = False
    if eff_base:
        rc_b, _ = _git(repo_root, "cat-file", "-e", f"{eff_base}^{{commit}}")
        if rc_b == 0:
            has_base = True
            eff_mm = merged_main or _resolve_merged_main_ref(repo_root, eff_base, default_branch, env_prefix)
            args.append(f"^{eff_base}")
            if eff_mm:
                args.append(f"^{eff_mm}")
    if not has_base:
        args.insert(1, "-n1")
    rc, out = _git(repo_root, *args)
    if (rc != 0 or not out.strip()) and "-n1" not in args:
        rc, out = _git(repo_root, "log", "-n1", "--no-merges", "--format=%B%x1e", "HEAD")
    if rc != 0 or not out.strip():
        rc, out = _git(repo_root, "log", "-n1", "--format=%B%x1e", "HEAD")
    if rc != 0:
        return set()
    return {
        clean_meta_value(m.group(1))
        for msg in out.split("\x1e")
        for m in TRAILER_MODEL_RE.finditer(msg)
        if not is_placeholder(m.group(1))
    }


def _required_templates(
    cfg: DevKitConfig,
    *,
    in_gitlab_mr: bool,
    in_github_pr: bool,
    require_two_team: bool = False,
) -> dict[str, tuple[str, ...]]:
    root = cfg.repo_root
    has_gl = (root / ".gitlab").is_dir()
    has_gh = (root / ".github").is_dir()
    if cfg.forge_provider == "dual":
        specs = {**GITLAB_REQUIRED_TEMPLATES, **GITHUB_REQUIRED_TEMPLATES}
    elif cfg.forge_provider == "github":
        specs = dict(GITHUB_REQUIRED_TEMPLATES)
    elif cfg.forge_provider == "gitlab":
        specs = dict(GITLAB_REQUIRED_TEMPLATES)
    elif in_github_pr and not in_gitlab_mr:
        specs = dict(GITHUB_REQUIRED_TEMPLATES)
    elif in_gitlab_mr:
        specs = dict(GITLAB_REQUIRED_TEMPLATES)
    elif has_gh and has_gl:
        specs = {**GITLAB_REQUIRED_TEMPLATES, **GITHUB_REQUIRED_TEMPLATES}
    elif has_gh and not has_gl:
        specs = dict(GITHUB_REQUIRED_TEMPLATES)
    else:
        specs = dict(GITLAB_REQUIRED_TEMPLATES)

    extra_tpls = cfg.gate_option("mr_hygiene", "required_templates", {})
    if isinstance(extra_tpls, dict):
        if cfg.forge_provider == "dual":
            allow_gh, allow_gl = True, True
        elif cfg.forge_provider == "github":
            allow_gh, allow_gl = True, has_gl
        elif cfg.forge_provider == "gitlab":
            allow_gh, allow_gl = has_gh, True
        else:
            allow_gh = has_gh or in_github_pr
            allow_gl = has_gl or in_gitlab_mr
        for rel, markers in extra_tpls.items():
            rel_s = str(rel).strip()
            if not rel_s:
                continue
            if rel_s.startswith(".github/") and not allow_gh:
                continue
            if rel_s.startswith(".gitlab/") and not allow_gl:
                continue
            if isinstance(markers, (list, tuple)):
                specs[rel_s] = tuple(str(m) for m in markers if str(m))
    if require_two_team:
        for tpl_rel in (".github/PULL_REQUEST_TEMPLATE.md", ".gitlab/merge_request_templates/Default.md"):
            if tpl_rel in specs:
                existing = list(specs[tpl_rel])
                for marker in TWO_TEAM_TEMPLATE_MARKERS:
                    if marker not in existing:
                        existing.append(marker)
                specs[tpl_rel] = tuple(existing)
    return specs


def check(cfg: DevKitConfig, *, write_baseline: bool = False) -> tuple[bool, str]:
    del write_baseline
    failures: list[str] = []
    in_gitlab_mr = bool(os.environ.get("CI_MERGE_REQUEST_IID", "").strip())
    in_github_pr = (not in_gitlab_mr) and is_github_pr_env()
    in_mr = in_gitlab_mr or in_github_pr
    strict_two_team = in_mr and is_two_team_review_required(cfg)

    tpl_specs = _required_templates(
        cfg,
        in_gitlab_mr=in_gitlab_mr,
        in_github_pr=in_github_pr,
        require_two_team=strict_two_team,
    )
    for rel, needles in tpl_specs.items():
        fp = cfg.repo_root / rel
        if not fp.is_file():
            failures.append(f"missing template: {rel}")
            continue
        txt = fp.read_text(encoding="utf-8", errors="ignore")
        for needle in needles:
            if needle not in txt:
                failures.append(f"{rel} missing required marker {needle!r}")

    branch = (
        os.environ.get("CI_MERGE_REQUEST_SOURCE_BRANCH_NAME")
        or os.environ.get("GITHUB_HEAD_REF")
        or os.environ.get("CI_COMMIT_BRANCH")
        or os.environ.get("GITHUB_REF_NAME")
        or ""
    ).strip()
    if not branch:
        rc, out = _git(cfg.repo_root, "rev-parse", "--abbrev-ref", "HEAD")
        branch = out.strip() if rc == 0 else ""

    gh_pr = resolve_github_pr_payload() if in_github_pr else {}
    gh_base = ""
    if not in_gitlab_mr:
        gh_base = os.environ.get("GITHUB_PR_BASE_SHA", "").strip()
        if not gh_base and isinstance(gh_pr.get("base"), dict):
            gh_base = str(gh_pr["base"].get("sha") or "").strip()

    p = cfg.env_prefix.upper().strip("_")
    prefixed_base = os.environ.get(f"{p}_GATE_BASE_REF", "").strip() if (p and p != "AI_DEVKIT") else ""
    base_sha = (
        os.environ.get("CI_MERGE_REQUEST_DIFF_BASE_SHA")
        or os.environ.get("AI_DEVKIT_BASE_REF")
        or prefixed_base
        or gh_base
        or ""
    ).strip()
    is_ai_branch = branch.startswith("ai/")
    if not in_mr and is_ai_branch:
        base_sha = resolve_preferred_base_ref(cfg.repo_root, cfg.default_branch, env_prefix=p, explicit=base_sha)

    raw_ep = cfg.gate_option("mr_hygiene", "extra_non_business_prefixes", [])
    raw_es = cfg.gate_option("mr_hygiene", "extra_non_business_suffixes", [])
    extra_prefixes = tuple(str(x).strip() for x in raw_ep if str(x).strip()) if isinstance(raw_ep, (list, tuple)) else ()
    extra_suffixes = tuple(str(x).strip() for x in raw_es if str(x).strip()) if isinstance(raw_es, (list, tuple)) else ()

    mr_desc = os.environ.get("CI_MERGE_REQUEST_DESCRIPTION", "")
    if not mr_desc and not in_gitlab_mr:
        mr_desc = os.environ.get("GITHUB_PR_BODY", "")
        if not mr_desc and in_github_pr:
            mr_desc = str(gh_pr.get("body") or "")
    merged_main = ""

    if in_mr and not base_sha:
        missing = "GITHUB_PR_BASE_SHA" if in_github_pr and not in_gitlab_mr else "CI_MERGE_REQUEST_DIFF_BASE_SHA"
        failures.append(f"{missing} missing inside MR/PR pipeline (fail-closed)")
    elif base_sha and (in_mr or is_ai_branch):
        rc_b, _ = _git(cfg.repo_root, "cat-file", "-e", f"{base_sha}^{{commit}}")
        if rc_b != 0:
            if in_mr:
                failures.append(
                    f"MR/PR base SHA={base_sha[:12]} is unreachable in shallow clone "
                    "(fail-closed; set GIT_DEPTH=0 / fetch-depth: 0)"
                )
        else:
            merged_main = _resolve_merged_main_ref(cfg.repo_root, base_sha, cfg.default_branch, p)
            if is_ai_branch:
                log_args = (
                    ("log", "--format=%B%x1e", "HEAD", f"^{base_sha}", f"^{merged_main}")
                    if merged_main
                    else ("log", "--format=%B%x1e", f"{base_sha}..HEAD")
                )
                rc_log, log_out = _git(cfg.repo_root, *log_args)
            else:
                non_merge_args = ["log", "-n", "1", "--no-merges", "--format=%B%x1e", "HEAD", f"^{base_sha}"]
                if merged_main:
                    non_merge_args.append(f"^{merged_main}")
                rc_log, log_out = _git(cfg.repo_root, *non_merge_args)
                if rc_log != 0 or not log_out.strip():
                    rc_log, log_out = _git(cfg.repo_root, "log", "-n", "1", "--format=%B%x1e", "HEAD")

            if rc_log == 0 and log_out.strip():
                msgs = [m.strip() for m in log_out.split("\x1e") if m.strip()]
                trailer_desc = mr_desc if (in_mr or os.environ.get("CI_MERGE_REQUEST_DESCRIPTION", "")) else ""
                if not (TRAILER_MODEL_RE.search(trailer_desc) and TRAILER_WORK_RE.search(trailer_desc)):
                    failures.extend(check_commit_trailers(msgs))

            if is_ai_branch:
                rc_num, ns_out = _git(cfg.repo_root, "diff", "--numstat", "--no-renames", f"{base_sha}...HEAD")
                if rc_num == 0:
                    if merged_main:
                        rc_ms, ms_out = _git(cfg.repo_root, "diff", "--numstat", "--no-renames", f"{merged_main}..HEAD")
                        eff_lines = (
                            _intersect_numstat_excluding_main(ns_out.splitlines(), ms_out.splitlines())
                            if rc_ms == 0
                            else ns_out.splitlines()
                        )
                    else:
                        eff_lines = ns_out.splitlines()
                    failures.extend(
                        check_ai_diff_budget(
                            eff_lines,
                            max_files=cfg.max_ai_business_files,
                            max_lines=cfg.max_ai_net_lines,
                            extra_prefixes=extra_prefixes,
                            extra_suffixes=extra_suffixes,
                        )
                    )
            if is_ai_branch or resolve_allowed_paths(cfg.repo_root, mr_desc)[0]:
                allowed_pats, _ = resolve_allowed_paths(cfg.repo_root, mr_desc)
                changed_paths = [ln.split("\t")[2] for ln in eff_lines if len(ln.split("\t")) >= 3] if is_ai_branch and rc_num == 0 else []
                if not changed_paths and not is_ai_branch:
                    rc_np, np_out = _git(cfg.repo_root, "diff", "--name-only", f"{base_sha}...HEAD")
                    changed_paths = [p_ln.strip() for p_ln in np_out.splitlines() if p_ln.strip()] if rc_np == 0 else []
                if allowed_pats:
                    sc_ok, _, sc_msg = check_allowed_paths_scope(changed_paths, allowed_pats)
                    if not sc_ok:
                        failures.append(sc_msg)
                elif is_ai_branch and is_allowed_paths_required(cfg):
                    failures.append("Allowed-Paths declaration missing on ai/* branch (required by config)")

    if mr_desc or strict_two_team:
        commit_authors = resolve_commit_author_models(
            cfg.repo_root,
            default_branch=cfg.default_branch,
            env_prefix=p,
            base_sha=base_sha,
            merged_main=merged_main,
        )
        gh_head_sha = (
            str((gh_pr.get("head") or {}).get("sha") or "").strip()
            if isinstance(gh_pr.get("head"), dict)
            else ""
        )
        head_sha = (
            os.environ.get("CI_MERGE_REQUEST_SOURCE_BRANCH_SHA")
            or os.environ.get("GITHUB_PR_HEAD_SHA")
            or gh_head_sha
            or os.environ.get("CI_COMMIT_SHA")
            or ""
        ).strip()
        if not head_sha:
            rc_h, out_h = _git(cfg.repo_root, "rev-parse", "HEAD")
            head_sha = out_h.strip() if rc_h == 0 else ""
        patch_id = ""
        if base_sha:
            rc_bp, _ = _git(cfg.repo_root, "cat-file", "-e", f"{base_sha}^{{commit}}")
            if rc_bp == 0:
                pid_head = "HEAD"
                if head_sha:
                    rc_hp, _ = _git(cfg.repo_root, "cat-file", "-e", f"{head_sha}^{{commit}}")
                    if rc_hp == 0:
                        pid_head = head_sha
                patch_id = _git_patch_id(cfg.repo_root, base_sha, pid_head)
        defer_to_bot_review = (
            strict_two_team
            and is_strict_reviewer_identity_enabled(cfg)
            and not has_pr_body_two_team_entries(mr_desc)
        )
        failures.extend(
            check_two_team_review_metadata(
                mr_desc,
                commit_authors=commit_authors,
                require_verdict=(strict_two_team and not defer_to_bot_review),
                head_sha=head_sha,
                patch_id=patch_id,
                require_reviewed_sha=(
                    is_reviewed_sha_required(cfg) if (strict_two_team and not defer_to_bot_review) else False
                ),
                cfg=cfg,
            )
        )

    if failures:
        return False, "; ".join(failures[:8])
    return True, "PASS: templates, trailers, two-team metadata & ai/* diff budget verified"
