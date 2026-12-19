"""GitHub platform bootstrap (declarative labels, repo defaults) & runner inspection/switcher."""
from __future__ import annotations

import platform
import subprocess
from typing import Any
import urllib.parse

from .config import DevKitConfig, parse_simple_yaml
from .forge.github import GitHubClient

DEFAULT_RUNNER_VERSION = "2.339.1"
RUNNER_VAR_NAME = "AI_DEVKIT_CI_RUNNER"

DEFAULT_LABEL_SPECS: tuple[dict[str, str], ...] = (
    {"name": "tier:1", "color": "0E8A16", "description": "Tier-1 低风险可逆（文档/单测/模板）"},
    {"name": "tier:2", "color": "FBCA04", "description": "Tier-2 常规模块/工具代码"},
    {"name": "tier:3", "color": "B60205", "description": "Tier-3 单向门（迁移/鉴权/CI/门禁）"},
    {"name": "tier3:approved", "color": "5319E7", "description": "架构师对 Tier-3 单向门变更的正式放行签字"},
    {"name": "mq:ready", "color": "1D76DB", "description": "已入队等待串行变基并合入默认分支"},
    {"name": "mq:conflict", "color": "D93F0B", "description": "冲突哨兵自动标记：与目标分支存在合并冲突"},
    {"name": "mr:overlap", "color": "E99695", "description": "在途 PR 存在热点代码文件重叠"},
    {"name": "qa:smoke", "color": "006B75", "description": "触发可选浏览器冒烟 QA"},
    {"name": "ai:fix-review", "color": "C2E0C6", "description": "派发评审核查与修复工单"},
    {"name": "ai:fix-conflict", "color": "F9D0C4", "description": "派发合并冲突修复工单"},
    {"name": "agent-ready", "color": "0052CC", "description": "符合 3-Minute Agent-Ready 契约的可派单任务"},
    {"name": "northstar-report", "color": "7057FF", "description": "工程北极星质量周报自动沉淀"},
)


def load_label_specs(cfg: DevKitConfig) -> list[dict[str, str]]:
    labels_file = cfg.repo_root / cfg.github_labels_path
    if not labels_file.is_file():
        return [dict(item) for item in DEFAULT_LABEL_SPECS]
    raw_lines = labels_file.read_text(encoding="utf-8").splitlines()
    # Wrap top-level YAML list for stdlib parser compatibility.
    wrapped = "labels:\n" + "\n".join(f"  {ln}" for ln in raw_lines)
    parsed = parse_simple_yaml(wrapped)
    items = parsed.get("labels") if isinstance(parsed, dict) else None
    if not isinstance(items, list):
        return [dict(item) for item in DEFAULT_LABEL_SPECS]
    out: list[dict[str, str]] = []
    for entry in items:
        if isinstance(entry, dict) and entry.get("name"):
            out.append(
                {
                    "name": str(entry["name"]).strip(),
                    "color": str(entry.get("color") or "0E8A16").strip().lstrip("#"),
                    "description": str(entry.get("description") or "").strip(),
                }
            )
    return out or [dict(item) for item in DEFAULT_LABEL_SPECS]


def sync_labels(client: GitHubClient, specs: list[dict[str, str]], *, dry_run: bool = True) -> list[dict[str, str]]:
    existing_raw = client.req_paginated(f"repos/{client.repo}/labels", max_pages=3)
    existing = {str(lb.get("name") or "").lower(): lb for lb in existing_raw if isinstance(lb, dict)}
    results: list[dict[str, str]] = []
    for spec in specs:
        name = spec["name"]
        cur = existing.get(name.lower())
        if cur is None:
            if not dry_run:
                client.req("POST", f"repos/{client.repo}/labels", spec)
            results.append({"label": name, "action": "would_create" if dry_run else "created"})
            continue
        if str(cur.get("color") or "").lower() == spec["color"].lower() and str(cur.get("description") or "") == spec["description"]:
            results.append({"label": name, "action": "unchanged"})
            continue
        if not dry_run:
            q = urllib.parse.quote(str(cur.get("name") or name), safe="")
            client.req("PATCH", f"repos/{client.repo}/labels/{q}", spec)
        results.append({"label": name, "action": "would_update" if dry_run else "updated"})
    return results


