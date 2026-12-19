"""Local PR/MR & Multi-Worktree Flight Radar, batch enqueue, overlap detection & safe GC."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
from typing import Any

from .config import DevKitConfig
from .forge.github import GitHubClient, normalize_pr

DEFAULT_SKIP_BRANCHES = frozenset({"main", "master", "HEAD"})


def _run(cmd: list[str], cwd: Path | None = None) -> tuple[int, str, str]:
    proc = subprocess.run(cmd, cwd=str(cwd) if cwd else None, capture_output=True, text=True, encoding="utf-8", errors="replace")
    return proc.returncode, proc.stdout, proc.stderr


def _glab_json(api_path: str, cwd: Path, *, method: str = "GET", fields: list[str] | None = None) -> Any:
    cmd = ["glab", "api"]
    if method != "GET":
        cmd.extend(["-X", method])
    cmd.append(api_path)
    for field in fields or []:
        cmd.extend(["-f", field])
    rc, out, err = _run(cmd, cwd=cwd)
    if rc != 0:
        raise RuntimeError(f"glab api {method} {api_path} failed: {err.strip() or out.strip()}")
    return json.loads(out) if out.strip() else {}


def parse_worktree_list(porcelain: str) -> list[dict[str, str]]:
    items: list[dict[str, str]] = []
    cur: dict[str, str] = {}
    for line in (porcelain or "").splitlines():
        if not line.strip():
            if cur:
                items.append(cur)
                cur = {}
            continue
        k, _, v = line.partition(" ")
        if k == "worktree":
            cur["path"] = v.strip()
        elif k == "branch":
            cur["branch"] = v.strip().removeprefix("refs/heads/")
        elif k == "HEAD":
            cur["head"] = v.strip()
    if cur:
        items.append(cur)
    return items


def inspect_local_worktrees(repo_root: Path, default_branch: str = "main") -> list[dict[str, Any]]:
    rc, out, _ = _run(["git", "-C", str(repo_root), "worktree", "list", "--porcelain"])
    if rc != 0:
        return []
    main_norm = str(repo_root.resolve()).replace("\\", "/").lower()
    results: list[dict[str, Any]] = []
    for wt in parse_worktree_list(out):
        wt_path = Path(wt["path"])
        if not wt_path.is_dir():
            continue
        branch = wt.get("branch") or "HEAD"
        is_primary = str(wt_path.resolve()).replace("\\", "/").lower() == main_norm
        _, st_out, _ = _run(["git", "-C", str(wt_path), "status", "--porcelain"])
        dirty_files = [ln[3:].strip() for ln in st_out.splitlines() if len(ln) > 3]
        _, ab_out, _ = _run(["git", "-C", str(wt_path), "rev-list", "--left-right", "--count", f"origin/{default_branch}...HEAD"])
        behind, ahead = 0, 0
        parts = ab_out.strip().split()
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            behind, ahead = int(parts[0]), int(parts[1])
        _, diff_out, _ = _run(["git", "-C", str(wt_path), "diff", "--name-only", f"origin/{default_branch}...HEAD"])
        changed_files = sorted({*dirty_files, *(ln.strip() for ln in diff_out.splitlines() if ln.strip())})
        results.append(
            {
                "path": str(wt_path),
                "branch": branch,
                "head": wt.get("head", "")[:8],
                "is_primary": is_primary,
                "dirty": len(dirty_files),
                "ahead": ahead,
                "behind": behind,
                "changed_files": changed_files,
            }
        )
    return results


def classify_radar_sections(
    open_mrs: list[dict[str, Any]],
    merged_by_branch: dict[str, dict[str, Any]],
    worktrees: list[dict[str, Any]],
    *,
    default_branch: str = "main",
) -> dict[str, list[dict[str, Any]]]:
    """Partition open PRs/MRs & local worktrees into 4 clear action sections."""
    blocked: list[dict[str, Any]] = []
    ready_not_merged: list[dict[str, Any]] = []
    in_progress_mrs: list[dict[str, Any]] = []
    open_branches = {str(m.get("source_branch") or "") for m in open_mrs}

    for mr in open_mrs:
        pipe = mr.get("head_pipeline") or {}
        p_st = str(pipe.get("status") or "")
        is_conflict = bool(mr.get("has_conflicts") or mr.get("detailed_merge_status") == "conflict")
        if is_conflict or p_st in ("failed", "canceled"):
            blocked.append({**mr, "_reason": "冲突需变基" if is_conflict else f"CI {p_st}"})
        elif p_st == "success" and not (mr.get("draft") or mr.get("work_in_progress")):
            ready_not_merged.append(mr)
        else:
            in_progress_mrs.append(mr)

    local_wip: list[dict[str, Any]] = []
    gc_candidates: list[dict[str, Any]] = []
    for wt in worktrees:
        br = str(wt.get("branch") or "")
        if br in DEFAULT_SKIP_BRANCHES or br == default_branch or br in open_branches:
            continue
        if br in merged_by_branch and not wt.get("is_primary"):
            gc_candidates.append({**wt, "_merged_mr": merged_by_branch[br]})
        elif wt.get("ahead", 0) > 0 or wt.get("dirty", 0) > 0:
            local_wip.append(wt)

    return {
        "blocked": blocked,
        "ready_not_merged": ready_not_merged,
        "in_progress": in_progress_mrs,
        "local_wip": local_wip,
        "gc_candidates": gc_candidates,
    }


def detect_file_overlaps(sources: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return files modified concurrently by 2+ active branches/PRs/MRs."""
    by_file: dict[str, list[str]] = {}
    for src in sources:
        label = str(src.get("label") or "")
        for rel in set(src.get("files") or []):
            if rel:
                by_file.setdefault(rel, []).append(label)
    return [
        {"file": rel, "owners": sorted(set(owners))}
        for rel, owners in sorted(by_file.items())
        if len(set(owners)) >= 2
    ]


