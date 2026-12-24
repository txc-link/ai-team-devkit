"""Mode A/B automatic task router, Multica cloud sandbox dispatcher & T3 Code WIP mirror.

Decoupled, multi-project-safe implementation:
  1. Deterministic Mode A (local T3 Code / Claude / Codex / Cursor) vs Mode B (Multica cloud sandbox) router.
  2. Fail-closed Git origin slug verification to prevent cross-project board contamination.
  3. 3-Minute Agent-Ready task contract formatter & Multica issue creation/status inspection.
  4. Local active Git worktree (including T3 Code `.t3/worktrees/*`) -> Multica `in_progress` WIP mirroring
     with idempotent Git `post-checkout` / `post-commit` hook installation and zero sandbox takeover.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import posixpath
import re
import stat
import subprocess
import sys
from typing import Any, Mapping, Sequence
import urllib.error
import urllib.request

from .config import DevKitConfig
from .t3_context import (
    T3_CONTEXT_MARKER_PREFIX,
    T3_CONTEXT_URI_PREFIXES,
    format_t3_context_anchor,
    merge_t3_context_anchors,
    parse_t3_context_anchor,
    upsert_t3_context_anchor,
    validate_t3_context,
    validate_t3_context_uri,
)

BRANCH_MARKER_PREFIX = "gitlab-branch-mirror"
GH_BRANCH_MARKER_PREFIX = "github-branch-mirror"
MR_MARKER_PREFIX = "gitlab-mr-mirror"
GH_PR_MARKER_PREFIX = "github-pr-mirror"
LOCAL_WORKTREE_MARKER = "<!-- source:local-worktree -->"
DEFAULT_SKIP_BRANCHES = frozenset({"main", "master", "dev", "develop", "HEAD"})
HOOK_BLOCK_START = "# >>> ai-devkit-multica-wip-hook >>>"
HOOK_BLOCK_END = "# <<< ai-devkit-multica-wip-hook <<<"


def branch_marker(branch: str, project_id: str) -> str:
    pid = project_id or "repo"
    return f"<!-- {BRANCH_MARKER_PREFIX}:{pid}:{branch} -->"


def github_branch_marker(branch: str, repo_slug: str) -> str:
    repo = repo_slug or "repo"
    return f"<!-- {GH_BRANCH_MARKER_PREFIX}:{repo}:{branch} -->"


def normalize_repo_slug(remote_url: str) -> str:
    """Extract canonical `owner/repo` slug from SSH or HTTP(S) git remote URL."""
    url = (remote_url or "").strip().rstrip("/")
    if url.endswith(".git"):
        url = url[:-4]
    m = re.search(r"[:/]([^/:]+/[^/:]+)$", url)
    return m.group(1).lower() if m else ""


def verify_repo_project_identity(
    cfg: DevKitConfig,
    *,
    remote_url_override: str = "",
) -> tuple[bool, str]:
    """Fail-closed guard ensuring dispatch never mixes another Git project into this workspace."""
    allowed = {
        s.strip().lower()
        for s in (cfg.project_slug, cfg.github_repo, *cfg.allowed_slugs)
        if s and s.strip()
    }
    if not allowed:
        return True, "(slug-unrestricted)"
    remote_url = remote_url_override.strip()
    if not remote_url:
        proc = subprocess.run(
            ["git", "-C", str(cfg.repo_root), "remote", "get-url", "origin"],
            capture_output=True,
            text=True,
        )
        if proc.returncode != 0:
            return False, f"Cannot determine git origin remote in {cfg.repo_root}: {proc.stderr.strip()}"
        remote_url = proc.stdout.strip()
    slug = normalize_repo_slug(remote_url)
    if slug not in allowed:
        return (
            False,
            f"Project isolation violation: current repo remote '{slug or remote_url}' "
            f"does not match allowed {sorted(allowed)}. Refusing cross-project dispatch.",
        )
    return True, slug


def classify_execution_mode(
    cfg: DevKitConfig,
    *,
    title: str,
    tier: str = "Tier-2",
    scope: str = "",
    estimated_files: int = 2,
    estimated_lines: int = 80,
    background_requested: bool = False,
    batch_side_task: bool = False,
    touches_high_coupling: bool = False,
    multica_configured: bool = True,
) -> dict[str, Any]:
    """Deterministically route between Mode A (local autopilot) and Mode B (Multica cloud sandbox)."""
    combined = f"{title} {scope}".lower()
    tier3_needles = (*cfg.tier3_patterns, *cfg.tier3_text_keywords)
    if tier.upper() == "TIER-3" or any(k.lower() in combined for k in tier3_needles):
        return {
            "mode": "mode_a",
            "reason": "Tier-3 单向门变更需本地人工协同评审并附回滚预案",
            "tier": "Tier-3",
        }
    if touches_high_coupling:
        return {
            "mode": "mode_a",
            "reason": "涉及高耦合核心模块，须与工程师同步执行",
            "tier": tier,
        }
    if estimated_files > cfg.max_ai_business_files or estimated_lines > cfg.max_ai_net_lines:
        return {
            "mode": "mode_a",
            "reason": (
                f"超出异步沙盒 Diff 上限（{estimated_files} 文件 / {estimated_lines} 行，"
                f"上限 <= {cfg.max_ai_business_files} 文件 / <= {cfg.max_ai_net_lines} 行）"
            ),
            "tier": tier,
        }
    wants_async = background_requested or batch_side_task
    if wants_async and not multica_configured:
        return {
            "mode": "mode_a",
            "reason": "符合 Mode B 条件，但未配置 MULTICA_TOKEN，自动回退为 Mode A 本地执行",
            "tier": tier,
        }
    if wants_async:
        reasons = ["有界 Tier-1/Tier-2 单模块任务"]
        if batch_side_task:
            reasons.append("多任务并行旁路子任务")
        if background_requested:
            reasons.append("显式请求异步后台执行")
        return {"mode": "mode_b", "reason": "；".join(reasons), "tier": tier}
    return {
        "mode": "mode_a",
        "reason": "单次即时交互任务默认走 Mode A 本地零手动步骤闭环",
        "tier": tier,
    }


def format_agent_ready_description(
    cfg: DevKitConfig,
    *,
    scope: str,
    io_contract: str,
    assertions: list[str],
    tier: str,
    blueprint: str = "bugfix",
    forbid: str = "tools/gates/, tools/gates/baselines/, migrations/",
    allowed_paths: Sequence[str] = (),
    depends_on: Sequence[str] = (),
    spec_id: str = "",
    skill_fingerprint: str = "",
) -> str:
    extra_asserts = [a.strip() for a in assertions if a.strip()]
    assert_lines = [
        "- [ ] `ai-devkit gates --format agent` 全绿",
    ] + [f"- [ ] `{a}`" for a in extra_asserts]
    tier_norm = tier if tier in ("Tier-1", "Tier-2", "Tier-3") else "Tier-2"
    body = "\n".join(
        [
            "# 3-Minute Agent-Ready 任务契约",
            "",
            "## 1. 模块边界（Single-Module Scope）",
            f"- **允许修改目录 / 文件**：`{scope or '按 AGENTS.md 锁定单模块范围'}`",
            f"- **严禁触碰目录 / 文件**：`{forbid}`",
            f"- **目标 Diff 预算**：净业务代码 `<= {cfg.max_ai_net_lines}` 行、`<= {cfg.max_ai_business_files}` 个文件",
            "",
            "## 2. I/O 与行为契约（I/O Contract）",
            f"- **期望行为与不变量**：{io_contract or '严格遵守对应目录 AGENTS.md 契约与机械门禁'}",
            f"- **执行蓝图**：按 `{cfg.skills_authority_dir}/ai-autopilot/SKILL.md` 与 `ai-devkit blueprint {blueprint}` 执行（最多 {cfg.max_repair_rounds} 轮自修封顶，交付 MR，禁止自动合并）",
            "",
            "## 3. 机器可验断言（Machine-Verifiable Assertions）",
            *assert_lines,
            "",
            "## 4. 风险分级（Risk Tier）",
            f"- [x] `{tier_norm}`",
        ]
    )
    if allowed_paths or depends_on or spec_id or skill_fingerprint:
        from .orchestration.planner import format_devkit_contract_marker
        marker = format_devkit_contract_marker(allowed_paths=allowed_paths, depends_on=depends_on, spec_id=spec_id, skill_fingerprint=skill_fingerprint)
        return f"{body}\n\n{marker}" if marker else body
    return body


def multica_request(
    base_url: str,
    token: str,
    workspace_id: str,
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
    timeout: int = 15,
) -> Any:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {
        "Authorization": f"Bearer {token}",
        "X-Workspace-ID": workspace_id,
        "Content-Type": "application/json",
    }
    req = urllib.request.Request(f"{base_url.rstrip('/')}{path}", data=data, method=method, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8")
        return json.loads(raw) if raw.strip() else {}


def find_sandbox_agent_id(base_url: str, token: str, workspace_id: str, agent_name: str) -> str | None:
    res = multica_request(base_url, token, workspace_id, "GET", "/api/agents")
    agents = res.get("agents", res) if isinstance(res, dict) else res
    if not isinstance(agents, list):
        return None
    for a in agents:
        if isinstance(a, dict) and str(a.get("name") or "").lower() == agent_name.lower():
            return str(a.get("id") or "")
    for a in agents:
        if isinstance(a, dict) and "sandbox" in str(a.get("name") or "").lower():
            return str(a.get("id") or "")
    return None


def _norm_rel(raw: str) -> str:
    s = str(raw or "").strip().replace("\\", "/")
    if not s or s.startswith(("/", "~")) or (len(s) > 1 and s[1] == ":"):
        return ""
    norm = posixpath.normpath(s)
    return "" if norm in (".", "..") or norm.startswith("../") else norm.strip("/")


def validate_multica_projects(projects: Any) -> list[dict[str, str]]:
    """Fail-closed validator for declarative `multica.projects` shared by sync and routing."""
    errs: list[dict[str, str]] = []
    _fail = lambda c, d: errs.append({"check": c, "status": "FAIL", "detail": f"{d} (fail-closed)"})
    if not isinstance(projects, list) or any(isinstance(x, dict) and "_invalid_root" in x for x in projects):
        _fail("sync_multica_projects", "multica.projects must be a list of mappings")
        return errs
    seen_names: dict[str, str] = {}
    seen_ids: dict[str, str] = {}
    defaults: list[str] = []
    for idx, item in enumerate(projects):
        if not isinstance(item, dict) or "_invalid" in item:
            _fail(f"sync_multica_project:#{idx}", "project entry must be a mapping")
            continue
        raw_name = item.get("name")
        if not isinstance(raw_name, str) or not raw_name.strip():
            _fail(f"sync_multica_project:#{idx}", "name must be a non-empty string")
            continue
        name, low = raw_name.strip(), raw_name.strip().lower()
        chk = f"sync_multica_project:{name}"
        if low in seen_names:
            _fail(chk, f"duplicate project name {name!r} conflicts with {seen_names[low]!r}")
            continue
        seen_names[low] = name
        if "id" in item:
            rid = item.get("id")
            if not isinstance(rid, str) or not rid.strip():
                _fail(chk, "id must be a non-empty string")
            elif rid.strip() in seen_ids:
                _fail(chk, f"duplicate project id {rid.strip()!r} conflicts with {seen_ids[rid.strip()]!r}")
            else:
                seen_ids[rid.strip()] = name
        if not isinstance(item.get("description", ""), str):
            _fail(chk, "description must be a string")
        for fld in ("match_labels", "match_path_prefixes"):
            val = item.get(fld)
            if not isinstance(val, list) or not all(isinstance(x, str) and x.strip() for x in val):
                _fail(chk, f"{fld} must be a list of non-empty strings")
            elif fld == "match_path_prefixes" and any(not _norm_rel(x) for x in val):
                _fail(chk, "match_path_prefixes cannot contain traversal or root paths")
        if not isinstance(item.get("default"), bool):
            _fail(chk, "default must be a boolean")
        elif item["default"]:
            defaults.append(name)
    if len(defaults) > 1:
        _fail("sync_multica_projects", f"multiple default projects declared: {', '.join(defaults)}")
    return errs


def match_multica_project(
    cfg: DevKitConfig, *, labels: Sequence[Any] = (), paths: Sequence[str] = (), allow_default: bool = True
) -> dict[str, Any] | None:
    """Select declared `multica.projects` entry by label match > longest path prefix > default (fail-closed)."""
    projects = getattr(cfg, "multica_projects", None)
    if not projects or validate_multica_projects(projects):
        return None
    lset = {nm.strip().lower() for lb in labels for nm in (lb.get("name") if isinstance(lb, Mapping) else lb,) if isinstance(nm, str) and nm.strip()}
    if lset:
        hit = next((p for p in projects if {x.strip().lower() for x in p["match_labels"]} & lset), None)
        if hit is not None:
            return hit
    norm_paths = [_norm_rel(fp) for fp in paths if _norm_rel(fp)]
    best: tuple[int, dict[str, Any] | None] = (-1, None)
    for proj in projects:
        for rp in proj["match_path_prefixes"]:
            pref = _norm_rel(rp)
            if pref and len(pref) > best[0] and any(p == pref or p.startswith(pref + "/") for p in norm_paths):
                best = (len(pref), proj)
    if best[1] is not None:
        return best[1]
    return next((p for p in projects if p["default"] is True), None) if allow_default else None


def resolve_multica_project_id(
    cfg: DevKitConfig, *, labels: Sequence[Any] = (), paths: Sequence[str] = (),
    projects: Sequence[Mapping[str, Any]] | Mapping[str, str] | None = None,
    project_name: str = "", allow_default: bool = True, env: Mapping[str, str] | None = None,
) -> str | None:
    """Resolve matching Multica project ID (inline `id` > mapping/list/live `/api/projects`, fail-closed)."""
    cfg_projects = getattr(cfg, "multica_projects", None)
    if cfg_projects and validate_multica_projects(cfg_projects):
        return None
    explicit = project_name.strip()
    matched = next((p for p in (cfg_projects or ()) if p["name"].strip().lower() == explicit.lower()), None) if explicit else match_multica_project(cfg, labels=labels, paths=paths, allow_default=allow_default)
    target = explicit or (matched["name"].strip() if matched else "")
    inline_id = str(matched.get("id") or "").strip() if isinstance(matched, dict) else ""
    if not target or inline_id:
        return inline_id or None
    tkey = target.lower()
    if isinstance(projects, Mapping):
        return next((str(v or "").strip() or None for k, v in projects.items() if str(k).strip().lower() == tkey), None)
    if projects is None:
        url, ws_id, token = cfg.resolve_multica_auth(env)
        if not (url and ws_id and token):
            return None
        try:
            raw = multica_request(url, token, ws_id, "GET", "/api/projects")
            projects = raw.get("projects", []) if isinstance(raw, dict) else raw
        except (urllib.error.HTTPError, urllib.error.URLError, OSError, ValueError, TypeError):
            return None
    hits = [str(p.get("id") or "").strip() for p in projects if isinstance(p, Mapping) and str(p.get("title") or p.get("name") or "").strip().lower() == tkey] if isinstance(projects, (list, tuple)) else []
    return hits[0] if len(hits) == 1 and hits[0] else None


def _collect_worktree_changed_paths(wt_path: Path, default_branch: str) -> list[str]:
    paths = [ln.strip() for ln in _git_out(wt_path, "diff", "--name-only", f"origin/{default_branch}...HEAD").splitlines() if ln.strip()]
    paths.extend(ln[3:].strip().split(" -> ", 1)[-1].strip() for ln in _git_out(wt_path, "status", "--porcelain").splitlines() if len(ln) >= 4)
    return list(dict.fromkeys(p for p in paths if p))


def list_git_worktrees(repo_root: Path) -> list[dict[str, str]]:
    proc = subprocess.run(
        ["git", "-C", str(repo_root), "worktree", "list", "--porcelain"],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        return []
    items: list[dict[str, str]] = []
    cur: dict[str, str] = {}
    for line in proc.stdout.splitlines():
        if not line.strip():
            if cur:
                items.append(cur)
                cur = {}
            continue
        if line.startswith("worktree "):
            if cur:
                items.append(cur)
                cur = {}
            cur["path"] = line[len("worktree ") :].strip()
        elif line.startswith("HEAD "):
            cur["head"] = line[len("HEAD ") :].strip()
        elif line.startswith("branch "):
            cur["branch"] = line[len("branch ") :].strip().removeprefix("refs/heads/")
        elif line == "detached":
            cur["detached"] = "true"
    if cur:
        items.append(cur)
    return items


def build_local_wip_card_payload(
    cfg: DevKitConfig,
    *,
    branch: str,
    worktree_name: str,
    head_sha: str,
    subject: str,
    ahead: int,
    dirty: int,
    harness: str = "t3-code",
    t3_context: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build unassigned `in_progress` WIP card payload compatible with CI in-place MR promotion."""
    clean_subj = " ".join((subject or "").split())
    if ahead > 0 and clean_subj:
        title = f"[WIP] {branch} — {clean_subj}"
    elif dirty > 0:
        title = f"[WIP] {branch} — 本地开发中（{dirty} 个待提交改动）"
    else:
        title = f"[WIP] {branch}"
    title = title[:160]
    markers: list[str] = []
    if cfg.gitlab_project_id or (cfg.forge_provider != "github" and not cfg.github_repo):
        markers.append(branch_marker(branch, cfg.gitlab_project_id))
    if cfg.github_repo or cfg.forge_provider in ("github", "dual"):
        markers.append(github_branch_marker(branch, cfg.github_repo or cfg.project_slug))
    if not markers:
        markers.append(branch_marker(branch, cfg.gitlab_project_id))
    desc = "\n".join(
        [
            *markers,
            LOCAL_WORKTREE_MARKER,
            f"**本地活跃开发工作树（`{harness}`）**：`{branch}` *（未指派云端沙盒；创建 PR/MR 后自动原地升格）*",
            f"- **工作树**：`{worktree_name}` | **当前提交**：`{head_sha[:8]}`",
            f"- **开发进度**：领先 `origin/{cfg.default_branch}` `+{ahead}` 个提交，本地未提交改动 `{dirty}` 个文件",
            f"- **最近提交**：{clean_subj if ahead > 0 else '（尚无本地提交，正在编辑中）'}",
        ]
    )
    if t3_context:
        desc = upsert_t3_context_anchor(desc, t3_context)
    return {"title": title, "description": desc, "status": "in_progress", "priority": "medium"}


