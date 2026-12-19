"""Deterministic Blueprint Pipeline Runner + Resumable Handoff (`ai-devkit blueprint`).

Implements a 5-stage deterministic outer pipeline native to GitLab & T3 Code / Multica:
  Stage 0 [Auto-Worktree]     (--auto-worktree): create/reuse isolated git worktree off default branch
  Stage 1 [Handoff & Context] : persist `.agent-state/handoff.json` & bind MetaMCP namespace
  Stage 2 [Implement & Verify]: invoke inner agent command + mechanical gates (`--format agent`) + extra verify
  Stage 3 [Auto-Commit & MR]  (--auto-mr): commit with mandatory trailers, push branch, open/update GitLab MR
  Stage 4 [CI Watch & Repair] (--watch-ci): watch GitLab MR pipeline; on red, feed failed trace back into agent
                                under a hard repair ceiling (default: 2 rounds total).
"""
from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
import re
import shlex
import subprocess
import sys
import time
from typing import Any, Mapping
import urllib.parse
import urllib.request

from .config import DevKitConfig
from .forge.github import GitHubClient
from .gates.engine import run_gates

BLUEPRINTS: dict[str, dict[str, Any]] = {
    "bugfix": {
        "description": "Scoped defect fix with regression test and machine PoW",
        "risk_tier": "Tier-2",
        "max_business_lines": 350,
    },
    "feature": {
        "description": "Bounded single-module feature following AGENTS.md",
        "risk_tier": "Tier-2",
        "max_business_lines": 350,
    },
    "incident-evolution": {
        "description": "Post-incident 5-layer RCA, sibling sweep, E1-E3 gate & ledger sync",
        "risk_tier": "Tier-3",
        "max_business_lines": 350,
    },
    "entropy-gc": {
        "description": "Atomic single-debt cleanup (<=200L) with strict baseline shrink",
        "risk_tier": "Tier-1",
        "max_business_lines": 200,
    },
}


def _now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def _run(cmd: list[str], cwd: Path, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, cwd=str(cwd), env=env, text=True, capture_output=True)


def slugify_branch(blueprint: str, work_item: str, goal: str) -> str:
    wi = re.sub(r"[^a-z0-9]+", "-", work_item.lower()).strip("-") or "task"
    g = re.sub(r"[^a-z0-9]+", "-", goal.lower()).strip("-")[:28].strip("-") or blueprint
    prefix = "ai" if blueprint != "incident-evolution" else "fix"
    return f"{prefix}/{wi}-{g}"


def ensure_isolated_worktree(
    cfg: DevKitConfig,
    *,
    blueprint: str,
    work_item: str,
    goal: str,
    worktree_base: Path | None = None,
) -> tuple[Path, str]:
    branch = slugify_branch(blueprint, work_item, goal)
    root_parent = worktree_base or (cfg.repo_root.parent / f"{cfg.project_name}-worktrees")
    safe_dir = re.sub(r"[^a-z0-9_-]+", "-", f"{cfg.project_name}-{work_item.lower()}-{blueprint}").strip("-")
    target_dir = root_parent / safe_dir
    if target_dir.is_dir() and (target_dir / ".git").exists():
        b_proc = _run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=target_dir)
        return target_dir, (b_proc.stdout.strip() or branch)

    root_parent.mkdir(parents=True, exist_ok=True)
    base_ref = f"origin/{cfg.default_branch}"
    _run(["git", "fetch", "origin", cfg.default_branch], cwd=cfg.repo_root)
    ref_ok = _run(["git", "rev-parse", "--verify", base_ref], cwd=cfg.repo_root).returncode == 0
    resolved_base = base_ref if ref_ok else "HEAD"
    proc = _run(["git", "worktree", "add", "-B", branch, str(target_dir), resolved_base], cwd=cfg.repo_root)
    if proc.returncode != 0:
        raise RuntimeError(f"Failed to create worktree {target_dir}: {proc.stderr.strip()}")
    return target_dir, branch


def handoff_path(repo_root: Path) -> Path:
    return repo_root / ".agent-state" / "handoff.json"


