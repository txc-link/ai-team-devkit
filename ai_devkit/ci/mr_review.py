"""Two-stage heterogeneous cross-model P1-only PR/MR reviewer + 30-second Human Review Cockpit.

Preserves all v1 exports (`classify_tier`, `select_heterogeneous_model`, `group_changes`,
`chunk_diff_by_file`, `call_openai_compatible_reviewer`, `render_review_cockpit`,
`upsert_gitlab_mr_note`, `run_mr_review`) while adding:
  - Unified `tier_policy` SSOT & `mr_review_context` two-stage source enrichment
  - Tamper-proof `git patch-id --stable` reuse from prior CI artifacts
  - Dual-forge GitHub & GitLab cockpit comments + inline P1 findings (`ai-devkit-inline`)
  - Structured JSON report artifact output (`cfg.review_artifact_path`)
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from typing import Any, Mapping
import urllib.request

from ..config import DevKitConfig
from ..forge.github import GitHubClient
from ..telemetry import deterministic_trace_id, emit_otel_span
from ..tier_policy import classify_files_tier
from .mr_review_context import (
    build_reviewer_extra_payload,
    build_stage1_risk_inventory,
    chat_completions_endpoint,
    match_domain_contracts,
    pack_review_chunks,
    resolve_review_budgets,
    split_diff_by_file,
    triage_large_mr_files,
)
from .review_reuse import compute_patch_id, try_reuse_completed_review, try_reuse_completed_review_github

MECHANICAL_PREFIXES = ("docs/", "tests/", ".gitlab/", ".github/", ".agents/", "tools/gates/baselines/")
MECHANICAL_SUFFIXES = (".md", ".json", ".lock", ".yaml", ".yml", ".toml", ".gitignore")
SKIP_REVIEW_BASENAMES = ("package-lock.json", "pnpm-lock.yaml", "yarn.lock", "poetry.lock", "requirements.lock")
SKIP_REVIEW_SUFFIXES = (".min.js", ".min.css", ".map", ".svg", ".png", ".jpg", ".lock")

TRAILER_MODEL_RE = re.compile(r"^AI-Author-Model:\s*([a-zA-Z0-9._-]+)", re.M | re.I)
TRAILER_WORK_RE = re.compile(r"^Work-Item:\s*(\S+)", re.M | re.I)


def _git(repo_root: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(repo_root), *args], capture_output=True, text=True)
    return proc.stdout if proc.returncode == 0 else ""


def classify_tier(cfg: DevKitConfig, files: list[str]) -> str:
    return classify_files_tier(files, cfg)


def _parse_override_map(raw: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for pair in str(raw or "").split(","):
        if "=" not in pair:
            continue
        k, _, v = pair.partition("=")
        k_s, v_s = k.strip().lower(), v.strip().lower()
        if k_s and v_s:
            out[k_s] = v_s
    return out


def normalize_model_family(name: str, overrides: Mapping[str, str] | None = None) -> str:
    """Normalize a model/harness identifier to a canonical vendor family string."""
    low = str(name or "").strip().lower()
    if not low:
        return "unknown"
    if overrides:
        for key, val in overrides.items():
            kl = str(key or "").strip().lower()
            vl = str(val or "").strip().lower()
            if kl and vl and (low == kl or kl in low):
                return normalize_model_family(vl, None)
    if any(k in low for k in ("deepseek",)):
        return "deepseek"
    if any(k in low for k in ("glm", "bigmodel", "zhipu")):
        return "zhipu"
    if any(k in low for k in ("gpt", "codex", "openai", "o1", "o3")):
        return "openai"
    if "claude" in low or "anthropic" in low:
        return "claude"
    if "gemini" in low or "google" in low:
        return "gemini"
    return low.split("-", 1)[0]


def select_heterogeneous_model(
    author_model: str,
    *,
    primary_model: str = "",
    secondary_model: str = "",
    env: Mapping[str, str] | None = None,
) -> str:
    """Guarantee cross-model review (`reviewer != author`) across model families."""
    src = env if env is not None else os.environ
    prim = primary_model or src.get("AI_REVIEW_MODEL") or src.get("AI_REVIEW_PRIMARY_MODEL") or "gpt-4.1"
    sec = secondary_model or src.get("AI_REVIEW_ALT_MODEL") or src.get("AI_REVIEW_SECONDARY_MODEL") or "claude-sonnet-4"
    overrides = _parse_override_map(src.get("AI_REVIEW_AUTHOR_FAMILY_OVERRIDES", ""))
    author_fam = normalize_model_family(author_model, overrides)
    prim_fam = normalize_model_family(prim)
    if author_fam != "unknown" and author_fam == prim_fam:
        return sec
    return prim


def select_reviewer_backend(
    cfg: DevKitConfig,
    author_model: str,
    *,
    env: Mapping[str, str] | None = None,
) -> tuple[str, str, str, str]:
    """Return `(api_base, api_key, model, family_note)` switching full alt credentials cross-family."""
    src = env if env is not None else os.environ
    prim_base = str(src.get("AI_REVIEW_API_BASE") or "").strip().rstrip("/")
    prim_key = str(src.get("AI_REVIEW_API_KEY") or "").strip()
    prim_model = str(src.get("AI_REVIEW_MODEL") or src.get("AI_REVIEW_PRIMARY_MODEL") or "deepseek-chat").strip()

    alt_base = str(src.get("AI_REVIEW_ALT_API_BASE") or "").strip().rstrip("/")
    alt_key = str(src.get("AI_REVIEW_ALT_API_KEY") or "").strip()
    alt_model = str(src.get("AI_REVIEW_ALT_MODEL") or src.get("AI_REVIEW_SECONDARY_MODEL") or "").strip()

    overrides: dict[str, str] = {
        str(k).strip().lower(): str(v).strip().lower()
        for k, v in (getattr(cfg, "review_author_family_overrides", None) or {}).items()
    }
    overrides.update(_parse_override_map(src.get("AI_REVIEW_AUTHOR_FAMILY_OVERRIDES", "")))
    author_fam = normalize_model_family(author_model, overrides)
    prim_fam = normalize_model_family(f"{prim_base} {prim_model}")

    if author_fam != "unknown" and author_fam == prim_fam:
        if alt_base and alt_key and alt_model:
            return alt_base, alt_key, alt_model, f"heterogeneous ({author_model} -> {alt_model})"
        return (
            prim_base,
            prim_key,
            prim_model,
            f"same-family fallback ({author_model} -> {prim_model}; configure AI_REVIEW_ALT_* for strict cross-family)",
        )
    return prim_base, prim_key, prim_model, f"heterogeneous ({author_model} -> {prim_model})"


def _normalize_p1_finding(item: dict[str, Any]) -> dict[str, Any]:
    out = dict(item)
    title = str(out.get("title") or "").strip()
    reason = str(out.get("reason") or "").strip()
    issue = str(out.get("issue") or "").strip()
    if not issue:
        issue = " — ".join(p for p in (title, reason) if p)
    if not title and issue:
        title = issue[:80]
    if not reason and issue:
        reason = issue
    out["issue"] = issue
    out["title"] = title
    out["reason"] = reason
    return out


def _sync_github_pr_review_labels(
    gh_client: GitHubClient,
    pr_num: int | str,
    tier: str,
    p1_findings: list[dict[str, Any]],
    status: str,
) -> dict[str, Any]:
    """Keep `tier:*` and `ai:fix-review` labels aligned with review output (respecting `ai:fixing`)."""
    try:
        pr = gh_client.get_pull_request(pr_num)
        cur = [str(lb.get("name") or "") for lb in (pr.get("labels") or []) if isinstance(lb, dict)]
        want_tier = f"tier:{tier.split('-', 1)[1]}" if "-" in tier else tier.lower()
        nxt = [lb for lb in cur if lb.lower() not in ("tier:1", "tier:2", "tier:3")]
        if want_tier in ("tier:1", "tier:2", "tier:3"):
            nxt.append(want_tier)
        low = {lb.lower() for lb in nxt}
        if p1_findings:
            if "ai:fixing" not in low and "ai:fix-review" not in low:
                nxt.append("ai:fix-review")
        elif status == "completed" and "ai:fix-review" in low:
            nxt = [lb for lb in nxt if lb.lower() != "ai:fix-review"]
        if [x.lower() for x in nxt] != [x.lower() for x in cur]:
            gh_client.req("PUT", f"repos/{gh_client.repo}/issues/{pr_num}/labels", {"labels": nxt})
            return {"updated": True, "labels": nxt}
        return {"updated": False, "labels": cur}
    except Exception as exc:
        print(f"[mr_review] WARN: failed to sync GitHub PR #{pr_num} labels: {exc}", file=sys.stderr)
        return {"updated": False, "error": str(exc)}


def group_changes(numstat_lines: list[str]) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, int]]:
    logic: list[dict[str, Any]] = []
    mechanical: list[dict[str, Any]] = []
    area_counts: dict[str, int] = {}
    for line in numstat_lines:
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        add_s, del_s, rel = parts[0], parts[1], parts[2].strip()
        added = int(add_s) if add_s.isdigit() else 0
        deleted = int(del_s) if del_s.isdigit() else 0
        area = rel.split("/", 1)[0] if "/" in rel else "(root)"
        area_counts[area] = area_counts.get(area, 0) + 1
        rec = {"path": rel, "added": added, "deleted": deleted}
        if rel.startswith(MECHANICAL_PREFIXES) or rel.endswith(MECHANICAL_SUFFIXES):
            mechanical.append(rec)
        else:
            logic.append(rec)
    return logic, mechanical, area_counts


def _should_skip_review(rel: str) -> bool:
    name = Path(rel).name
    return name in SKIP_REVIEW_BASENAMES or rel.endswith(SKIP_REVIEW_SUFFIXES)


def _file_priority(cfg: DevKitConfig, rel: str) -> int:
    low = rel.lower()
    if any(p.lower() in low for p in cfg.tier3_patterns):
        return 0
    if any(rel.startswith(pref) for pref in cfg.tier2_prefixes) and not low.endswith(".md"):
        return 1
    if low.startswith(MECHANICAL_PREFIXES) or low.endswith(MECHANICAL_SUFFIXES):
        return 3
    return 2


def chunk_diff_by_file(raw_diff: str, *, chunk_limit: int = 18000, max_chunks: int = 6) -> list[str]:
    if not raw_diff.strip():
        return []
    blocks = re.split(r"(?m)(?=^diff --git )", raw_diff)
    filtered: list[str] = []
    for blk in blocks:
        blk = blk.strip()
        if not blk:
            continue
        first = blk.splitlines()[0]
        if any(first.endswith(s) for s in SKIP_REVIEW_SUFFIXES) or any(b in first for b in SKIP_REVIEW_BASENAMES):
            continue
        filtered.append(blk)
    chunks: list[str] = []
    cur = ""
    for blk in filtered:
        if len(cur) + len(blk) + 2 > chunk_limit and cur:
            chunks.append(cur)
            cur = blk[:chunk_limit]
            if len(chunks) >= max_chunks - 1:
                break
        else:
            cur = (cur + "\n\n" + blk) if cur else blk[:chunk_limit]
    if cur and len(chunks) < max_chunks:
        chunks.append(cur)
    return chunks


def call_openai_compatible_reviewer(
    *,
    api_base: str,
    api_key: str,
    model: str,
    diff_chunk: str,
    tier: str,
    domain_prompts: list[str] | None = None,
) -> dict[str, Any]:
    domain_block = ("\n领域不变量检查：\n" + "\n".join(f"- {p}" for p in domain_prompts) + "\n") if domain_prompts else ""
    prompt = (
        "你是严格的高危缺陷评审官（仅报告可证明的 P1 阻断级漏洞/数据损坏/权限绕过/并发竞态，"
        "忽略代码风格吹毛求疵）。请只返回 JSON："
        '{"p1_findings": [{"file": "...", "line": 1, "title": "...", "reason": "...", "fix": "..."}], '
        '"tier3_questions": ["..."]}。'
        f"当前风险等级：{tier}。{domain_block}\n\nDiff 与源码上下文：\n{diff_chunk}"
    )
    endpoint = chat_completions_endpoint(api_base)
    try:
        timeout_s = max(15, int(os.environ.get("AI_REVIEW_TIMEOUT_SECONDS") or 90))
    except ValueError:
        timeout_s = 90
    payload = {
        "model": model,
        "temperature": 0.1,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": "Output valid JSON only with keys p1_findings and tier3_questions."},
            {"role": "user", "content": prompt},
        ],
        **build_reviewer_extra_payload(model),
    }
    req = urllib.request.Request(
        endpoint,
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    content = str((((data.get("choices") or [{}])[0].get("message") or {}).get("content")) or "{}")
    try:
        parsed = json.loads(content)
        if not isinstance(parsed, dict):
            return {"p1_findings": [], "tier3_questions": []}
        findings = [
            _normalize_p1_finding(item)
            for item in (parsed.get("p1_findings") or [])
            if isinstance(item, dict)
        ]
        parsed["p1_findings"] = findings
        return parsed
    except json.JSONDecodeError:
        return {"p1_findings": [], "tier3_questions": []}


def render_review_cockpit(
    cfg: DevKitConfig,
    *,
    tier: str,
    work_item: str,
    author_model: str,
    reviewer_model: str,
    logic: list[dict[str, Any]],
    mechanical: list[dict[str, Any]],
    area_counts: dict[str, int],
    p1_findings: list[dict[str, Any]],
    tier3_questions: list[str],
    status: str = "completed",
    commit_sha: str = "",
    coverage: str = "",
    cross_file_risks: list[str] | None = None,
) -> str:
    tier_label = {
        "Tier-1": "Tier-1（低风险 / 机械变更）",
        "Tier-2": "Tier-2（常规业务 / 运行时变更）",
        "Tier-3": "Tier-3（单向门 / 架构师审查）",
    }.get(tier, tier)
    impact = ", ".join(f"`{k}` ({v})" for k, v in sorted(area_counts.items())) or "无"
    total_logic_lines = sum(x["added"] for x in logic)
    sha_tag = f" sha: `{commit_sha[:8]}`" if commit_sha else ""

    lines = [
        cfg.review_marker,
        f"<!-- ai-review-meta status: `{status}` tier: `{tier}` p1: `{len(p1_findings)}`{sha_tag} -->",
        "## 30 秒人工评审驾驶舱（30-Second Human Review Cockpit）",
        "",
        "| 维度 | 结论 |",
        "| :--- | :--- |",
        f"| **Risk Tier** | **{tier_label}** |",
        f"| **Work-Item** | `{work_item}` |",
        f"| **Cross-Model Review** | `author={author_model}` → `reviewer={reviewer_model}`（status: `{status}`{f', {coverage}' if coverage else ''}） |",
        f"| **Impact Map** | {impact} |",
        f"| **P1 Blockers** | **{len(p1_findings)}** |",
        "",
        "### 逻辑变更 vs 机械变更拆分",
        f"- **逻辑/运行时文件（{len(logic)}，+{total_logic_lines} 行）**："
        + (", ".join(f"`{x['path']}` (+{x['added']}/-{x['deleted']})" for x in logic[:12]) or "无"),
        f"- **文档/测试/配置/基线文件（{len(mechanical)}）**："
        + (", ".join(f"`{x['path']}`" for x in mechanical[:10]) or "无"),
        "",
        "### 异构跨模型 P1 阻断项（P1-Only Findings）",
    ]
    if not p1_findings:
        lines.append("- Zero P1 blockers reported（未发现可证明的 P1 阻断级缺陷）。")
    else:
        for item in p1_findings[: cfg.max_inline_p1]:
            desc = str(item.get("issue") or item.get("reason") or "").strip()
            title = str(item.get("title") or "高危缺陷").strip()
            detail = desc if (not title or desc.startswith(title)) else (f"**{title}**：{desc}" if desc else f"**{title}**")
            lines.append(
                f"- **[P1]** `{item.get('file', '?')}:{item.get('line', '?')}` — {detail}（修复建议：{item.get('fix', '')}）"
            )
    if cross_file_risks:
        lines += ["", "### Stage-1 跨文件抽查提示"]
        lines.extend(f"- {risk}" for risk in cross_file_risks[:5])

    if len(logic) > cfg.large_mr_logic_files or total_logic_lines > cfg.large_mr_logic_lines:
        lines += [
            "",
            "### 协作体量提示",
            f"- **大 PR/MR 建议**：本次逻辑变更触及 **{len(logic)} 个文件（+{total_logic_lines} 行）**，"
            f"建议拆分为更小的堆叠变更（推荐 <= {cfg.large_mr_logic_files} 文件 / <= {cfg.large_mr_logic_lines} 行）。",
        ]
    if tier == "Tier-3":
        qs = tier3_questions or [
            "该 Tier-3 变更是否具备可验证的零数据损耗回滚预案？",
            "权限、认证或数据持久化边界是否保持 fail-closed，无默认降级风险？",
        ]
        lines += ["", "### Tier-3 强制反向自检问题（人工签核必填）"]
        for idx, q in enumerate(qs[:3], start=1):
            lines.append(f"{idx}. {q}")

    lines += ["", "_由 `ai-devkit ci mr-review` 自动幂等更新 — 合并仍须遵循分级人工审批边界。_"]
    return "\n".join(lines) + "\n"


def upsert_gitlab_mr_note(
    cfg: DevKitConfig,
    mr_iid: int,
    body: str,
    *,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    api, proj, tok = cfg.resolve_gitlab_auth(env)
    if not (api and proj and tok):
        return {"posted": False, "reason": "GITLAB_API_URL / PROJECT_ID / TOKEN not configured"}
    headers = {"PRIVATE-TOKEN": tok, "Content-Type": "application/json"}
    req_list = urllib.request.Request(f"{api}/projects/{proj}/merge_requests/{mr_iid}/notes?per_page=100", headers=headers)
    with urllib.request.urlopen(req_list, timeout=20) as resp:
        notes = json.loads(resp.read().decode("utf-8"))
    for note in notes if isinstance(notes, list) else []:
        if cfg.review_marker in str(note.get("body") or ""):
            req_put = urllib.request.Request(
                f"{api}/projects/{proj}/merge_requests/{mr_iid}/notes/{note['id']}",
                data=json.dumps({"body": body}).encode("utf-8"),
                method="PUT",
                headers=headers,
            )
            with urllib.request.urlopen(req_put, timeout=20) as r2:
                return {"posted": True, "action": "updated", "note_id": json.loads(r2.read().decode("utf-8")).get("id")}
    req_post = urllib.request.Request(
        f"{api}/projects/{proj}/merge_requests/{mr_iid}/notes",
        data=json.dumps({"body": body}).encode("utf-8"),
        method="POST",
        headers=headers,
    )
    with urllib.request.urlopen(req_post, timeout=20) as r2:
        return {"posted": True, "action": "created", "note_id": json.loads(r2.read().decode("utf-8")).get("id")}


def _write_review_artifact(cfg: DevKitConfig, meta: dict[str, Any], p1_findings: list[dict[str, Any]], coverage: str) -> str:
    art_path = cfg.repo_root / cfg.review_artifact_path
    art_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        **meta,
        "review": {"status": meta["status"], "p1_findings": p1_findings, "coverage": coverage},
    }
    art_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return str(art_path)


def run_mr_review(
    cfg: DevKitConfig,
    *,
    base_ref: str = "",
    mr_iid: int | None = None,
    post_comment: bool = False,
    forge: str = "auto",
    write_artifact: bool = True,
    env: Mapping[str, str] | None = None,
) -> tuple[str, dict[str, Any]]:
    src = env if env is not None else os.environ
    start_ns = time.time_ns()
    eff_forge = cfg.detect_forge(explicit="" if forge == "auto" else forge, env=src)
    resolved_base = base_ref or src.get("CI_MERGE_REQUEST_DIFF_BASE_SHA") or src.get("GITHUB_PR_BASE_SHA") or f"origin/{cfg.default_branch}"
    numstat = _git(cfg.repo_root, "diff", "--numstat", f"{resolved_base}...HEAD")
    raw_diff = _git(cfg.repo_root, "diff", f"{resolved_base}...HEAD")
    log_txt = _git(cfg.repo_root, "log", "-n", "10", "--format=%B", f"{resolved_base}..HEAD")
    if not log_txt.strip():
        log_txt = _git(cfg.repo_root, "log", "-n", "1", "--format=%B", "HEAD")
    pr_body = str(src.get("GITHUB_PR_BODY") or src.get("CI_MERGE_REQUEST_DESCRIPTION") or "")
    combined_meta = f"{log_txt}\n{pr_body}"
    commit_sha = _git(cfg.repo_root, "rev-parse", "HEAD").strip()
    patch_id = compute_patch_id(cfg.repo_root, resolved_base) if commit_sha else ""

    m_model = TRAILER_MODEL_RE.search(combined_meta)
    m_work = TRAILER_WORK_RE.search(combined_meta)
    author_model = m_model.group(1) if m_model else "unknown"
    work_item = m_work.group(1) if m_work else "ADHOC"

    logic, mechanical, area_counts = group_changes(numstat.splitlines())
    all_files = [x["path"] for x in logic + mechanical]
    tier = classify_tier(cfg, all_files)
    api_base, api_key, reviewer_model, family_note = select_reviewer_backend(cfg, author_model, env=src)
    alt_base = str(src.get("AI_REVIEW_ALT_API_BASE") or "").strip().rstrip("/")
    alt_key = str(src.get("AI_REVIEW_ALT_API_KEY") or "").strip()
    alt_model = str(src.get("AI_REVIEW_ALT_MODEL") or src.get("AI_REVIEW_SECONDARY_MODEL") or "").strip()
    p1_findings: list[dict[str, Any]] = []
    tier3_questions: list[str] = []
    cross_file_risks: list[str] = []
    coverage = "deterministic"
    status = "completed"

    reused: dict[str, Any] | None = None
    gh_client: GitHubClient | None = None
    if eff_forge == "github":
        gh_api, gh_repo, gh_tok = cfg.resolve_github_auth(src)
        if gh_repo and gh_tok:
            gh_client = GitHubClient(gh_repo, gh_tok, api_url=gh_api)
            src_br = str(src.get("GITHUB_HEAD_REF") or "")
            if patch_id and src_br:
                reused = try_reuse_completed_review_github(gh_client, source_branch=src_br, patch_id=patch_id, tier=tier)
    elif mr_iid and patch_id:
        gl_api, gl_proj, gl_tok = cfg.resolve_gitlab_auth(src)
        if gl_api and gl_proj and gl_tok:
            reused = try_reuse_completed_review(
                api_url=gl_api, project_id=gl_proj, mr_iid=str(mr_iid), token=gl_tok,
                patch_id=patch_id, tier=tier, artifact_path=cfg.review_artifact_path,
            )

    if reused is not None:
        p1_findings = []
        coverage = str(reused.get("coverage") or "patch-id reused")
    elif api_base and api_key and raw_diff.strip():
        chunk_chars, max_chunks = resolve_review_budgets(reviewer_model)
        file_diffs = split_diff_by_file(raw_diff)
        inventory = build_stage1_risk_inventory(
            file_diffs, priority_fn=lambda p: _file_priority(cfg, p), skip_fn=_should_skip_review
        )
        preferred, cross_file_risks = triage_large_mr_files(
            api_base, api_key, reviewer_model, tier, inventory, project_name=cfg.project_name
        )
        packed, omitted = pack_review_chunks(
            file_diffs,
            chunk_limit=chunk_chars,
            max_chunks=max_chunks,
            skip_fn=_should_skip_review,
            repo_root=cfg.repo_root,
            preferred_order=preferred,
            weight_fn=lambda p: 2 if _file_priority(cfg, p) <= 1 else 1,
        )
        domain_prompts = match_domain_contracts(cfg, all_files)
        can_failover = bool(alt_base and alt_key and alt_model and (alt_base, alt_model) != (api_base, reviewer_model))
        used_failover = False
        for chunk in packed:
            try:
                res = call_openai_compatible_reviewer(
                    api_base=api_base, api_key=api_key, model=reviewer_model,
                    diff_chunk=chunk["diff"], tier=tier, domain_prompts=domain_prompts,
                )
                p1_findings.extend(_normalize_p1_finding(x) for x in (res.get("p1_findings") or []) if isinstance(x, dict))
                tier3_questions.extend(str(q) for q in (res.get("tier3_questions") or []) if str(q).strip())
            except Exception as exc:
                print(f"[mr_review] WARN: reviewer chunk {chunk.get('index', '?')} failed on {reviewer_model}: {exc}", file=sys.stderr)
                if can_failover:
                    try:
                        res = call_openai_compatible_reviewer(
                            api_base=alt_base, api_key=alt_key, model=alt_model,
                            diff_chunk=chunk["diff"], tier=tier, domain_prompts=domain_prompts,
                        )
                        p1_findings.extend(_normalize_p1_finding(x) for x in (res.get("p1_findings") or []) if isinstance(x, dict))
                        tier3_questions.extend(str(q) for q in (res.get("tier3_questions") or []) if str(q).strip())
                        used_failover = True
                        continue
                    except Exception as exc2:
                        print(f"[mr_review] WARN: alt failover chunk {chunk.get('index', '?')} failed on {alt_model}: {exc2}", file=sys.stderr)
                status = "partial_llm_error"
        if used_failover:
            reviewer_model = alt_model
            family_note = f"alt-failover ({author_model} -> {alt_model})"
        coverage = f"{len(packed)} chunk(s), {len(omitted)} omitted"

    markdown = render_review_cockpit(
        cfg, tier=tier, work_item=work_item, author_model=author_model, reviewer_model=reviewer_model,
        logic=logic, mechanical=mechanical, area_counts=area_counts, p1_findings=p1_findings,
        tier3_questions=tier3_questions, status=status, commit_sha=commit_sha, coverage=coverage,
        cross_file_risks=cross_file_risks,
    )
    meta: dict[str, Any] = {
        "forge": eff_forge, "tier": tier, "work_item": work_item, "author_model": author_model,
        "reviewer_model": reviewer_model, "family_note": family_note, "commit_sha": commit_sha, "patch_id": patch_id,
        "p1_count": len(p1_findings), "status": status, "coverage": coverage, "reused": reused is not None,
    }
    if write_artifact:
        meta["artifact_path"] = _write_review_artifact(cfg, meta, p1_findings, coverage)
    repo_or_proj = cfg.github_repo or cfg.gitlab_project_id or cfg.project_name
    meta["telemetry"] = emit_otel_span(
        name="ai_devkit.mr_review",
        trace_id=deterministic_trace_id(repo_or_proj, mr_iid or 0, commit_sha),
        attributes={
            "tier": tier, "author_model": author_model, "reviewer_model": reviewer_model,
            "p1_count": len(p1_findings), "status": status, "reused": reused is not None, "forge": eff_forge,
        },
        start_ns=start_ns,
        tags=[eff_forge, tier],
        cfg=cfg,
        env=src,
    )
    if post_comment and mr_iid:
        if eff_forge == "github" and gh_client is not None:
            meta["github_comment"] = gh_client.upsert_pr_comment(mr_iid, cfg.review_marker, markdown)
            if p1_findings:
                meta["inline_posted"] = gh_client.post_inline_p1_comments(
                    mr_iid, commit_sha, p1_findings, marker_prefix="ai-devkit-inline", max_inline=cfg.max_inline_p1
                )
            meta["label_sync"] = _sync_github_pr_review_labels(gh_client, mr_iid, tier, p1_findings, status)
        elif eff_forge == "gitlab":
            meta["gitlab_note"] = upsert_gitlab_mr_note(cfg, mr_iid, markdown, env=src)
    return markdown, meta