def fetch_all_issues(
    base_url: str,
    token: str,
    workspace_id: str,
    *,
    page_size: int = 200,
    max_items: int = 5000,
) -> list[dict[str, Any]]:
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    offset = 0
    lim = max(1, int(page_size))
    cap = max(lim, int(max_items))
    while offset < cap:
        res = multica_request(base_url, token, workspace_id, "GET", f"/api/issues?limit={lim}&offset={offset}")
        batch = res.get("issues", res) if isinstance(res, dict) else res
        if not isinstance(batch, list) or not batch:
            break
        added = 0
        for it in batch:
            if not isinstance(it, dict):
                continue
            iid = str(it.get("id") or "")
            if iid not in seen:
                seen.add(iid)
                out.append(it)
                added += 1
        offset += len(batch)
        if added == 0 or len(out) >= cap:
            break
        if isinstance(res, dict):
            total = res.get("total")
            if isinstance(total, int) and not isinstance(total, bool) and len(out) >= total:
                break
    return out


def find_existing_branch_card(
    issues: list[dict[str, Any]],
    branch: str,
    *,
    project_id: str,
    github_repo: str = "",
) -> tuple[dict[str, Any] | None, bool]:
    pid = project_id or "repo"
    bms = [branch_marker(branch, pid)]
    if github_repo:
        bms.append(github_branch_marker(branch, github_repo))
    mr_res = [re.compile(rf"<!--\s*{re.escape(MR_MARKER_PREFIX)}:{re.escape(pid)}:\d+\s*-->")]
    if github_repo:
        mr_res.append(re.compile(rf"<!--\s*{re.escape(GH_PR_MARKER_PREFIX)}:{re.escape(github_repo)}:\d+\s*-->"))
    else:
        mr_res.append(re.compile(rf"<!--\s*{re.escape(GH_PR_MARKER_PREFIX)}:[^:]+:\d+\s*-->"))
    br_lines = (f"- **Branch**: `{branch}` ->", f"- **分支**：`{branch}` ->")
    for it in issues:
        desc = str(it.get("description") or "")
        if any(bm in desc for bm in bms):
            return it, any(rx.search(desc) for rx in mr_res)
    for it in issues:
        desc = str(it.get("description") or "")
        if any(bl in desc for bl in br_lines) and str(it.get("status") or "") not in ("done", "cancelled"):
            return it, any(rx.search(desc) for rx in mr_res)
    return None, False