def fetch_open_and_merged(cfg: DevKitConfig, *, forge: str = "auto") -> tuple[str, list[dict[str, Any]], dict[str, dict[str, Any]]]:
    eff_forge = cfg.detect_forge(explicit="" if forge == "auto" else forge)
    if eff_forge == "github":
        api, repo, tok = cfg.resolve_github_auth()
        gh = GitHubClient(repo, tok, api_url=api)
        open_list = [normalize_pr(p) for p in gh.list_pull_requests(state="open", max_pages=2)]
        closed_raw = gh.list_pull_requests(state="closed", max_pages=1, sort="updated", direction="desc")
        merged = {
            str(((m.get("head") or {}).get("ref")) or ""): normalize_pr(m)
            for m in closed_raw
            if isinstance(m, dict) and m.get("merged_at") and ((m.get("head") or {}).get("ref"))
        }
        return "github", open_list, merged

    _, proj, _ = cfg.resolve_gitlab_auth()
    open_raw = _glab_json(f"projects/{proj}/merge_requests?state=opened&per_page=100", cwd=cfg.repo_root)
    merged_raw = _glab_json(f"projects/{proj}/merge_requests?state=merged&order_by=updated_at&sort=desc&per_page=100", cwd=cfg.repo_root)
    open_list = [m for m in (open_raw if isinstance(open_raw, list) else []) if isinstance(m, dict)]
    merged = {
        str(m.get("source_branch") or ""): m
        for m in (merged_raw if isinstance(merged_raw, list) else [])
        if isinstance(m, dict) and m.get("source_branch")
    }
    return "gitlab", open_list, merged


def render_radar_report(forge: str, sections: dict[str, list[dict[str, Any]]]) -> str:
    sym = "#" if forge == "github" else "!"
    lines = [f"=== Flight Radar ({forge}) ==="]
    lines.append(f"\n[1] 冲突/红灯阻塞 ({len(sections['blocked'])})")
    for m in sections["blocked"]:
        lines.append(f"  - {sym}{m['iid']} [{m.get('_reason')}] {m.get('source_branch')} — {m.get('title', '')[:60]}")
    lines.append(f"\n[2] 绿灯待入队 ({len(sections['ready_not_merged'])})")
    for m in sections["ready_not_merged"]:
        lines.append(f"  - {sym}{m['iid']} {m.get('source_branch')} — {m.get('title', '')[:60]}")
    lines.append(f"\n[3] 本地未开 PR/MR ({len(sections['local_wip'])})")
    for wt in sections["local_wip"]:
        lines.append(f"  - {wt['branch']} (ahead={wt['ahead']}, dirty={wt['dirty']}) @ {wt['path']}")
    lines.append(f"\n[4] 已合入可清理 Worktree ({len(sections['gc_candidates'])})")
    for wt in sections["gc_candidates"]:
        status = "clean" if wt["dirty"] == 0 else f"DIRTY({wt['dirty']})"
        lines.append(f"  - {wt['branch']} [{status}] (merged as {sym}{wt['_merged_mr'].get('iid')}) @ {wt['path']}")
    return "\n".join(lines)


def batch_enqueue(
    cfg: DevKitConfig,
    numbers: list[str],
    *,
    forge: str = "auto",
    approve_tier3: bool = False,
) -> list[dict[str, Any]]:
    eff_forge = cfg.detect_forge(explicit="" if forge == "auto" else forge)
    results: list[dict[str, Any]] = []
    if eff_forge == "github":
        api, repo, tok = cfg.resolve_github_auth()
        gh = GitHubClient(repo, tok, api_url=api)
        for raw in numbers:
            num = raw.strip().lstrip("#!")
            gh.add_pr_reaction(num, "+1")
            if approve_tier3:
                gh.set_pr_labels(num, add="tier3:approved")
            results.append({"pr": int(num), "enqueued": True, "tier3_approved": approve_tier3})
        return results

    _, proj, _ = cfg.resolve_gitlab_auth()
    for raw in numbers:
        iid = raw.strip().lstrip("!#")
        _glab_json(f"projects/{proj}/merge_requests/{iid}/award_emoji", cwd=cfg.repo_root, method="POST", fields=["name=thumbsup"])
        if approve_tier3:
            detail = _glab_json(f"projects/{proj}/merge_requests/{iid}", cwd=cfg.repo_root)
            labels = list(detail.get("labels") or [])
            if "tier3:approved" not in {x.lower() for x in labels}:
                labels.append("tier3:approved")
                _glab_json(f"projects/{proj}/merge_requests/{iid}", cwd=cfg.repo_root, method="PUT", fields=[f"labels={','.join(labels)}"])
        results.append({"mr": int(iid), "enqueued": True, "tier3_approved": approve_tier3})
    return results


def gc_merged_worktrees(
    cfg: DevKitConfig,
    sections: dict[str, list[dict[str, Any]]],
    *,
    apply: bool = False,
) -> list[dict[str, Any]]:
    actions: list[dict[str, Any]] = []
    for wt in sections["gc_candidates"]:
        if wt["dirty"] > 0:
            actions.append({"path": wt["path"], "branch": wt["branch"], "action": "skipped_dirty"})
            continue
        if not apply:
            actions.append({"path": wt["path"], "branch": wt["branch"], "action": "would_remove"})
            continue
        rc, _, err = _run(["git", "-C", str(cfg.repo_root), "worktree", "remove", wt["path"]])
        actions.append({"path": wt["path"], "branch": wt["branch"], "action": "removed" if rc == 0 else f"error:{err.strip()}"})
    return actions
