"""Dual-forge CI failure log extractor, secret scrubber & Chinese repair advisor."""
from __future__ import annotations

import re
from typing import Any
import urllib.request

from ..config import DevKitConfig
from ..forge.github import GitHubClient
from ..forge.gitlab import gitlab_get_paginated, gitlab_request

CI_DIAG_MARKER = "<!-- ai-devkit-ci-diagnostic -->"
ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
GITLAB_SECTION_RE = re.compile(r"section_(?:start|end):\d+:[A-Za-z0-9_.-]+\r?")
SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(Bearer\s+)[A-Za-z0-9._~+/=-]{8,}", re.I), r"\1[REDACTED]"),
    (re.compile(r"\b(glpat-|sk-|mul_|ghp_|gho_|ghs_|github_pat_)[A-Za-z0-9._-]{8,}"), r"\1[REDACTED]"),
    (re.compile(r"((?:PRIVATE-TOKEN|Authorization|password|token|secret)\s*[:=]\s*['\"]?)([^\s'\",;}{]{6,})", re.I), r"\1[REDACTED]"),
    (re.compile(r"(postgresql(?:\+\w+)?://[^:\s]+:)([^@\s]+)(@)", re.I), r"\1[REDACTED]\3"),
)


def scrub_secrets(text: str) -> str:
    out = ANSI_RE.sub("", text or "")
    out = GITLAB_SECTION_RE.sub("", out)
    for pat, repl in SECRET_PATTERNS:
        out = pat.sub(repl, out)
    return out