def _git_out(cwd: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True)
    return proc.stdout.strip() if proc.returncode == 0 else ""


def detect_worktree_harness(wt_path: Path, env: Mapping[str, str] | None = None) -> str:
    """Detect which AI engineering harness owns a local worktree path."""
    norm = str(wt_path).replace("\\", "/").lower()
    src = env if env is not None else os.environ
    for hint, name in (
        (".t3/", "t3-code"),
        ("codex", "codex"),
        ("antigravity", "antigravity"),
        ("orca", "orca"),
        (".cursor/", "cursor"),
        (".claude/", "claude"),
    ):
        if hint in norm:
            return name
    if src.get("T3_THREAD_ID") or src.get("T3_CODE_HOME"):
        return "t3-code"
    if src.get("CODEX_SANDBOX") or src.get("CODEX_THREAD_ID"):
        return "codex"
    return "local-git"


def inspect_worktree_state(wt_path: Path, branch: str, default_branch: str = "main") -> dict[str, Any]:
    base_ref = f"origin/{default_branch}"
    head_sha = _git_out(wt_path, "rev-parse", "--short=8", "HEAD") or "unknown"
    ahead_raw = _git_out(wt_path, "rev-list", "--count", f"{base_ref}..HEAD")
    ahead = int(ahead_raw) if ahead_raw.isdigit() else 0
    subject = _git_out(wt_path, "log", "--no-merges", "-1", "--format=%s", f"{base_ref}..HEAD") if ahead > 0 else ""
    if not subject and ahead > 0:
        subject = _git_out(wt_path, "log", "-1", "--format=%s")
    dirty_lines = [ln for ln in _git_out(wt_path, "status", "--porcelain").splitlines() if ln.strip()]
    harness = detect_worktree_harness(wt_path)
    return {
        "branch": branch,
        "worktree_name": wt_path.name,
        "head_sha": head_sha,
        "subject": subject,
        "ahead": ahead,
        "dirty": len(dirty_lines),
        "harness": harness,
    }


