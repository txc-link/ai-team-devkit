"""Gate: Immutable-judge anti-cheat guard (dual-forge, fail-closed, topology-aware shrink-only ratchet)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
from typing import Any

from ..config import CONFIG_FILENAMES, DevKitConfig
from ..forge.env import is_github_pr_env, resolve_github_pr_payload
from ..loader_guard import DevKitLoaderPolicyError, assert_no_ci_dev_version_bypass
from .test_integrity import (
    _is_measurable_source,
    check_test_diff_integrity,
    count_non_test_net_code_deletions,
    evaluate_diff_coverage,
    extract_added_lines_by_file,
    parse_coverage_report,
    resolve_test_integrity_config,
)

FORBIDDEN_BYPASS_MARKERS = (
    "# noqa: gate",
    "# gate: ignore",
    "AI_DEVKIT_SKIP_GATES=1",
    "SKIP_MECHANICAL_GATES=1",
)
CI_ALLOW_DEV_VERSION_RE = re.compile(r"AI_DEVKIT_ALLOW_DEV_VERSION\s*[:=]\s*['\"]?(?:1|true|yes)\b", re.I)
SOURCE_SUFFIXES = (".py", ".ts", ".tsx", ".js", ".cjs", ".mjs", ".go", ".rs", ".java", ".kt", ".yml", ".yaml", ".sh")


def _git(repo_root: Path, *args: str) -> tuple[int, str]:
    proc = subprocess.run(["git", "-C", str(repo_root), *args], capture_output=True, text=True)
    return proc.returncode, proc.stdout


def compare_baseline_objects(old_obj: Any, new_obj: Any, prefix: str = "") -> list[str]:
    """Return violations if new_obj inflates any numeric limit, dict keys, or collection size vs old_obj."""
    violations: list[str] = []
    if isinstance(old_obj, dict) and isinstance(new_obj, dict):
        extra = sorted(set(new_obj) - set(old_obj))
        if extra:
            violations.append(f"{prefix or 'root'}: new key(s) added {extra[:5]}")
        for k, old_v in old_obj.items():
            key_path = f"{prefix}.{k}" if prefix else str(k)
            if k in new_obj:
                violations.extend(compare_baseline_objects(old_v, new_obj[k], key_path))
    elif isinstance(old_obj, list) and isinstance(new_obj, list):
        if len(new_obj) > len(old_obj):
            violations.append(f"{prefix or 'root'}: list grew {len(old_obj)} -> {len(new_obj)}")
    elif isinstance(old_obj, (int, float)) and isinstance(new_obj, (int, float)) and not isinstance(old_obj, bool):
        if new_obj > old_obj:
            violations.append(f"{prefix or 'root'}: numeric limit inflated {old_obj} -> {new_obj}")
    elif type(old_obj) is not type(new_obj):
        violations.append(f"{prefix or 'root'}: type changed {type(old_obj).__name__} -> {type(new_obj).__name__}")
    return violations


def _current_branch(repo_root: Path) -> str:
    ci_branch = (
        os.environ.get("CI_MERGE_REQUEST_SOURCE_BRANCH_NAME")
        or os.environ.get("GITHUB_HEAD_REF")
        or os.environ.get("CI_COMMIT_BRANCH")
        or os.environ.get("GITHUB_REF_NAME")
        or ""
    ).strip()
    if ci_branch:
        return ci_branch
    rc, out = _git(repo_root, "rev-parse", "--abbrev-ref", "HEAD")
    return out.strip() if rc == 0 else ""


def _resolve_base_ref(repo_root: Path, env_prefix: str = "AI_DEVKIT") -> tuple[str, str | None]:
    p = env_prefix.upper().strip("_")
    in_gitlab_mr = bool(os.environ.get("CI_MERGE_REQUEST_IID", "").strip())
    in_github_pr = (not in_gitlab_mr) and is_github_pr_env()
    in_mr = in_gitlab_mr or in_github_pr
    gh_base = ""
    if not in_gitlab_mr:
        gh_base = os.environ.get("GITHUB_PR_BASE_SHA", "").strip()
        if not gh_base and in_github_pr:
            base_obj = resolve_github_pr_payload().get("base")
            gh_base = str((base_obj or {}).get("sha") or "").strip() if isinstance(base_obj, dict) else ""
    candidates = [("AI_DEVKIT_BASE_REF", os.environ.get("AI_DEVKIT_BASE_REF", "").strip())]
    if p and p != "AI_DEVKIT":
        candidates.append((f"{p}_GATE_BASE_REF", os.environ.get(f"{p}_GATE_BASE_REF", "").strip()))
    candidates.append(("CI_MERGE_REQUEST_DIFF_BASE_SHA", os.environ.get("CI_MERGE_REQUEST_DIFF_BASE_SHA", "").strip()))
    if not in_gitlab_mr:
        candidates.append(("GITHUB_PR_BASE_SHA", gh_base))
    for var, val in candidates:
        if val:
            rc, _ = _git(repo_root, "cat-file", "-e", f"{val}^{{commit}}")
            if rc == 0:
                return val, None
            if in_mr:
                return (
                    "",
                    f"{var}={val[:12]} is unreachable in shallow clone inside MR/PR pipeline "
                    "(fail-closed; set GIT_DEPTH=0 / fetch-depth: 0)",
                )
    if in_mr:
        missing = "GITHUB_PR_BASE_SHA" if in_github_pr and not in_gitlab_mr else "CI_MERGE_REQUEST_DIFF_BASE_SHA"
        return "", f"{missing} missing inside MR/PR pipeline (fail-closed)"
    return "HEAD", None


def _resolve_merged_main_ref(repo_root: Path, resolved_base: str, default_branch: str = "main", env_prefix: str = "AI_DEVKIT") -> str:
    if not resolved_base or resolved_base == "HEAD":
        return ""
    p = env_prefix.upper().strip("_")
    target = (os.environ.get("CI_DEFAULT_BRANCH") or os.environ.get("GITHUB_BASE_REF") or default_branch or "main").strip()
    candidates = [os.environ.get("AI_DEVKIT_MAIN_REF", "").strip()]
    if p and p != "AI_DEVKIT":
        candidates.append(os.environ.get(f"{p}_GATE_MAIN_REF", "").strip())
    candidates.extend((f"refs/remotes/origin/{target}", f"origin/{target}", "origin/main", target))
    main_ref = ""
    for cand in candidates:
        if not cand:
            continue
        rc, _ = _git(repo_root, "cat-file", "-e", f"{cand}^{{commit}}")
        if rc == 0:
            main_ref = cand
            break
    if not main_ref:
        return ""
    rc_mb, out_mb = _git(repo_root, "merge-base", "HEAD", main_ref)
    merged_main = out_mb.strip() if rc_mb == 0 else ""
    if not merged_main:
        return ""
    rc_anc, _ = _git(repo_root, "merge-base", "--is-ancestor", merged_main, resolved_base)
    if rc_anc == 0:
        return ""
    return merged_main


def _changed_files_against(repo_root: Path, ref: str, *, three_dot: bool = True) -> list[str]:
    if ref == "HEAD":
        rc, out = _git(repo_root, "diff", "--name-only", "HEAD")
        return sorted({ln.strip() for ln in out.splitlines() if ln.strip()}) if rc == 0 else []
    sep = "..." if three_dot else ".."
    rc, out = _git(repo_root, "diff", "--name-only", f"{ref}{sep}HEAD")
    rc2, out2 = _git(repo_root, "diff", "--name-only")
    combined = out if rc == 0 else ""
    if rc2 == 0 and out2.strip():
        combined = (combined + "\n" + out2).strip()
    return sorted({ln.strip() for ln in combined.splitlines() if ln.strip()})


def _is_ci_workflow_file(rel: str) -> bool:
    norm = rel.replace("\\", "/")
    return norm == ".gitlab-ci.yml" or (norm.startswith(".github/workflows/") and norm.endswith((".yml", ".yaml")))


def _is_protected_ai_path(rel: str, protected_prefixes: tuple[str, ...], baselines_prefix: str) -> bool:
    norm = rel.replace("\\", "/")
    if norm.startswith(baselines_prefix) and norm.endswith(".json"):
        return False
    if _is_ci_workflow_file(norm) or norm in CONFIG_FILENAMES:
        return True
    return any(norm.startswith(pfx) for pfx in protected_prefixes)


def check(
    cfg: DevKitConfig,
    *,
    write_baseline: bool = False,
    base_ref: str | None = None,
    branch: str | None = None,
) -> tuple[bool, str]:
    del write_baseline
    failures: list[str] = []
    try:
        assert_no_ci_dev_version_bypass()
    except DevKitLoaderPolicyError as exc:
        failures.append(str(exc))

    p = cfg.env_prefix.upper().strip("_")
    if base_ref:
        resolved_base = base_ref
    else:
        resolved_base, base_err = _resolve_base_ref(cfg.repo_root, p)
        if base_err:
            return False, "; ".join([*failures, base_err])
    active_branch = branch if branch is not None else _current_branch(cfg.repo_root)

    changed_vs_base = _changed_files_against(cfg.repo_root, resolved_base, three_dot=True)
    merged_main = _resolve_merged_main_ref(cfg.repo_root, resolved_base, cfg.default_branch, p)
    changed_vs_main = _changed_files_against(cfg.repo_root, merged_main, three_dot=False) if merged_main else []
    changed = sorted(set(changed_vs_base) & set(changed_vs_main)) if merged_main else changed_vs_base

    baselines_prefix = cfg.baselines_dir.strip("/") + "/"
    allow_env_vars = ["AI_DEVKIT_ALLOW_AI_GATE_EDIT"]
    if p and p != "AI_DEVKIT":
        allow_env_vars.append(f"{p}_ALLOW_AI_GATE_EDIT")
    raw_allow_vars = cfg.gate_option("anti_cheat", "allow_edit_env_vars", [])
    if isinstance(raw_allow_vars, (list, tuple)):
        allow_env_vars.extend(str(v).strip() for v in raw_allow_vars if str(v).strip())
    allow_gate_edit = any(os.environ.get(var, "").strip() == "1" for var in allow_env_vars)

    bypass_markers = list(FORBIDDEN_BYPASS_MARKERS)
    if p and p != "AI_DEVKIT":
        prefixed_skip = f"{p}_SKIP_GATES=1"
        if prefixed_skip not in bypass_markers:
            bypass_markers.append(prefixed_skip)
    raw_extra = cfg.gate_option("anti_cheat", "extra_bypass_markers", [])
    if isinstance(raw_extra, (list, tuple)):
        for m in raw_extra:
            s = str(m).strip()
            if s and s not in bypass_markers:
                bypass_markers.append(s)

    protected_prefixes = tuple(p_item.strip("/") + "/" for p_item in (cfg.immutable_judge_paths or ("tools/gates/", "contracts/golden/")))

    # 1. AI branch immutable judge, CI workflow & config guard (strict shrink-only baselines/*.json remain allowed).
    if active_branch.startswith("ai/") and not allow_gate_edit:
        protected = [
            rel
            for rel in changed
            if _is_protected_ai_path(rel, protected_prefixes, baselines_prefix)
        ]
        if protected:
            failures.append(f"unauthorized gate/workflow/config edit on ai/* branch: {', '.join(protected[:6])}")

    # 2. Strict shrink-only baseline check vs base ref.
    for rel in changed:
        if not (rel.startswith(baselines_prefix) and rel.endswith(".json")):
            continue
        fp = cfg.repo_root / rel
        rc_old, old_raw = _git(cfg.repo_root, "show", f"{resolved_base}:{rel}")
        if rc_old != 0 or not fp.is_file():
            if active_branch.startswith("ai/") and not allow_gate_edit:
                failures.append(f"{rel}: ai/* branch may only shrink existing baseline JSON files")
            continue
        try:
            old_obj = json.loads(old_raw)
            new_obj = json.loads(fp.read_text(encoding="utf-8"))
        except Exception as exc:
            failures.append(f"unreadable baseline {rel}: {exc}")
            continue
        for v in compare_baseline_objects(old_obj, new_obj):
            failures.append(f"baseline inflation in {rel}: {v}")

    # 2b. Prevent `--ours` conflict resolution from reverting shrink-only improvements already on merged main.
    if merged_main:
        for rel in changed_vs_main:
            if not (rel.startswith(baselines_prefix) and rel.endswith(".json")):
                continue
            fp = cfg.repo_root / rel
            rc_main_old, main_old_raw = _git(cfg.repo_root, "show", f"{merged_main}:{rel}")
            if rc_main_old != 0 or not fp.is_file():
                continue
            try:
                main_obj = json.loads(main_old_raw)
                new_obj = json.loads(fp.read_text(encoding="utf-8"))
            except Exception as exc:
                failures.append(f"unreadable baseline {rel}: {exc}")
                continue
            for v in compare_baseline_objects(main_obj, new_obj):
                msg = f"baseline inflation in {rel} vs merged main: {v}"
                if msg not in failures:
                    failures.append(msg)

    # 3. Forbidden gate-bypass markers & CI dev-version bypass assignments in changed files.
    for rel in changed:
        if rel.endswith(("anti_cheat.py", "check_anti_cheat_guard.py")) or rel.startswith("tests/"):
            continue
        fp = cfg.repo_root / rel
        if not fp.is_file() or fp.stat().st_size > cfg.max_blob_bytes:
            continue
        if not rel.lower().endswith(SOURCE_SUFFIXES):
            continue
        txt = fp.read_text(encoding="utf-8", errors="ignore")
        active_markers = FORBIDDEN_BYPASS_MARKERS if rel in CONFIG_FILENAMES else bypass_markers
        for marker in active_markers:
            if marker in txt:
                failures.append(f"forbidden gate-bypass marker {marker!r} in {rel}")
        if _is_ci_workflow_file(rel) and CI_ALLOW_DEV_VERSION_RE.search(txt):
            failures.append(f"forbidden AI_DEVKIT_ALLOW_DEV_VERSION bypass in CI workflow {rel}")

    # 4. Test-integrity ratchet & optional diff-scoped line coverage threshold.
    req_integrity, min_diff_cov, cov_path_str = resolve_test_integrity_config(cfg)
    diff_spec = "HEAD" if resolved_base == "HEAD" else f"{resolved_base}...HEAD"
    run_integrity = (
        active_branch.startswith("ai/")
        and not allow_gate_edit
        and not bool(cfg.gate_option("anti_cheat", "disable_test_integrity", False))
    ) or req_integrity
    if run_integrity and changed:
        rc_d, diff_txt = _git(cfg.repo_root, "diff", "-U3", diff_spec)
        combined_diff = diff_txt if rc_d == 0 else ""
        if resolved_base != "HEAD":
            rc_wt, wt_diff = _git(cfg.repo_root, "diff", "-U3")
            if rc_wt == 0 and wt_diff.strip():
                combined_diff = (combined_diff + "\n" + wt_diff).strip()
        if combined_diff.strip():
            max_drop = int(cfg.gate_option("anti_cheat", "max_net_assertion_drop", 2) or 2)
            failures.extend(
                check_test_diff_integrity(
                    combined_diff,
                    non_test_deleted_lines=count_non_test_net_code_deletions(combined_diff),
                    max_net_assertion_drop=max_drop,
                )
            )
    if min_diff_cov > 0.0 and any(_is_measurable_source(rel) for rel in changed):
        if not cov_path_str:
            failures.append(f"diff coverage report path not configured for min_diff_coverage_pct={min_diff_cov:.1f}% (fail-closed)")
        else:
            cov_fp = Path(cov_path_str) if Path(cov_path_str).is_absolute() else (cfg.repo_root / cov_path_str)
            if not cov_fp.is_file():
                failures.append(f"coverage report missing for min_diff_coverage_pct={min_diff_cov:.1f}%: {cov_path_str} (fail-closed)")
            else:
                try:
                    cov_map = parse_coverage_report(cov_fp, cfg.repo_root)
                    rc_u0, u0_txt = _git(cfg.repo_root, "diff", "-U0", diff_spec)
                    added_map = extract_added_lines_by_file(u0_txt) if rc_u0 == 0 else {}
                    cov_ok, cov_msg, _ = evaluate_diff_coverage(added_map, cov_map, min_pct=min_diff_cov)
                    if not cov_ok:
                        failures.append(cov_msg)
                except Exception as exc:
                    failures.append(f"unreadable coverage report {cov_path_str}: {exc} (fail-closed)")

    if failures:
        return False, "; ".join(failures[:8])
    return True, "PASS: zero baseline inflation, gate tampering, or bypass markers"
