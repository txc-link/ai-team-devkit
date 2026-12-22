"""Safe linked-worktree garbage collector (`ai-devkit worktree-gc` / `radar gc-worktrees`).

Defaults to `--dry-run`. When `--apply` is specified, removes only clean worktrees whose branch
has been merged (via PR/MR or git ancestry) or deleted on remote (`[gone]`), while strictly
protecting the primary checkout, active/current worktree, dirty worktrees, in-progress git
operations, detached HEADs, locked/bare entries, default branches, and branches with OPEN PRs/MRs.
"""
from __future__ import annotations

from pathlib import Path
import subprocess
from typing import Any

from .config import DevKitConfig
from .radar import fetch_open_and_merged

_IN_PROGRESS_GIT_MARKERS = (
    "MERGE_HEAD",
    "REBASE_HEAD",
    "CHERRY_PICK_HEAD",
    "REVERT_HEAD",
    "rebase-merge",
    "rebase-apply",
)


def _git(repo_root: Path, *args: str) -> tuple[int, str, str]:
    proc = subprocess.run(
        ["git", "-C", str(repo_root), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return proc.returncode, proc.stdout, proc.stderr


def parse_worktree_porcelain(porcelain: str) -> list[dict[str, Any]]:
    """Parse `git worktree list --porcelain` into structured worktree records."""
    items: list[dict[str, Any]] = []
    cur: dict[str, Any] = {}

    def _flush() -> None:
        if cur:
            cur["index"] = len(items)
            items.append(cur)

    for raw_line in (porcelain or "").splitlines():
        line = raw_line.strip()
        if not line:
            _flush()
            cur = {}
            continue
        key, _, val = raw_line.partition(" ")
        if key == "worktree":
            cur = {
                "path": val.strip(),
                "head": "",
                "branch": "",
                "detached": False,
                "bare": False,
                "locked": False,
                "prunable": False,
                "prunable_reason": "",
            }
        elif not cur:
            continue
        elif key == "HEAD":
            cur["head"] = val.strip()
        elif key == "branch":
            cur["branch"] = val.strip().removeprefix("refs/heads/")
        elif key == "detached":
            cur["detached"] = True
        elif key == "bare":
            cur["bare"] = True
        elif key == "locked":
            cur["locked"] = True
        elif key == "prunable":
            cur["prunable"] = True
            cur["prunable_reason"] = val.strip()
    _flush()
    return items


def _resolve_default_base_ref(repo_root: Path, default_branch: str) -> str:
    candidates = (
        f"refs/remotes/origin/{default_branch}",
        f"origin/{default_branch}",
        f"refs/heads/{default_branch}",
        default_branch,
        "origin/main",
        "main",
    )
    seen: set[str] = set()
    for cand in candidates:
        if not cand or cand in seen:
            continue
        seen.add(cand)
        rc, _, _ = _git(repo_root, "cat-file", "-e", f"{cand}^{{commit}}")
        if rc == 0:
            return cand
    return ""


def _read_branch_upstreams(repo_root: Path) -> dict[str, dict[str, str]]:
    rc, out, _ = _git(
        repo_root,
        "for-each-ref",
        "--format=%(refname:short)%09%(upstream:short)%09%(upstream:track)",
        "refs/heads/",
    )
    if rc != 0:
        return {}
    upstreams: dict[str, dict[str, str]] = {}
    for line in out.splitlines():
        parts = line.split("\t")
        if not parts or not parts[0].strip():
            continue
        branch = parts[0].strip()
        upstreams[branch] = {
            "upstream": parts[1].strip() if len(parts) > 1 else "",
            "track": parts[2].strip() if len(parts) > 2 else "",
        }
    return upstreams


def _has_in_progress_git_op(wt_path: Path) -> bool:
    rc, out, _ = _git(wt_path, "rev-parse", "--git-dir")
    if rc != 0 or not out.strip():
        return False
    git_dir = Path(out.strip())
    if not git_dir.is_absolute():
        git_dir = (wt_path / git_dir).resolve()
    return any((git_dir / marker).exists() for marker in _IN_PROGRESS_GIT_MARKERS)


def inspect_worktrees_for_gc(
    repo_root: Path,
    default_branch: str = "main",
    *,
    current_cwd: Path | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], str]:
    """Inspect linked worktrees and separate stale/prunable entries for safe GC evaluation."""
    rc, out, _ = _git(repo_root, "worktree", "list", "--porcelain")
    if rc != 0:
        return [], [], ""
    base_ref = _resolve_default_base_ref(repo_root, default_branch)
    upstreams = _read_branch_upstreams(repo_root)
    repo_res = repo_root.resolve()
    cwd_res = (current_cwd or Path.cwd()).resolve()

    worktrees: list[dict[str, Any]] = []
    prunable_entries: list[dict[str, Any]] = []

    for wt in parse_worktree_porcelain(out):
        wt_path = Path(wt["path"])
        if wt["prunable"] or not wt_path.is_dir():
            prunable_entries.append(
                {
                    "path": wt["path"],
                    "branch": wt["branch"],
                    "reason": wt["prunable_reason"] or "missing_directory",
                }
            )
            continue

        wt_res = wt_path.resolve()
        branch = str(wt["branch"] or "")
        is_primary = (wt["index"] == 0) or (wt_path / ".git").is_dir()
        is_current = (
            repo_res == wt_res
            or repo_res.is_relative_to(wt_res)
            or cwd_res == wt_res
            or cwd_res.is_relative_to(wt_res)
        )
        rc_st, st_out, _ = _git(wt_path, "status", "--porcelain")
        status_ok = rc_st == 0
        dirty = len([ln for ln in st_out.splitlines() if ln.strip()]) if status_ok else -1
        in_progress_op = _has_in_progress_git_op(wt_path)

        merged_in_git = False
        if base_ref and wt["head"]:
            rc_anc, _, _ = _git(repo_root, "merge-base", "--is-ancestor", wt["head"], base_ref)
            merged_in_git = rc_anc == 0

        up_info = upstreams.get(branch, {})
        remote_gone = "[gone]" in str(up_info.get("track") or "").lower()
        remote_ref_sha = ""
        if branch:
            rc_rem, rem_out, _ = _git(
                repo_root, "rev-parse", "--verify", "--quiet", f"refs/remotes/origin/{branch}^{{commit}}"
            )
            if rc_rem == 0:
                remote_ref_sha = rem_out.strip()

        worktrees.append(
            {
                "path": str(wt_path),
                "head": str(wt["head"] or ""),
                "branch": branch,
                "detached": bool(wt["detached"]),
                "bare": bool(wt["bare"]),
                "locked": bool(wt["locked"]),
                "is_primary": is_primary,
                "is_current": is_current,
                "status_ok": status_ok,
                "dirty": dirty,
                "in_progress_op": in_progress_op,
                "merged_in_git": merged_in_git,
                "remote_gone": remote_gone,
                "remote_ref_sha": remote_ref_sha,
            }
        )
    return worktrees, prunable_entries, base_ref


def evaluate_worktree_gc(
    worktrees: list[dict[str, Any]],
    *,
    default_branch: str = "main",
    open_branches: set[str] | None = None,
    merged_branches: dict[str, dict[str, Any]] | None = None,
    open_pr_verified: bool = True,
) -> list[dict[str, Any]]:
    """Classify each inspected worktree as `candidate`, `protected`, or `kept`."""
    del open_pr_verified
    protected_branches = {"main", "master", default_branch}
    open_set = open_branches or set()
    merged_map = merged_branches or {}
    evaluated: list[dict[str, Any]] = []

    for wt in worktrees:
        branch = str(wt.get("branch") or "")
        if wt.get("is_primary"):
            dec = (False, "protected", "protected_primary")
        elif wt.get("is_current"):
            dec = (False, "protected", "protected_current_worktree")
        elif wt.get("bare"):
            dec = (False, "protected", "protected_bare")
        elif wt.get("locked"):
            dec = (False, "protected", "protected_locked")
        elif wt.get("detached") or not branch:
            dec = (False, "protected", "protected_detached_head")
        elif branch in protected_branches:
            dec = (False, "protected", "protected_default_branch")
        elif branch in open_set:
            dec = (False, "protected", "protected_open_pr")
        elif not wt.get("status_ok", True):
            dec = (False, "protected", "protected_status_error")
        elif int(wt.get("dirty") or 0) > 0:
            dec = (False, "protected", "protected_dirty")
        elif wt.get("in_progress_op"):
            dec = (False, "protected", "protected_git_operation")
        else:
            merged_obj = merged_map.get(branch)
            remote_sha = str(wt.get("remote_ref_sha") or "")
            merged_sha = str((merged_obj or {}).get("sha") or "") if isinstance(merged_obj, dict) else ""
            repushed_after_merge = bool(remote_sha and merged_sha and not remote_sha.startswith(merged_sha[:8]))
            merged_pr_eligible = bool(merged_obj) and not repushed_after_merge
            reasons: list[str] = []
            if merged_pr_eligible:
                reasons.append("merged_pr")
            if wt.get("merged_in_git") and not repushed_after_merge:
                reasons.append("merged_git")
            if wt.get("remote_gone") and not repushed_after_merge:
                reasons.append("remote_gone")
            if reasons:
                dec = (True, "candidate", "+".join(reasons))
            else:
                dec = (False, "kept", "kept_repushed_after_merge" if repushed_after_merge else "kept_active_unmerged")

        evaluated.append({**wt, "eligible": dec[0], "status": dec[1], "reason": dec[2]})
    return evaluated


def run_worktree_gc(
    cfg: DevKitConfig,
    *,
    apply: bool = False,
    forge: str = "auto",
    offline: bool = False,
    fetch: bool = False,
    delete_branches: bool = False,
    open_branches: set[str] | None = None,
    merged_branches: dict[str, dict[str, Any]] | None = None,
    current_cwd: Path | None = None,
) -> dict[str, Any]:
    """Run safe worktree GC (defaults to dry-run; `--apply` removes clean merged/gone worktrees & prunes)."""
    effective_apply = bool(apply)
    if fetch:
        _git(cfg.repo_root, "fetch", "--prune", "origin")

    forge_error = ""
    if open_branches is not None:
        eff_open = set(open_branches)
        eff_merged = dict(merged_branches or {})
        open_pr_verified = True
    elif offline or forge == "none":
        eff_open = set()
        eff_merged = {}
        open_pr_verified = False
    else:
        try:
            _, open_mrs, merged = fetch_open_and_merged(cfg, forge=forge)
            eff_open = {str(m.get("source_branch") or "") for m in open_mrs if m.get("source_branch")}
            eff_merged = merged
            open_pr_verified = True
        except Exception as exc:
            forge_error = str(exc)
            eff_open = set()
            eff_merged = {}
            open_pr_verified = False

    inspected, prunable_entries, base_ref = inspect_worktrees_for_gc(
        cfg.repo_root,
        cfg.default_branch,
        current_cwd=current_cwd,
    )
    evaluated = evaluate_worktree_gc(
        inspected,
        default_branch=cfg.default_branch,
        open_branches=eff_open,
        merged_branches=eff_merged,
        open_pr_verified=open_pr_verified,
    )

    if effective_apply and not offline and forge != "none" and not open_pr_verified:
        refusal_actions = [
            {
                "path": item["path"],
                "branch": item["branch"],
                "status": item["status"],
                "action": "refused_unverified_open_prs" if item["eligible"] else item["reason"],
                "reason": item["reason"],
            }
            for item in evaluated
        ]
        return {
            "ok": False,
            "dry_run": False,
            "apply": True,
            "base_ref": base_ref,
            "open_pr_verified": False,
            "forge_error": forge_error,
            "error": "refusing --apply because OPEN PR status could not be verified (pass --offline to bypass)",
            "removed_count": 0,
            "would_remove_count": sum(1 for i in evaluated if i["eligible"]),
            "protected_count": sum(1 for i in evaluated if i["status"] == "protected"),
            "kept_count": sum(1 for i in evaluated if i["status"] == "kept"),
            "prunable_entries": prunable_entries,
            "pruned": False,
            "actions": refusal_actions,
        }

    actions: list[dict[str, Any]] = []
    removed_count = 0
    would_remove_count = 0
    all_removals_ok = True

    for item in evaluated:
        if not item["eligible"]:
            actions.append(
                {
                    "path": item["path"],
                    "branch": item["branch"],
                    "status": item["status"],
                    "action": item["reason"],
                    "reason": item["reason"],
                }
            )
            continue
        if not effective_apply:
            would_remove_count += 1
            actions.append(
                {
                    "path": item["path"],
                    "branch": item["branch"],
                    "status": item["status"],
                    "action": "would_remove",
                    "reason": item["reason"],
                }
            )
            continue

        rc, _, err = _git(cfg.repo_root, "worktree", "remove", item["path"])
        if rc == 0:
            removed_count += 1
            branch_deleted = False
            if delete_branches and item["branch"]:
                rc_bd, _, _ = _git(cfg.repo_root, "branch", "-d", item["branch"])
                if rc_bd != 0 and ("merged_pr" in item["reason"] or "remote_gone" in item["reason"]):
                    rc_bd, _, _ = _git(cfg.repo_root, "branch", "-D", item["branch"])
                branch_deleted = rc_bd == 0
            actions.append(
                {
                    "path": item["path"],
                    "branch": item["branch"],
                    "status": "removed",
                    "action": "removed",
                    "reason": item["reason"],
                    "branch_deleted": branch_deleted,
                }
            )
        else:
            all_removals_ok = False
            actions.append(
                {
                    "path": item["path"],
                    "branch": item["branch"],
                    "status": "error",
                    "action": f"error:{err.strip()}",
                    "reason": item["reason"],
                }
            )

    pruned = False
    prune_error = ""
    if effective_apply:
        rc_p, _, err_p = _git(cfg.repo_root, "worktree", "prune")
        pruned = rc_p == 0
        if not pruned:
            prune_error = err_p.strip()

    out: dict[str, Any] = {
        "ok": all_removals_ok and (pruned if effective_apply else True),
        "dry_run": not effective_apply,
        "apply": effective_apply,
        "base_ref": base_ref,
        "open_pr_verified": open_pr_verified,
        "forge_error": forge_error,
        "removed_count": removed_count,
        "would_remove_count": would_remove_count,
        "protected_count": sum(1 for i in evaluated if i["status"] == "protected"),
        "kept_count": sum(1 for i in evaluated if i["status"] == "kept"),
        "prunable_entries": prunable_entries,
        "pruned": pruned,
        "actions": actions,
    }
    if prune_error:
        out["prune_error"] = prune_error
    return out


def render_worktree_gc_report(result: dict[str, Any]) -> str:
    """Format a concise human-readable summary of a worktree GC run."""
    mode = "APPLY" if result.get("apply") else "DRY-RUN"
    lines = [f"=== Worktree GC ({mode}) ==="]
    if result.get("error"):
        lines.append(f"[ERROR] {result['error']}")
    lines.append(
        f"base={result.get('base_ref') or '(none)'} "
        f"open_pr_verified={result.get('open_pr_verified')} "
        f"would_remove={result.get('would_remove_count', 0)} "
        f"removed={result.get('removed_count', 0)} "
        f"protected={result.get('protected_count', 0)} "
        f"kept={result.get('kept_count', 0)} "
        f"prunable={len(result.get('prunable_entries') or [])} "
        f"pruned={result.get('pruned')}"
    )
    for act in result.get("actions") or []:
        lines.append(f"  - [{act.get('action')}] {act.get('branch') or '(detached)'} @ {act.get('path')} ({act.get('reason')})")
    for pru in result.get("prunable_entries") or []:
        lines.append(f"  - [prunable:{pru.get('reason')}] {pru.get('branch') or '(detached)'} @ {pru.get('path')}")
    return "\n".join(lines)