def _clean_lines(trace: str) -> list[str]:
    cleaned = scrub_secrets(trace)
    lines: list[str] = []
    for raw in cleaned.splitlines():
        ln = raw.rstrip()
        if not ln.strip():
            continue
        ln = re.sub(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z\s+[0-9A-Za-z]{2}[OE+]\s?", "", ln)
        if ln.strip():
            lines.append(ln)
    return lines


def classify_and_extract_job_failure(
    job_name: str,
    trace: str,
    *,
    job_url: str = "",
    source_branch: str = "",
    target_branch: str = "main",
) -> dict[str, Any]:
    """Classify a failed CI job trace into Chinese category, concise excerpt, and exact repair command."""
    lines = _clean_lines(trace)
    blob = "\n".join(lines)
    tgt = target_branch or "main"

    if "[conflict-preflight] FAIL-FAST" in blob:
        conflict_lines = [ln for ln in lines if ln.strip().startswith("- ") or "FAIL-FAST" in ln or "冲突文件" in ln][:12]
        return {
            "job": job_name,
            "job_url": job_url,
            "category": "Stage 1 合并冲突短路",
            "summary": f"与 `origin/{tgt}` 存在真实合并冲突，已提前短路跳过后续重型任务",
            "excerpt": "\n".join(conflict_lines) or "\n".join(lines[-10:]),
            "suggestion": (
                f"本机执行 `git fetch origin {tgt} && git rebase origin/{tgt} && git push --force-with-lease`"
                f"（分支 `{source_branch or '当前分支'}`），或贴 `ai:fix-conflict` 标签自动解冲突。"
            ),
        }

    if "[AGENT_REPAIR]" in blob:
        rep_lines = [
            ln for ln in lines if ln.strip().startswith(("rule_id:", "why:", "exact_fix_pattern:", "reverify_cmd:", "- "))
        ][:16]
        rules = [ln.split(":", 1)[1].strip() for ln in rep_lines if ln.strip().startswith("rule_id:")]
        cmds = [ln.split(":", 1)[1].strip() for ln in rep_lines if ln.strip().startswith("reverify_cmd:")]
        reverify = cmds[0] if cmds else "ai-devkit gates --format agent"
        return {
            "job": job_name,
            "job_url": job_url,
            "category": f"机械门禁未通过 ({', '.join(rules[:3]) or 'gates'})",
            "summary": f"触发机械门禁阻断：{', '.join(rules[:4]) or '见下方摘录'}",
            "excerpt": "\n".join(rep_lines) or "\n".join(lines[-14:]),
            "suggestion": f"按 `[AGENT_REPAIR]` 修复后本机复验：`{reverify}`（严禁放松 baselines）。",
        }

    if "gitleaks" in blob.lower() and ("leaks found" in blob.lower() or "secret detected" in blob.lower()):
        leak_lines = [ln for ln in lines if any(k in ln.lower() for k in ("finding", "secret", "ruleid", "file:", "leaks found"))][:12]
        return {
            "job": job_name,
            "job_url": job_url,
            "category": "Gitleaks 敏感密钥拦截",
            "summary": "提交历史中检测到疑似密钥/令牌，安全门禁已阻断",
            "excerpt": "\n".join(leak_lines) or "\n".join(lines[-10:]),
            "suggestion": "立即移除涉密内容、轮换对应密钥，并清理提交历史后重新推送。",
        }

    pytest_fails = [ln.strip() for ln in lines if ln.strip().startswith(("FAILED ", "ERROR "))]
    if pytest_fails or ("pytest" in blob and ("AssertionError" in blob or "ModuleNotFoundError" in blob)):
        err_tail = [ln for ln in lines if re.search(r"^(?:FAILED |ERROR |E\s+|>\s+)", ln.strip())][:16]
        node_ids = [ln.split()[1] for ln in pytest_fails if len(ln.split()) >= 2][:3]
        cmd = f"python -m pytest {' '.join(node_ids)} -q" if node_ids else "python -m pytest -q"
        return {
            "job": job_name,
            "job_url": job_url,
            "category": "Python 测试失败",
            "summary": f"{len(pytest_fails) or 1} 项测试失败：{', '.join(node_ids[:2]) or job_name}",
            "excerpt": "\n".join(err_tail) or "\n".join(lines[-14:]),
            "suggestion": f"本机复现并修复：`{cmd}`。",
        }

    if "frontend" in job_name or any(k in blob for k in ("Type error:", "Failed to compile", "not ok ", "ELIFECYCLE")):
        fe_lines = [
            ln for ln in lines if any(k in ln for k in ("Type error", "Failed to compile", "Error:", "not ok ", "TS", "AssertionError"))
        ][:16]
        return {
            "job": job_name,
            "job_url": job_url,
            "category": "前端构建 / TypeScript / 单测失败",
            "summary": fe_lines[0][:140] if fe_lines else "前端构建或单测失败",
            "excerpt": "\n".join(fe_lines) or "\n".join(lines[-14:]),
            "suggestion": "本机运行 `npm run build && npm test` 复现并修复。",
        }

    tail = [ln for ln in lines if not ln.startswith(("Cleaning up", "Uploading artifacts", "Job failed"))][-12:]
    return {
        "job": job_name,
        "job_url": job_url,
        "category": f"流水线任务失败 ({job_name})",
        "summary": tail[-1][:140] if tail else f"Job `{job_name}` 执行失败",
        "excerpt": "\n".join(tail) or f"(无法提取 `{job_name}` 日志摘要，请点击 Job 链接查看)",
        "suggestion": "点击失败 Job 链接排查日志并在本机复现修复，推送后自动重跑。",
    }


def diagnose_failed_jobs_gitlab(
    api_url: str,
    project_id: str,
    failed_jobs: list[dict[str, Any]],
    *,
    token: str,
    source_branch: str = "",
    target_branch: str = "main",
    max_jobs: int = 3,
) -> list[dict[str, Any]]:
    if not (api_url and project_id and failed_jobs and token):
        return []
    results: list[dict[str, Any]] = []
    for job in failed_jobs[:max_jobs]:
        jid = job.get("id")
        name = str(job.get("name") or "unknown")
        jurl = str(job.get("web_url") or "")
        trace = ""
        if jid:
            try:
                req = urllib.request.Request(
                    f"{api_url.rstrip('/')}/projects/{project_id}/jobs/{jid}/trace",
                    headers={"PRIVATE-TOKEN": token},
                )
                with urllib.request.urlopen(req, timeout=12) as resp:
                    trace = resp.read().decode("utf-8", errors="replace")[-24576:]
            except Exception as exc:
                trace = f"(trace fetch failed: {exc})"
        results.append(
            classify_and_extract_job_failure(
                name, trace, job_url=jurl, source_branch=source_branch, target_branch=target_branch
            )
        )
    return results


def diagnose_failed_jobs_github(
    client: GitHubClient,
    failed_jobs: list[dict[str, Any]],
    *,
    source_branch: str = "",
    target_branch: str = "main",
    max_jobs: int = 3,
) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for job in failed_jobs[:max_jobs]:
        jid = job.get("id")
        name = str(job.get("name") or "unknown")
        jurl = str(job.get("html_url") or job.get("web_url") or "")
        trace = ""
        if jid:
            try:
                trace = client.fetch_job_log_tail(jid)
            except Exception as exc:
                trace = f"(log fetch failed: {exc})"
        results.append(
            classify_and_extract_job_failure(
                name, trace, job_url=jurl, source_branch=source_branch, target_branch=target_branch
            )
        )
    return results


def render_diagnostic_comment(
    *,
    ref_label: str,
    sha: str,
    pipeline_url: str,
    verdict: str,
    diagnostics: list[dict[str, Any]],
) -> str:
    if verdict in ("passed", "success"):
        pipe_part = f"（[查看流水线]({pipeline_url})）" if pipeline_url else ""
        return "\n".join(
            [
                CI_DIAG_MARKER,
                f"### ✅ CI 流水线已恢复绿灯（{ref_label} · `{sha[:8]}`）{pipe_part}",
                "",
                "- 此前失败的必选任务已全部通过，可继续评审或入队合并。",
            ]
        )
    blocks = [
        CI_DIAG_MARKER,
        f"### ❌ CI 失败原因与修复建议（{ref_label} · `{sha[:8]}`）",
        "",
        f"- **流水线**：{f'[查看完整运行日志]({pipeline_url})' if pipeline_url else '见 CI 页面'}",
    ]
    for diag in diagnostics:
        j_link = f"[`{diag['job']}`]({diag['job_url']})" if diag.get("job_url") else f"`{diag['job']}`"
        blocks.extend(
            [
                "",
                f"#### 失败任务：{j_link} — {diag['category']}",
                f"- **原因摘要**：{diag['summary']}",
                f"- **修复建议**：{diag['suggestion']}",
                "```text",
                str(diag.get("excerpt") or "")[:1400],
                "```",
            ]
        )
    blocks.append("\n_由 `ai-devkit ci diagnose` 自动提取（已脱敏，恢复绿灯后原地更新）。_")
    return "\n".join(blocks)


def render_multica_failure_addon(diagnostics: list[dict[str, Any]]) -> str:
    if not diagnostics:
        return ""
    lines = ["", "**CI 失败原因与修复建议**："]
    for diag in diagnostics[:2]:
        lines.append(f"- `{diag['job']}`（{diag['category']}）：{diag['summary']}")
        lines.append(f"  - 建议：{diag['suggestion']}")
    return "\n".join(lines)


def run_diagnose_and_post(
    cfg: DevKitConfig,
    *,
    forge: str = "auto",
    number: str = "",
    run_id: str = "",
    verdict: str = "failed",
    pipeline_url: str = "",
    dry_run: bool = False,
) -> dict[str, Any]:
    from ..forge.env import resolve_change_context

    eff_forge = cfg.detect_forge(explicit="" if forge == "auto" else forge)
    ctx = resolve_change_context(repo_root=cfg.repo_root, explicit_forge=eff_forge, env_prefix=cfg.env_prefix)
    num = str(number or ctx.get("number") or "").strip().lstrip("#!")
    sha = str(ctx.get("head_sha") or "")
    src_br = str(ctx.get("source_branch") or "")
    tgt_br = str(ctx.get("target_branch") or cfg.default_branch)

    if eff_forge == "github":
        api_url, repo, tok = cfg.resolve_github_auth()
        if not (repo and num and tok):
            return {"ok": False, "skipped": True, "reason": "Missing GitHub repo/pr/token"}
        gh = GitHubClient(repo, tok, api_url=api_url)
        diagnostics: list[dict[str, Any]] = []
        if verdict not in ("passed", "success") and run_id:
            jobs = gh.fetch_run_jobs(run_id)
            failed = [j for j in jobs if str(j.get("conclusion") or "").lower() in ("failure", "timed_out")]
            diagnostics = diagnose_failed_jobs_github(gh, failed, source_branch=src_br, target_branch=tgt_br)
        body = render_diagnostic_comment(
            ref_label=f"PR `#{num}`", sha=sha, pipeline_url=pipeline_url, verdict=verdict, diagnostics=diagnostics
        )
        if dry_run:
            return {"ok": True, "dry_run": True, "diagnostics": diagnostics, "comment": body}
        action = gh.upsert_pr_comment(num, CI_DIAG_MARKER, body)
        return {"ok": True, "action": action, "diagnostics": len(diagnostics)}

    api_url, proj, tok = cfg.resolve_gitlab_auth()
    if not (api_url and proj and num and tok):
        return {"ok": False, "skipped": True, "reason": "Missing GitLab API/project/mr/token"}
    diagnostics = []
    if verdict not in ("passed", "success") and run_id:
        jobs = gitlab_get_paginated(api_url, tok, f"projects/{proj}/pipelines/{run_id}/jobs", per_page=50, max_pages=1)
        failed = [j for j in jobs if str(j.get("status") or "").lower() == "failed"]
        diagnostics = diagnose_failed_jobs_gitlab(
            api_url, proj, failed, token=tok, source_branch=src_br, target_branch=tgt_br
        )
    body = render_diagnostic_comment(
        ref_label=f"MR `!{num}`", sha=sha, pipeline_url=pipeline_url, verdict=verdict, diagnostics=diagnostics
    )
    if dry_run:
        return {"ok": True, "dry_run": True, "diagnostics": diagnostics, "comment": body}
    notes = gitlab_get_paginated(api_url, tok, f"projects/{proj}/merge_requests/{num}/notes", max_pages=5)
    existing = next((n for n in notes if CI_DIAG_MARKER in str(n.get("body") or "")), None)
    if existing is not None:
        gitlab_request(api_url, tok, f"projects/{proj}/merge_requests/{num}/notes/{existing['id']}", method="PUT", body={"body": body})
        action = f"updated:{existing['id']}"
    else:
        created = gitlab_request(api_url, tok, f"projects/{proj}/merge_requests/{num}/notes", method="POST", body={"body": body})
        action = f"created:{created.get('id') if isinstance(created, dict) else '?'}"
    return {"ok": True, "action": action, "diagnostics": len(diagnostics)}
