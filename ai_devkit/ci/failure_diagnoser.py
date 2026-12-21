"""Dual-forge CI failure log extractor, secret scrubber & Chinese repair advisor."""
from __future__ import annotations

import os
import re
from typing import Any, Mapping

from ..config import DevKitConfig
from ..forge.env import append_github_step_summary, resolve_change_context
from ..forge.github import GitHubClient
from ..forge.gitlab import gitlab_get_paginated, gitlab_get_text, gitlab_request

CI_DIAG_MARKER = "<!-- ai-devkit-ci-diagnostic -->"
DEFAULT_IGNORE_JOB_PREFIXES: tuple[str, ...] = (
    "pr-ai-review",
    "mr-ai-review",
    "frontend-browser-smoke",
    "ci-diagnostic-and-notify",
    "multica-notify",
    "publish-images",
    "ai-autofix-generate",
)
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


_TEARDOWN_NOISE_RE = re.compile(
    r"(?:Post job cleanup|Stop containers|Complete job|Cleaning up orphan processes|"
    r"Post Run |docker stop|docker rm|database system is shut down|"
    r"received fast shutdown request|aborting any active transactions|"
    r"background worker|shutting down|PostgreSQL init process)",
    re.I,
)
_FAILURE_ANCHOR_RE = re.compile(
    r"(?:short test summary info|=== FAILURES ===|=== ERRORS ===|\[AGENT_REPAIR\]|"
    r"\[conflict-preflight\] FAIL-FAST|^(?:FAILED |ERROR )|AssertionError|"
    r"Traceback \(most recent call last\):|gitleaks|leaks found|"
    r"freeze_golden_contracts|Type error:|Failed to compile|"
    r"Failed to CreateArtifact|ECONNRESET|UNEXPECTED_EOF_WHILE_READING|"
    r"ETIMEDOUT|Connection reset by peer)",
    re.I,
)
_TRANSIENT_RUNNER_RE = re.compile(
    r"(?:ECONNRESET|Failed to CreateArtifact|UNEXPECTED_EOF_WHILE_READING|ETIMEDOUT|Connection reset by peer)",
    re.I,
)
_GH_TIMESTAMP_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z\s+")
_GL_TIMESTAMP_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z\s+[0-9A-Za-z]{2}[OE+]\s?")


def _clean_lines(trace: str) -> list[str]:
    cleaned = scrub_secrets(trace)
    lines: list[str] = []
    for raw in cleaned.splitlines():
        ln = raw.rstrip()
        if not ln.strip():
            continue
        ln = _GL_TIMESTAMP_RE.sub("", ln)
        ln = _GH_TIMESTAMP_RE.sub("", ln)
        ln = ln.strip()
        if not ln or ln.startswith(("##[group]", "##[endgroup]")):
            continue
        if ln.startswith("##[error]"):
            ln = ln[len("##[error]") :].strip()
        if ln:
            lines.append(ln)
    return lines


def extract_relevant_log_window(trace: str, *, max_chars: int = 24576) -> str:
    """Drop post-failure teardown noise and focus on the last high-signal failure block(s)."""
    cleaned = _clean_lines(trace)
    if not cleaned:
        return ""
    kept = [ln for ln in cleaned if not _TEARDOWN_NOISE_RE.search(ln)] or cleaned
    anchors = [i for i, ln in enumerate(kept) if _FAILURE_ANCHOR_RE.search(ln)]
    if anchors:
        summary_starts = [
            i for i in anchors if re.search(r"(?:=== FAILURES ===|=== ERRORS ===|short test summary info|\[AGENT_REPAIR\]|\[conflict-preflight\] FAIL-FAST)", kept[i], re.I)
        ]
        if summary_starts:
            start_idx = max(0, summary_starts[0] - 2)
            tail_block = "\n".join(kept[start_idx:])
            if len(tail_block) <= max_chars:
                return tail_block
        selected: set[int] = set()
        used_chars = 0
        for idx in reversed(anchors):
            lo, hi = max(0, idx - 4), min(len(kept), idx + 12)
            new_idxs = [j for j in range(lo, hi) if j not in selected]
            add_chars = sum(len(kept[j]) + 1 for j in new_idxs)
            if selected and used_chars + add_chars > max_chars:
                continue
            selected.update(new_idxs)
            used_chars += add_chars
            if used_chars >= max_chars:
                break
        if selected:
            return "\n".join(kept[j] for j in sorted(selected))[-max_chars:]
    return "\n".join(kept)[-max_chars:]