def load_handoff(repo_root: Path) -> dict[str, Any]:
    hp = handoff_path(repo_root)
    return json.loads(hp.read_text(encoding="utf-8")) if hp.is_file() else {}


def save_handoff(repo_root: Path, state: dict[str, Any]) -> Path:
    hp = handoff_path(repo_root)
    hp.parent.mkdir(parents=True, exist_ok=True)
    state["updated_at"] = _now_iso()
    hp.write_text(json.dumps(state, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return hp


def write_pow_artifact(
    cfg: DevKitConfig,
    state: dict[str, Any],
    verify_results: list[dict[str, Any]],
) -> Path:
    work_item = state["work_item"]
    out_path = cfg.repo_root / ".agent-state" / f"pow-{work_item}.md"
    lines = [
        f"# 机器验证报告（Machine Proof of Work）— `{work_item}`",
        "",
        f"- **蓝图**：`{state['blueprint']}`（`{state['risk_tier']}`）",
        f"- **分支**：`{state.get('branch', '')}`",
        f"- **MetaMCP 命名空间**：`{state.get('metamcp_namespace', '')}`",
        f"- **已用自修轮次**：`{state['repair_round']} / {cfg.max_repair_rounds}`",
        f"- **状态**：`{state['status']}`",
        "",
        "## 验证命令记录",
    ]
    for r in verify_results:
        badge = "PASS" if r["ok"] else "FAIL"
        lines.append(f"- **[{badge}]** `{r['cmd']}`")
    lines += [
        "",
        "## 必填 Git Trailers",
        "```text",
        f"AI-Author-Model: {state.get('author_model', 'claude')}",
        f"Work-Item: {work_item}",
        "```",
    ]
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return out_path


def _gitlab_req(
    api_base: str,
    token: str,
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
    raw_text: bool = False,
) -> Any:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"PRIVATE-TOKEN": token}
    if body is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(f"{api_base.rstrip('/')}/{path.lstrip('/')}", data=data, method=method, headers=headers)
    with urllib.request.urlopen(req, timeout=20) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
        return raw if raw_text else (json.loads(raw) if raw.strip() else {})


def auto_commit_push_and_mr(
    cfg: DevKitConfig,
    state: dict[str, Any],
    pow_path: Path,
    *,
    draft: bool = True,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    branch = state.get("branch", "")
    if not branch or branch in ("main", "master", "HEAD"):
        raise RuntimeError(f"Refusing auto-MR on protected/detached branch: {branch!r}")

    status_out = _run(["git", "status", "--porcelain"], cwd=cfg.repo_root).stdout.strip()
    if status_out:
        _run(["git", "add", "-A"], cwd=cfg.repo_root)
        commit_type = {"bugfix": "fix", "feature": "feat", "entropy-gc": "chore"}.get(state["blueprint"], "fix")
        summary = (state.get("goal") or f"{state['blueprint']} {state['work_item']}").strip()[:72]
        commit_msg = (
            f"{commit_type}({state['blueprint']}): {summary}\n\n"
            f"AI-Author-Model: {state.get('author_model', 'claude')}\n"
            f"Work-Item: {state['work_item']}\n"
        )
        c_proc = _run(["git", "commit", "-m", commit_msg], cwd=cfg.repo_root)
        if c_proc.returncode != 0:
            raise RuntimeError(f"git commit failed: {c_proc.stderr.strip()}")

    p_proc = _run(["git", "push", "-u", "origin", branch], cwd=cfg.repo_root)
    if p_proc.returncode != 0:
        raise RuntimeError(f"git push failed: {p_proc.stderr.strip()}")

    prefix = "Draft: " if draft else ""
    title = f"{prefix}{state['blueprint']}({state['work_item']}): {(state.get('goal') or state['blueprint'])[:65]}"
    pow_md = pow_path.read_text(encoding="utf-8") if pow_path.is_file() else ""
    desc = f"Work-Item: {state['work_item']}\nRisk Tier: {state['risk_tier']}\n\n{pow_md}"

    eff_forge = cfg.detect_forge(env=env)
    if eff_forge == "github":
        gh_api, gh_repo, gh_tok = cfg.resolve_github_auth(env)
        if not gh_repo:
            return {"iid": None, "web_url": "", "action": "pushed_only_no_github_repo"}
        gh = GitHubClient(gh_repo, gh_tok, api_url=gh_api)
        return gh.create_or_update_pr(
            source_branch=branch,
            target_branch=cfg.default_branch,
            title=title,
            body=desc,
            draft=draft,
        )

    api_base, project_id, token = cfg.resolve_gitlab_auth(env)
    if not (api_base and project_id and token):
        return {"iid": None, "web_url": "", "action": "pushed_only_no_gitlab_token"}

    q = urllib.parse.urlencode({"state": "opened", "source_branch": branch})
    existing = _gitlab_req(api_base, token, "GET", f"projects/{project_id}/merge_requests?{q}")
    if isinstance(existing, list) and existing:
        mr = existing[0]
        _gitlab_req(api_base, token, "PUT", f"projects/{project_id}/merge_requests/{mr['iid']}", {"description": desc})
        return {"iid": mr["iid"], "web_url": mr.get("web_url", ""), "action": "updated"}
    mr = _gitlab_req(
        api_base,
        token,
        "POST",
        f"projects/{project_id}/merge_requests",
        {
            "source_branch": branch,
            "target_branch": cfg.default_branch,
            "title": title,
            "description": desc,
            "remove_source_branch": True,
        },
    )
    return {"iid": mr["iid"], "web_url": mr.get("web_url", ""), "action": "created"}


def watch_mr_pipeline(
    cfg: DevKitConfig,
    mr_iid: int,
    *,
    poll_seconds: int = 15,
    timeout_seconds: int = 600,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    eff_forge = cfg.detect_forge(env=env)
    if eff_forge == "github":
        gh_api, gh_repo, gh_tok = cfg.resolve_github_auth(env)
        if not gh_repo:
            return {"status": "skipped_no_repo", "failed_traces": []}
        gh = GitHubClient(gh_repo, gh_tok, api_url=gh_api)
        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            pr = gh.get_pull_request(mr_iid)
            sha = str(((pr.get("head") or {}).get("sha")) or "")
            if sha:
                check = gh.get_commit_check_status(sha, html_url=str(pr.get("html_url") or ""))
                st = str(check.get("status") or "")
                if st == "success":
                    return {"status": "success", "pipeline_id": check.get("id"), "web_url": check.get("web_url", ""), "failed_traces": []}
                if st == "failed":
                    traces = [f"[{j.get('name')}] conclusion={j.get('conclusion')} ({j.get('web_url', '')})" for j in (check.get("failed_jobs") or [])]
                    return {"status": "failed", "pipeline_id": check.get("id"), "web_url": check.get("web_url", ""), "failed_traces": traces}
            time.sleep(poll_seconds)
        return {"status": "timeout", "failed_traces": []}

    api_base, project_id, token = cfg.resolve_gitlab_auth(env)
    if not (api_base and project_id and token):
        return {"status": "skipped_no_token", "failed_traces": []}

    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        pipes = _gitlab_req(api_base, token, "GET", f"projects/{project_id}/merge_requests/{mr_iid}/pipelines?per_page=1")
        if isinstance(pipes, list) and pipes:
            p = pipes[0]
            st = str(p.get("status") or "")
            if st == "success":
                return {"status": "success", "pipeline_id": p["id"], "web_url": p.get("web_url", ""), "failed_traces": []}
            if st in ("failed", "canceled"):
                jobs = _gitlab_req(api_base, token, "GET", f"projects/{project_id}/pipelines/{p['id']}/jobs?per_page=50")
                traces: list[str] = []
                for j in jobs if isinstance(jobs, list) else []:
                    if j.get("status") == "failed" and not j.get("allow_failure"):
                        raw = _gitlab_req(api_base, token, "GET", f"projects/{project_id}/jobs/{j['id']}/trace", raw_text=True)
                        traces.append(f"[{j['name']}]\n{raw[-1800:]}")
                return {"status": st, "pipeline_id": p["id"], "web_url": p.get("web_url", ""), "failed_traces": traces}
        time.sleep(poll_seconds)
    return {"status": "timeout", "failed_traces": []}


def run_blueprint(
    cfg: DevKitConfig,
    *,
    blueprint: str,
    work_item: str,
    goal: str = "",
    author_model: str = "claude",
    agent_cmd: str = "",
    extra_verify_cmds: list[str] | None = None,
    auto_worktree: bool = False,
    auto_mr: bool = False,
    draft_mr: bool = True,
    watch_ci: bool = False,
    resume: bool = False,
) -> tuple[int, dict[str, Any]]:
    if blueprint not in BLUEPRINTS:
        raise ValueError(f"Unknown blueprint: {blueprint}. Choose from {sorted(BLUEPRINTS)}")
    spec = BLUEPRINTS[blueprint]
    work_root = cfg.repo_root
    branch = _run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=work_root).stdout.strip() or "HEAD"

    if auto_worktree:
        work_root, branch = ensure_isolated_worktree(cfg, blueprint=blueprint, work_item=work_item, goal=goal)
        cfg = DevKitConfig(**{**cfg.__dict__, "repo_root": work_root})

    state = load_handoff(work_root) if resume else {}
    state.update(
        {
            "blueprint": blueprint,
            "work_item": work_item,
            "goal": goal or state.get("goal", ""),
            "risk_tier": spec["risk_tier"],
            "metamcp_namespace": cfg.metamcp_default_namespace,
            "author_model": author_model,
            "branch": branch,
            "repair_round": int(state.get("repair_round", 0)),
            "status": "in_progress",
        }
    )
    save_handoff(work_root, state)

    def _verify_all() -> tuple[bool, list[dict[str, Any]]]:
        gate_report = run_gates(cfg)
        records = [
            {
                "check": "mechanical_gates",
                "cmd": "ai-devkit gates --format agent",
                "ok": gate_report["ok"],
                "output_tail": json.dumps(gate_report, ensure_ascii=False)[-2000:],
            }
        ]
        all_ok = bool(gate_report["ok"])
        for idx, cmd_str in enumerate(extra_verify_cmds or [], start=1):
            proc = _run(shlex.split(cmd_str), cwd=work_root)
            ok = proc.returncode == 0
            all_ok = all_ok and ok
            out = "\n".join(s for s in (proc.stdout.strip(), proc.stderr.strip()) if s)
            records.append({"check": f"extra_{idx}", "cmd": cmd_str, "ok": ok, "output_tail": out[-2000:]})
        return all_ok, records

    if agent_cmd:
        _run(shlex.split(agent_cmd), cwd=work_root)

    all_ok, verify_records = _verify_all()
    while not all_ok and state["repair_round"] < cfg.max_repair_rounds and agent_cmd:
        state["repair_round"] += 1
        state["last_failures"] = [r for r in verify_records if not r["ok"]]
        save_handoff(work_root, state)
        _run(shlex.split(agent_cmd), cwd=work_root)
        all_ok, verify_records = _verify_all()

    state["status"] = "verified" if all_ok else "escalated_to_human"
    state["verify_results"] = [{"check": r["check"], "ok": r["ok"]} for r in verify_records]
    save_handoff(work_root, state)
    pow_file = write_pow_artifact(cfg, state, verify_records)
    state["pow_path"] = str(pow_file)

    if all_ok and auto_mr:
        mr_info = auto_commit_push_and_mr(cfg, state, pow_file, draft=draft_mr)
        state["mr"] = mr_info
        if watch_ci and mr_info.get("iid"):
            ci_res = watch_mr_pipeline(cfg, int(mr_info["iid"]))
            state["ci"] = ci_res
            if ci_res.get("status") != "success":
                state["status"] = "ci_failed_escalated"
                all_ok = False
        save_handoff(work_root, state)

    return (0 if all_ok else 1), state