def configure_repo_defaults(client: GitHubClient, *, dry_run: bool = True) -> dict[str, Any]:
    patch = {"delete_branch_on_merge": True, "allow_rebase_merge": True, "allow_squash_merge": True}
    if dry_run:
        return {"action": "would_configure", "settings": patch}
    res = client.req("PATCH", f"repos/{client.repo}", patch)
    return {
        "action": "configured",
        "delete_branch_on_merge": bool(res.get("delete_branch_on_merge")),
        "allow_rebase_merge": bool(res.get("allow_rebase_merge")),
    }


def detect_runner_platform(system: str = "", machine: str = "") -> tuple[str, str]:
    sys_low = (system or platform.system()).strip().lower()
    mach_low = (machine or platform.machine()).strip().lower()
    if sys_low.startswith("darwin") or sys_low in ("osx", "macos"):
        os_tag = "osx"
    elif sys_low.startswith("linux"):
        os_tag = "linux"
    else:
        raise ValueError(f"Unsupported runner OS: {system or platform.system()}")
    if mach_low in ("x86_64", "amd64", "x64"):
        arch_tag = "x64"
    elif mach_low in ("aarch64", "arm64"):
        arch_tag = "arm64"
    else:
        raise ValueError(f"Unsupported runner arch: {machine or platform.machine()}")
    return os_tag, arch_tag


def render_install_guide(
    repo: str,
    os_tag: str,
    arch_tag: str,
    *,
    version: str = DEFAULT_RUNNER_VERSION,
    token_placeholder: str = "<REG_TOKEN>",
    labels: str = "self-hosted",
) -> str:
    pkg = f"actions-runner-{os_tag}-{arch_tag}-{version}.tar.gz"
    url = f"https://github.com/actions/runner/releases/download/v{version}/{pkg}"
    lines = [
        f"# Self-Hosted GitHub Actions Runner setup for {repo} ({os_tag}/{arch_tag})",
        "mkdir -p ~/actions-runner && cd ~/actions-runner",
        f"curl -o {pkg} -L {url}",
        f"tar xzf ./{pkg}",
        f"./config.sh --url https://github.com/{repo} --token {token_placeholder} --labels {labels}",
    ]
    if os_tag == "linux":
        lines.extend(["sudo ./svc.sh install && sudo ./svc.sh start", "sudo ./svc.sh status"])
    else:
        lines.extend(["./svc.sh install && ./svc.sh start", "./svc.sh status"])
    return "\n".join(lines)


def fetch_runner_status(
    client: GitHubClient,
    *,
    default_runner: str = "ubuntu-latest",
    var_name: str = RUNNER_VAR_NAME,
) -> dict[str, Any]:
    raw_runners = client.req("GET", f"repos/{client.repo}/actions/runners")
    runners = [
        {
            "name": r.get("name"),
            "status": r.get("status"),
            "busy": bool(r.get("busy")),
            "os": r.get("os"),
            "labels": [lb.get("name") for lb in (r.get("labels") or []) if isinstance(lb, dict)],
        }
        for r in (raw_runners.get("runners") or [] if isinstance(raw_runners, dict) else [])
        if isinstance(r, dict)
    ]
    configured_var = ""
    try:
        var_obj = client.req("GET", f"repos/{client.repo}/actions/variables/{var_name}")
        if isinstance(var_obj, dict):
            configured_var = str(var_obj.get("value") or "").strip()
    except Exception:
        configured_var = ""
    return {
        "repo": client.repo,
        "runner_var": var_name,
        "configured_value": configured_var or f"(unset -> default: {default_runner})",
        "effective_runs_on": configured_var or default_runner,
        "total_runners": len(runners),
        "online_runners": sum(1 for r in runners if r.get("status") == "online"),
        "runners": runners,
    }


def set_runner_variable(repo: str, value: str, *, var_name: str = RUNNER_VAR_NAME) -> dict[str, Any]:
    cleaned = value.strip()
    if not cleaned:
        raise ValueError("Runner variable value cannot be empty")
    proc = subprocess.run(
        ["gh", "variable", "set", var_name, "--repo", repo, "--body", cleaned],
        capture_output=True, text=True, timeout=20,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"gh variable set failed: {(proc.stderr or proc.stdout).strip()[:240]}")
    return {"ok": True, "repo": repo, "variable": var_name, "value": cleaned}
