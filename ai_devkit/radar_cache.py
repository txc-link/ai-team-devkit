"""Shared 60s-TTL Flight Radar cache (<5ms non-blocking terminal banner) & server-side rebase helper."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any

from .config import DevKitConfig
from .forge.github import GitHubClient, normalize_pr

DEFAULT_TTL_SECONDS = 60
CACHE_FILENAME = ".ai-devkit-radar-cache.json"
DEFAULT_SKIP_BRANCHES = frozenset({"main", "master", "HEAD"})


def _run(cmd: list[str], cwd: Path | None = None, timeout: int = 15) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            cmd, cwd=str(cwd) if cwd else None, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=timeout,
        )
        return proc.returncode, proc.stdout, proc.stderr
    except Exception as exc:
        return 1, "", str(exc)


def resolve_git_common_dir(repo_root: Path) -> Path:
    rc, out, _ = _run(["git", "-C", str(repo_root), "rev-parse", "--git-common-dir"])
    raw = out.strip() if rc == 0 else ""
    if not raw:
        return repo_root / ".git"
    p = Path(raw)
    return p if p.is_absolute() else (repo_root / p).resolve()


def resolve_cache_path(repo_root: Path) -> Path:
    """Store shared cache inside git-common-dir so linked worktrees share it without polluting working trees."""
    return resolve_git_common_dir(repo_root) / CACHE_FILENAME


def _list_worktrees(repo_root: Path) -> list[dict[str, str]]:
    rc, out, _ = _run(["git", "-C", str(repo_root), "worktree", "list", "--porcelain"])
    if rc != 0:
        return []
    items: list[dict[str, str]] = []
    cur: dict[str, str] = {}
    for line in out.splitlines():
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
    if cur:
        items.append(cur)
    return items


def _glab_json(api_path: str, cwd: Path, *, method: str = "GET") -> Any:
    cmd = ["glab", "api"]
    if method != "GET":
        cmd.extend(["-X", method])
    cmd.append(api_path)
    rc, out, err = _run(cmd, cwd=cwd, timeout=20)
    if rc != 0:
        raise RuntimeError(f"glab api {method} {api_path} failed: {err.strip() or out.strip()}")
    return json.loads(out) if out.strip() else {}


def refresh_cache(cfg: DevKitConfig, *, forge: str = "auto") -> dict[str, Any]:
    """Fetch open/merged PRs or MRs + local worktrees and atomically update the shared radar cache."""
    repo_root = cfg.repo_root
    eff_forge = cfg.detect_forge(explicit="" if forge == "auto" else forge)
    if eff_forge == "github":
        api, repo, tok = cfg.resolve_github_auth()
        gh = GitHubClient(repo, tok, api_url=api)
        open_list = [normalize_pr(p) for p in gh.list_pull_requests(state="open", max_pages=2)]
        closed_raw = gh.list_pull_requests(state="closed", max_pages=1, sort="updated", direction="desc")
        merged_branches = {
            str(((m.get("head") or {}).get("ref")) or ""): int(m.get("number") or 0)
            for m in closed_raw
            if isinstance(m, dict) and m.get("merged_at") and ((m.get("head") or {}).get("ref"))
        }
        ref_id = repo
    else:
        _, project_id, _ = cfg.resolve_gitlab_auth()
        if not project_id:
            return {"updated_at": time.time(), "blocked_mrs": [], "ready_mrs": [], "merged_zombies": [], "worktree_count": 0}
        open_raw = _glab_json(f"projects/{project_id}/merge_requests?state=opened&per_page=100", cwd=repo_root)
        merged_raw = _glab_json(
            f"projects/{project_id}/merge_requests?state=merged&order_by=updated_at&sort=desc&per_page=100",
            cwd=repo_root,
        )
        open_list = [m for m in (open_raw if isinstance(open_raw, list) else []) if isinstance(m, dict)]
        merged_branches = {
            str(m.get("source_branch") or ""): int(m.get("iid") or 0)
            for m in (merged_raw if isinstance(merged_raw, list) else [])
            if isinstance(m, dict) and m.get("source_branch")
        }
        ref_id = project_id

    blocked_mrs: list[dict[str, Any]] = []
    ready_mrs: list[int] = []
    open_branches: set[str] = set()
    for item in open_list:
        br = str(item.get("source_branch") or "")
        if br:
            open_branches.add(br)
        pipe = item.get("head_pipeline") or {}
        p_st = str(pipe.get("status") or "")
        is_conflict = bool(item.get("has_conflicts") or item.get("detailed_merge_status") == "conflict")
        if is_conflict or p_st in ("failed", "canceled"):
            blocked_mrs.append({"iid": int(item["iid"]), "branch": br, "reason": "冲突" if is_conflict else f"CI {p_st}"})
        elif p_st == "success" and not (item.get("draft") or item.get("work_in_progress")):
            ready_mrs.append(int(item["iid"]))

    wts = _list_worktrees(repo_root)
    main_norm = str(repo_root.resolve()).replace("\\", "/").lower()
    merged_zombies: list[dict[str, Any]] = []
    for wt in wts:
        br = wt.get("branch") or ""
        wt_p = wt.get("path") or ""
        if not br or br in DEFAULT_SKIP_BRANCHES or br in open_branches:
            continue
        if wt_p and str(Path(wt_p).resolve()).replace("\\", "/").lower() == main_norm:
            continue
        if br in merged_branches:
            merged_zombies.append({"branch": br, "mr_iid": merged_branches[br], "path": wt_p})

    snapshot = {
        "updated_at": time.time(),
        "forge": eff_forge,
        "project_id": str(ref_id),
        "blocked_mrs": blocked_mrs,
        "ready_mrs": ready_mrs,
        "merged_zombies": merged_zombies,
        "worktree_count": len(wts),
    }
    cache_path = resolve_cache_path(repo_root)
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = cache_path.with_suffix(".tmp")
    tmp_path.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp_path.replace(cache_path)
    return snapshot


def format_red_alert_banner(snapshot: dict[str, Any], *, zombie_threshold: int = 5) -> str:
    """Return a concise 1-line non-blocking alert ONLY when conflicts/CI failures or >N zombies exist."""
    parts: list[str] = []
    sym = "#" if snapshot.get("forge") == "github" else "!"
    blocked = snapshot.get("blocked_mrs") or []
    if blocked:
        tags = ", ".join(f"{sym}{m['iid']}({m.get('reason', '阻塞')})" for m in blocked[:4])
        parts.append(f"🔴 {len(blocked)} 个冲突/红灯: {tags}")
    zombies = snapshot.get("merged_zombies") or []
    if len(zombies) > zombie_threshold:
        parts.append(f"🧹 {len(zombies)} 个已合入工作树待清理 (`ai-devkit radar gc --apply`)")
    if not parts:
        return ""
    return "[ai-devkit radar] " + " | ".join(parts) + " -> 运行 `ai-devkit radar status` 查看详情"


def _spawn_background_refresh(repo_root: Path) -> None:
    kwargs: dict[str, Any] = {"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL, "stdin": subprocess.DEVNULL}
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "DETACHED_PROCESS", 0)
    else:
        kwargs["start_new_session"] = True
    try:
        subprocess.Popen([sys.executable, "-m", "ai_devkit", "--repo", str(repo_root), "radar", "banner", "--refresh"], **kwargs)
    except Exception:
        pass


def read_fast_banner(
    repo_root: Path,
    *,
    ttl_seconds: int = DEFAULT_TTL_SECONDS,
    trigger_bg_refresh: bool = True,
) -> str:
    cache_path = resolve_cache_path(repo_root)
    snapshot: dict[str, Any] | None = None
    stale = True
    if cache_path.is_file():
        try:
            snapshot = json.loads(cache_path.read_text(encoding="utf-8"))
            stale = (time.time() - float(snapshot.get("updated_at") or 0.0)) > ttl_seconds
        except Exception:
            snapshot = None
            stale = True
    if stale and trigger_bg_refresh:
        _spawn_background_refresh(repo_root)
    return format_red_alert_banner(snapshot) if isinstance(snapshot, dict) else ""


def rebase_change_request(cfg: DevKitConfig, number: str | int, *, forge: str = "auto") -> dict[str, Any]:
    """Trigger server-side rebase (GitLab MR rebase or GitHub PR update-branch)."""
    iid = str(number).strip().lstrip("!#")
    eff_forge = cfg.detect_forge(explicit="" if forge == "auto" else forge)
    if eff_forge == "github":
        api, repo, tok = cfg.resolve_github_auth()
        gh = GitHubClient(repo, tok, api_url=api)
        resp = gh.update_pr_branch(iid)
        detail = gh.get_pull_request(iid)
        mstate = str(detail.get("mergeable_state") or "").lower()
        return {
            "pr_number": int(iid),
            "rebase_requested": resp,
            "has_conflicts": mstate == "dirty" or detail.get("mergeable") is False,
            "detailed_merge_status": mstate,
        }
    _, project_id, _ = cfg.resolve_gitlab_auth()
    resp = _glab_json(f"projects/{project_id}/merge_requests/{iid}/rebase", cwd=cfg.repo_root, method="PUT")
    detail = _glab_json(
        f"projects/{project_id}/merge_requests/{iid}?include_diverged_commits_count=true&with_merge_status_recheck=true",
        cwd=cfg.repo_root,
    )
    return {
        "mr_iid": int(iid),
        "rebase_requested": resp,
        "rebase_in_progress": bool(detail.get("rebase_in_progress")) if isinstance(detail, dict) else False,
        "has_conflicts": bool(detail.get("has_conflicts")) if isinstance(detail, dict) else False,
    }