def upsert_branch_wip(
    cfg: DevKitConfig,
    *,
    branch: str,
    wt_path: Path,
    dry_run: bool = False,
    allow_foreign_repo: bool = False,
    thread_id: str = "",
    context_uri: str = "",
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    if not branch or branch in DEFAULT_SKIP_BRANCHES:
        return {"skipped": True, "reason": f"protected or detached branch '{branch}'"}
    if not dry_run and not allow_foreign_repo:
        ok, detail = verify_repo_project_identity(cfg)
        if not ok:
            return {"ok": False, "error": detail}
    src = env if env is not None else os.environ
    eff_tid = (thread_id or str(src.get("T3_THREAD_ID") or "")).strip()
    eff_uri = (context_uri or str(src.get("T3_CONTEXT_URI") or "")).strip()
    if eff_uri:
        ok_u, u_err = validate_t3_context_uri(eff_uri)
        if not ok_u:
            return {"ok": False, "error": f"invalid T3_CONTEXT_URI: {u_err}"}
    incoming_ctx: dict[str, Any] | None = None
    if eff_tid or eff_uri:
        raw_ctx = {"thread_id": eff_tid, "branch": branch, "context_uri": eff_uri}
        ok_c, clean_c, c_err = validate_t3_context(raw_ctx)
        if not ok_c:
            return {"ok": False, "error": f"invalid t3-context: {c_err}"}
        incoming_ctx = clean_c

    state = inspect_worktree_state(wt_path, branch, cfg.default_branch)
    payload = build_local_wip_card_payload(
        cfg, **state, t3_context=merge_t3_context_anchors(None, incoming_ctx, branch=branch) if incoming_ctx else None
    )
    url, ws_id, token = cfg.resolve_multica_auth(env)
    matched_proj_name = ""
    wip_pid: str | None = None
    if getattr(cfg, "multica_projects", None):
        wt_paths = _collect_worktree_changed_paths(wt_path, cfg.default_branch)
        matched = match_multica_project(cfg, paths=wt_paths)
        matched_proj_name = str(matched["name"]).strip() if matched else ""
        wip_pid = resolve_multica_project_id(cfg, paths=wt_paths, projects=() if dry_run else None, env=env)
    if dry_run:
        if wip_pid:
            payload["project_id"] = wip_pid
        out: dict[str, Any] = {"dry_run": True, "multica_url": url, "workspace_id": ws_id, "payload": payload}
        if matched_proj_name:
            out["matched_project"] = matched_proj_name
        return out
    if not (url and ws_id and token):
        return {"skipped": True, "reason": "MULTICA_URL / MULTICA_WORKSPACE_ID / MULTICA_TOKEN not fully configured"}

    issues = fetch_all_issues(url, token, ws_id)
    existing, is_mr = find_existing_branch_card(
        issues, branch, project_id=cfg.gitlab_project_id, github_repo=(cfg.github_repo or cfg.project_slug)
    )
    if existing and is_mr:
        return {
            "ok": True,
            "action": "kept_mr_card",
            "identifier": existing.get("identifier"),
            "status": existing.get("status"),
        }
    if existing:
        existing_ctx = parse_t3_context_anchor(str(existing.get("description") or ""))
        merged_ctx = merge_t3_context_anchors(existing_ctx, incoming_ctx, branch=branch)
        if merged_ctx:
            payload["description"] = upsert_t3_context_anchor(payload["description"], merged_ctx)
        put_payload = {**payload, "project_id": wip_pid} if (wip_pid and not existing.get("project_id")) else payload
        updated = multica_request(url, token, ws_id, "PUT", f"/api/issues/{existing['id']}", put_payload)
        return {"ok": True, "action": "updated", "identifier": updated.get("identifier") or existing.get("identifier")}
    create_payload = {**payload, "project_id": wip_pid} if wip_pid else payload
    created = multica_request(url, token, ws_id, "POST", "/api/issues", create_payload)
    ident = created.get("identifier") or f"{cfg.work_item_prefix}-{created.get('number', '?')}"
    return {
        "ok": True,
        "action": "created",
        "identifier": ident,
        "url": f"{url}/{cfg.multica_workspace_slug}/issues/{ident}",
    }


def sync_all_worktrees(
    cfg: DevKitConfig,
    *,
    dry_run: bool = False,
    include_clean: bool = False,
    env: Mapping[str, str] | None = None,
) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for wt in list_git_worktrees(cfg.repo_root):
        branch = wt.get("branch", "")
        if not branch or branch in DEFAULT_SKIP_BRANCHES:
            continue
        wt_path = Path(wt["path"])
        if not wt_path.is_dir():
            continue
        st = inspect_worktree_state(wt_path, branch, cfg.default_branch)
        if not include_clean and st["ahead"] == 0 and st["dirty"] == 0:
            results.append({"branch": branch, "skipped": True, "reason": "clean branch with 0 commits ahead"})
            continue
        res = upsert_branch_wip(cfg, branch=branch, wt_path=wt_path, dry_run=dry_run, env=env)
        results.append({"branch": branch, **res})
    return results


def _resolve_git_common_hooks_dir(repo_root: Path) -> Path:
    proc = subprocess.run(
        ["git", "-C", str(repo_root), "rev-parse", "--git-common-dir"],
        capture_output=True,
        text=True,
        check=True,
    )
    common = Path(proc.stdout.strip())
    if not common.is_absolute():
        common = (repo_root / common).resolve()
    return common / "hooks"


def install_wip_git_hooks(repo_root: Path, *, uninstall: bool = False) -> list[str]:
    """Install or remove non-blocking post-checkout & post-commit hooks mirroring active branches to Multica."""
    hooks_dir = _resolve_git_common_hooks_dir(repo_root)
    hooks_dir.mkdir(parents=True, exist_ok=True)
    block = "\n".join(
        [
            HOOK_BLOCK_START,
            'if command -v ai-devkit >/dev/null 2>&1; then',
            '  (ai-devkit wip-sync --current --quiet >/dev/null 2>&1 &) || true',
            "elif command -v python3 >/dev/null 2>&1; then",
            '  (python3 -m ai_devkit wip-sync --current --quiet >/dev/null 2>&1 &) || true',
            "elif command -v python >/dev/null 2>&1; then",
            '  (python -m ai_devkit wip-sync --current --quiet >/dev/null 2>&1 &) || true',
            "fi",
            HOOK_BLOCK_END,
        ]
    )
    touched: list[str] = []
    block_re = re.compile(
        rf"\n?{re.escape(HOOK_BLOCK_START)}.*?{re.escape(HOOK_BLOCK_END)}\n?",
        flags=re.S,
    )
    for hook_name in ("post-checkout", "post-commit"):
        hp = hooks_dir / hook_name
        existing = hp.read_text(encoding="utf-8", errors="ignore") if hp.is_file() else ""
        cleaned = block_re.sub("\n", existing).strip()
        if uninstall:
            if existing != cleaned:
                if cleaned in ("", "#!/bin/sh", "#!/usr/bin/env sh"):
                    hp.unlink(missing_ok=True)
                else:
                    hp.write_text(cleaned + "\n", encoding="utf-8", newline="\n")
                touched.append(f"removed:{hook_name}")
            continue
        header = "" if cleaned.startswith("#!") else "#!/bin/sh\n"
        body = (header + (cleaned + "\n" if cleaned else "") + block + "\n").replace("\r\n", "\n")
        hp.write_text(body, encoding="utf-8", newline="\n")
        try:
            hp.chmod(hp.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        except OSError:
            pass
        touched.append(f"installed:{hook_name}")
    return touched