def classify_and_extract_job_failure(
    job_name: str,
    trace: str,
    *,
    job_url: str = "",
    source_branch: str = "",
    target_branch: str = "main",
) -> dict[str, Any]:
    """Classify a failed CI job trace into Chinese category, concise excerpt, and exact repair command."""
    lines = _clean_lines(extract_relevant_log_window(trace))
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

    if "freeze_golden_contracts" in blob and "FAIL" in blob:
        drift = [
            ln
            for ln in lines
            if "freeze_golden_contracts" in ln or "removed" in ln.lower() or "drift" in ln.lower()
        ][:12]
        return {
            "job": job_name,
            "job_url": job_url,
            "category": "黄金契约漂移",
            "summary": "公开路由或 Schema 契约发生破坏性漂移",
            "excerpt": "\n".join(drift) or "\n".join(lines[-10:]),
            "suggestion": "本机核对移除的路由/字段并运行黄金契约校验命令，补齐向后兼容层后再推送。",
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
        err_tail = [
            ln
            for ln in lines
            if re.search(r"^(?:=== (?:FAILURES|ERRORS|short test summary info)|FAILED |ERROR |E\s+|>\s+)", ln.strip())
        ][:20]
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

    if _TRANSIENT_RUNNER_RE.search(blob):
        net_lines = [ln for ln in lines if _TRANSIENT_RUNNER_RE.search(ln)][:12]
        return {
            "job": job_name,
            "job_url": job_url,
            "category": "瞬态 Runner/网络抖动（建议重跑）",
            "summary": net_lines[-1][:140] if net_lines else "Runner 或网络出现瞬态中断",
            "excerpt": "\n".join(net_lines) or "\n".join(lines[-12:]),
            "suggestion": "疑似瞬态网络/Runner 抖动，可执行 `gh run rerun <run_id> --failed` 重跑失败任务。",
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
    token: str = "",
    job_token: str = "",
    source_branch: str = "",
    target_branch: str = "main",
    max_jobs: int = 3,
) -> list[dict[str, Any]]:
    if not (api_url and project_id and failed_jobs and (token or job_token)):
        return []
    results: list[dict[str, Any]] = []
    for job in failed_jobs[:max_jobs]:
        jid = job.get("id")
        name = str(job.get("name") or "unknown")
        jurl = str(job.get("web_url") or "")
        trace = ""
        if jid:
            try:
                trace = gitlab_get_text(
                    api_url,
                    token,
                    f"projects/{project_id}/jobs/{jid}/trace",
                    job_token=job_token,
                    timeout=12,
                    tail_chars=262144,
                )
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
                trace = client.fetch_job_log_tail(jid, max_bytes=262144)
            except Exception as exc:
                trace = f"(log fetch failed: {exc})"
        results.append(
            classify_and_extract_job_failure(
                name, trace, job_url=jurl, source_branch=source_branch, target_branch=target_branch
            )
        )
    return results


def upsert_gitlab_diagnostic_note(
    api_url: str,
    project_id: str,
    mr_iid: str | int,
    token: str,
    body: str,
    *,
    marker: str = "",
    only_if_exists: bool = False,
) -> str:
    """Create, update, or skip an idempotent GitLab MR diagnostic note."""
    mr_s = str(mr_iid or "").strip().lstrip("!")
    if not (api_url and project_id and mr_s and token):
        return "skipped_no_creds"
    eff_marker = marker or CI_DIAG_MARKER
    notes = gitlab_get_paginated(api_url, token, f"projects/{project_id}/merge_requests/{mr_s}/notes", max_pages=5)
    existing = next((n for n in notes if eff_marker in str(n.get("body") or "")), None)
    if existing is not None:
        if str(existing.get("body") or "").strip() == body.strip():
            return "unchanged"
        gitlab_request(
            api_url,
            token,
            f"projects/{project_id}/merge_requests/{mr_s}/notes/{existing['id']}",
            method="PUT",
            body={"body": body},
        )
        return f"updated:{existing['id']}"
    if only_if_exists:
        return "noop_clean"
    created = gitlab_request(
        api_url,
        token,
        f"projects/{project_id}/merge_requests/{mr_s}/notes",
        method="POST",
        body={"body": body},
    )
    return f"created:{created.get('id') if isinstance(created, dict) else '?'}"


def render_diagnostic_comment(
    *,
    ref_label: str,
    sha: str,
    pipeline_url: str,
    verdict: str,
    diagnostics: list[dict[str, Any]],
    marker: str = "",
) -> str:
    eff_marker = marker or CI_DIAG_MARKER
    if verdict in ("passed", "success"):
        pipe_part = f"（[查看流水线]({pipeline_url})）" if pipeline_url else ""
        return "\n".join(
            [
                eff_marker,
                f"### ✅ CI 流水线已恢复绿灯（{ref_label} · `{sha[:8]}`）{pipe_part}",
                "",
                "- 此前失败的必选任务已全部通过，可继续评审或入队合并。",
            ]
        )
    blocks = [
        eff_marker,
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


def _classify_github_run_jobs(
    jobs: list[dict[str, Any]], ignore_prefixes: tuple[str, ...]
) -> tuple[str, list[dict[str, Any]]]:
    failed: list[dict[str, Any]] = []
    running = 0
    passed = 0
    for j in jobs:
        if not isinstance(j, dict):
            continue
        name = str(j.get("name") or "")
        if any(name.lower().startswith(p.lower()) for p in ignore_prefixes):
            continue
        st = str(j.get("status") or "").lower()
        conc = str(j.get("conclusion") or "").lower()
        if st != "completed":
            running += 1
        elif conc in ("success", "neutral", "skipped"):
            passed += 1
        elif conc in ("failure", "timed_out", "cancelled", "startup_failure"):
            failed.append(j)
    if failed:
        return "failed", failed
    if running:
        return "running", []
    if passed > 0:
        return "passed", []
    return "unknown", []


def _classify_gitlab_pipeline_jobs(
    jobs: list[dict[str, Any]], ignore_prefixes: tuple[str, ...]
) -> tuple[str, list[dict[str, Any]]]:
    latest_by_name: dict[str, dict[str, Any]] = {}
    for j in jobs:
        if not isinstance(j, dict):
            continue
        name = str(j.get("name") or "")
        if not name or any(name.lower().startswith(p.lower()) for p in ignore_prefixes):
            continue
        prev = latest_by_name.get(name)
        if prev is None or int(j.get("id") or 0) > int(prev.get("id") or 0):
            latest_by_name[name] = j
    failed: list[dict[str, Any]] = []
    running = 0
    passed = 0
    for j in latest_by_name.values():
        if j.get("allow_failure"):
            continue
        st = str(j.get("status") or "").lower()
        if st in ("failed", "canceled"):
            failed.append(j)
        elif st in ("running", "pending", "created"):
            running += 1
        elif st == "success":
            passed += 1
    if failed:
        failed.sort(key=lambda item: str(item.get("name") or ""))
        return "failed", failed
    if running:
        return "running", []
    if passed > 0:
        return "passed", []
    return "unknown", []


def run_diagnose_and_post(
    cfg: DevKitConfig,
    *,
    forge: str = "auto",
    number: str = "",
    run_id: str = "",
    verdict: str = "auto",
    pipeline_url: str = "",
    repo_slug: str = "",
    project_id: str = "",
    api_url: str = "",
    only_if_exists_on_pass: bool = True,
    ignore_prefixes: tuple[str, ...] = DEFAULT_IGNORE_JOB_PREFIXES,
    marker: str = "",
    dry_run: bool = False,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    src = env if env is not None else os.environ
    eff_forge = cfg.detect_forge(explicit="" if forge == "auto" else forge, env=src)
    ctx = resolve_change_context(repo_root=cfg.repo_root, explicit_forge=eff_forge, env=src, env_prefix=cfg.env_prefix)
    num = str(number or ctx.get("number") or "").strip().lstrip("#!")
    sha = str(ctx.get("head_sha") or "")
    src_br = str(ctx.get("source_branch") or "")
    tgt_br = str(ctx.get("target_branch") or cfg.default_branch)
    eff_marker = marker or getattr(cfg, "diag_marker", "") or CI_DIAG_MARKER
    eff_verdict = str(verdict or "auto").strip().lower()
    is_auto = eff_verdict in ("auto", "")

    if eff_forge == "github":
        cfg_api, cfg_repo, tok = cfg.resolve_github_auth(src)
        eff_api = (api_url or cfg_api).rstrip("/")
        eff_repo = (repo_slug or cfg_repo).strip("/")
        eff_run_id = str(run_id or src.get("GITHUB_RUN_ID") or "").strip()
        eff_pipe_url = pipeline_url or (
            f"{str(src.get('GITHUB_SERVER_URL') or 'https://github.com').rstrip('/')}/{eff_repo}/actions/runs/{eff_run_id}"
            if (eff_repo and eff_run_id)
            else ""
        )
        if not (eff_repo and num and tok):
            return {"ok": False, "skipped": True, "reason": "Missing GitHub repo/pr/token"}
        gh = GitHubClient(eff_repo, tok, api_url=eff_api)
        diagnostics: list[dict[str, Any]] = []
        if is_auto and eff_run_id:
            jobs = gh.fetch_run_jobs(eff_run_id)
            eff_verdict, failed = _classify_github_run_jobs(jobs, ignore_prefixes)
            if eff_verdict == "running":
                return {"ok": True, "verdict": "running", "action": "skipped_running"}
            if eff_verdict == "unknown":
                return {"ok": True, "verdict": "unknown", "action": "skipped_empty"}
            if eff_verdict == "failed":
                diagnostics = diagnose_failed_jobs_github(gh, failed, source_branch=src_br, target_branch=tgt_br)
        else:
            if is_auto:
                eff_verdict = "failed"
            if eff_verdict not in ("passed", "success") and eff_run_id:
                jobs = gh.fetch_run_jobs(eff_run_id)
                failed = [j for j in jobs if str(j.get("conclusion") or "").lower() in ("failure", "timed_out")]
                diagnostics = diagnose_failed_jobs_github(gh, failed, source_branch=src_br, target_branch=tgt_br)
        body = render_diagnostic_comment(
            ref_label=f"PR `#{num}`",
            sha=sha,
            pipeline_url=eff_pipe_url,
            verdict=eff_verdict,
            diagnostics=diagnostics,
            marker=eff_marker,
        )
        append_github_step_summary(body, env=src)
        if dry_run:
            return {"ok": True, "dry_run": True, "verdict": eff_verdict, "diagnostics": diagnostics, "comment": body}
        if eff_verdict in ("passed", "success") and only_if_exists_on_pass:
            existing = next(
                (c for c in gh.list_issue_comments(num) if eff_marker in str(c.get("body") or "")),
                None,
            )
            if existing is None:
                return {"ok": True, "verdict": eff_verdict, "action": "noop_clean", "diagnostics": 0}
        action = gh.upsert_pr_comment(num, eff_marker, body)
        return {"ok": True, "verdict": eff_verdict, "action": action, "diagnostics": len(diagnostics)}

    cfg_api, cfg_proj, tok = cfg.resolve_gitlab_auth(src)
    eff_api = (api_url or cfg_api).rstrip("/")
    eff_proj = str(project_id or cfg_proj).strip()
    job_tok = str(src.get("CI_JOB_TOKEN") or "").strip()
    eff_run_id = str(run_id or src.get("CI_PIPELINE_ID") or "").strip()
    eff_pipe_url = pipeline_url or str(src.get("CI_PIPELINE_URL") or "").strip()
    if not (eff_api and eff_proj and num and (tok or job_tok)):
        return {"ok": False, "skipped": True, "reason": "Missing GitLab API/project/mr/token"}
    diagnostics = []
    if is_auto and eff_run_id:
        jobs = gitlab_get_paginated(
            eff_api, tok, f"projects/{eff_proj}/pipelines/{eff_run_id}/jobs", per_page=100, max_pages=2, job_token=job_tok
        )
        eff_verdict, failed = _classify_gitlab_pipeline_jobs(jobs, ignore_prefixes)
        if eff_verdict == "running":
            return {"ok": True, "verdict": "running", "action": "skipped_running"}
        if eff_verdict == "unknown":
            return {"ok": True, "verdict": "unknown", "action": "skipped_empty"}
        if eff_verdict == "failed":
            diagnostics = diagnose_failed_jobs_gitlab(
                eff_api, eff_proj, failed, token=tok, job_token=job_tok, source_branch=src_br, target_branch=tgt_br
            )
    else:
        if is_auto:
            eff_verdict = "failed"
        if eff_verdict not in ("passed", "success") and eff_run_id:
            jobs = gitlab_get_paginated(
                eff_api, tok, f"projects/{eff_proj}/pipelines/{eff_run_id}/jobs", per_page=50, max_pages=1, job_token=job_tok
            )
            failed = [j for j in jobs if str(j.get("status") or "").lower() == "failed"]
            diagnostics = diagnose_failed_jobs_gitlab(
                eff_api, eff_proj, failed, token=tok, job_token=job_tok, source_branch=src_br, target_branch=tgt_br
            )
    body = render_diagnostic_comment(
        ref_label=f"MR `!{num}`",
        sha=sha,
        pipeline_url=eff_pipe_url,
        verdict=eff_verdict,
        diagnostics=diagnostics,
        marker=eff_marker,
    )
    if dry_run:
        return {"ok": True, "dry_run": True, "verdict": eff_verdict, "diagnostics": diagnostics, "comment": body}
    if not tok:
        return {"ok": True, "verdict": eff_verdict, "action": "skipped_no_token", "diagnostics": len(diagnostics)}
    action = upsert_gitlab_diagnostic_note(
        eff_api,
        eff_proj,
        num,
        tok,
        body,
        marker=eff_marker,
        only_if_exists=(eff_verdict in ("passed", "success") and only_if_exists_on_pass),
    )
    return {"ok": True, "verdict": eff_verdict, "action": action, "diagnostics": len(diagnostics)}
