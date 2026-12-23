"""Diff grouping, chunking, cockpit markdown rendering, and review artifact writer (stdlib-only)."""
from __future__ import annotations

import fnmatch
import json
from pathlib import Path
import posixpath
import re
from typing import Any, Callable, Iterable

from ..config import DevKitConfig
from ..tier_policy import is_test_or_doc_path, is_tier3_file

MECHANICAL_PREFIXES = ("docs/", "tests/", ".gitlab/", ".github/", ".agents/", "tools/gates/baselines/")
MECHANICAL_SUFFIXES = (".md", ".json", ".lock", ".yaml", ".yml", ".toml", ".gitignore")
SKIP_REVIEW_BASENAMES = ("package-lock.json", "pnpm-lock.yaml", "yarn.lock", "poetry.lock", "requirements.lock")
SKIP_REVIEW_SUFFIXES = (".min.js", ".min.css", ".map", ".svg", ".png", ".jpg", ".lock")
_OVERLY_BROAD_SKIP_PATTERNS = frozenset({"", ".", "*", "**", "*/*", "**/*", "*/**", "**/**"})


def _norm_rel_path(raw: str) -> str:
    cleaned = str(raw or "").strip().strip('"').replace("\\", "/")
    trailing_slash = cleaned.endswith("/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    cleaned = cleaned.lstrip("/")
    if not cleaned:
        return ""
    if ".." in cleaned.split("/"):
        return ""
    norm = posixpath.normpath(cleaned)
    if norm in ("", ".", "..") or norm.startswith("../"):
        return ""
    return f"{norm}/" if trailing_slash else norm


def _is_overly_broad_skip_pattern(pat: str) -> bool:
    norm = _norm_rel_path(pat).strip("/")
    return norm in _OVERLY_BROAD_SKIP_PATTERNS or bool(re.fullmatch(r"[\*/]+", norm))


def _matches_skip_pattern(rel: str, pattern: str) -> bool:
    norm_rel = _norm_rel_path(rel).rstrip("/")
    norm_pat = _norm_rel_path(pattern)
    if not norm_rel or not norm_pat or _is_overly_broad_skip_pattern(norm_pat):
        return False
    if norm_pat.endswith("/"):
        return norm_rel.startswith(norm_pat)
    if any(ch in norm_pat for ch in ("*", "?", "[")):
        return fnmatch.fnmatch(norm_rel, norm_pat)
    return norm_rel == norm_pat or norm_rel.startswith(norm_pat + "/")


def group_changes(
    numstat_lines: list[str],
    *,
    skip_paths: Iterable[str] = (),
    skip_fn: Callable[[str], bool] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, int]]:
    logic: list[dict[str, Any]] = []
    mechanical: list[dict[str, Any]] = []
    area_counts: dict[str, int] = {}
    extra_skips = tuple(skip_paths or ())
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
        is_skipped = skip_fn(rel) if skip_fn is not None else (bool(extra_skips) and _should_skip_review(rel, extra_skips))
        if is_skipped or is_test_or_doc_path(rel) or rel.startswith(MECHANICAL_PREFIXES) or rel.endswith(MECHANICAL_SUFFIXES):
            mechanical.append(rec)
        else:
            logic.append(rec)
    return logic, mechanical, area_counts


def _should_skip_review(rel: str, skip_paths: Iterable[str] = ()) -> bool:
    norm = _norm_rel_path(rel).rstrip("/")
    if not norm:
        return False
    name = Path(norm).name
    if name in SKIP_REVIEW_BASENAMES or norm.endswith(SKIP_REVIEW_SUFFIXES):
        return True
    return any(_matches_skip_pattern(norm, pat) for pat in (skip_paths or ()))


def build_skip_review_fn(cfg: DevKitConfig) -> Callable[[str], bool]:
    """Return a skip predicate honoring `cfg.review_skip_paths` while never blinding Tier-3/judge paths."""
    extra = tuple(
        pat for pat in (getattr(cfg, "review_skip_paths", None) or ())
        if not _is_overly_broad_skip_pattern(pat)
    )
    if not extra:
        return _should_skip_review
    judge_paths = tuple(getattr(cfg, "immutable_judge_paths", None) or ())

    def _skip(rel: str) -> bool:
        norm = _norm_rel_path(rel).rstrip("/")
        if not norm:
            return False
        name = Path(norm).name
        if name in SKIP_REVIEW_BASENAMES or norm.endswith(SKIP_REVIEW_SUFFIXES):
            return True
        if any(_matches_skip_pattern(norm, pat) for pat in extra):
            if is_tier3_file(norm, cfg) or any(_matches_skip_pattern(norm, jp) for jp in judge_paths):
                return False
            return True
        return False

    return _skip


def _file_priority(cfg: DevKitConfig, rel: str) -> int:
    low = rel.lower()
    if any(p.lower() in low for p in cfg.tier3_patterns):
        return 0
    if any(rel.startswith(pref) for pref in cfg.tier2_prefixes) and not low.endswith(".md"):
        return 1
    if low.startswith(MECHANICAL_PREFIXES) or low.endswith(MECHANICAL_SUFFIXES):
        return 3
    return 2


def chunk_diff_by_file(
    raw_diff: str,
    *,
    chunk_limit: int = 18000,
    max_chunks: int = 6,
    skip_paths: Iterable[str] = (),
) -> list[str]:
    if not raw_diff.strip():
        return []
    blocks = re.split(r"(?m)(?=^diff --git )", raw_diff)
    filtered: list[str] = []
    extra_skips = tuple(skip_paths or ())
    for blk in blocks:
        blk = blk.strip()
        if not blk:
            continue
        first = blk.splitlines()[0]
        match = re.search(r" b/(.+)$", first)
        rel = match.group(1).strip() if match else first
        if _should_skip_review(rel, extra_skips):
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
    tier_reasons: list[str] | None = None,
    spot_checks: list[str] | None = None,
    overlaps: list[dict[str, Any]] | None = None,
    forge: str = "gitlab",
    delta_summary: str = "",
    scope_summary: str = "",
    previous_p1_closed: int | None = None,
) -> str:
    tier_label = {
        "Tier-1": "Tier-1（低风险 / 机械变更）",
        "Tier-2": "Tier-2（常规业务 / 运行时变更）",
        "Tier-3": "Tier-3（单向门 / 架构师审查）",
    }.get(tier, tier)
    tier_cell = f"**{tier_label}**" + (f" — {', '.join(tier_reasons[:2])}" if tier_reasons else "")
    impact = ", ".join(f"`{k}` ({v})" for k, v in sorted(area_counts.items())) or "无"
    total_logic_lines = sum(x["added"] for x in logic)
    total_logic_del = sum(x["deleted"] for x in logic)
    sha_tag = f" sha: `{commit_sha[:8]}`" if commit_sha else ""
    is_gh = forge == "github"
    req_word = "PR" if is_gh else "MR"
    delta_cell = delta_summary or f"`+{total_logic_lines}/-{total_logic_del}` · 影响：{impact}"
    if scope_summary:
        delta_cell += f" · Scope: {scope_summary}"
    closed_tag = f"（已闭环 **{previous_p1_closed}** 项历史 P1）" if previous_p1_closed else ""

    lines = [
        cfg.review_marker,
        f"<!-- ai-review-meta status: `{status}` tier: `{tier}` p1: `{len(p1_findings)}`{sha_tag} -->",
        "## 30 秒人工评审驾驶舱（Cockpit v2）",
        "| 维度 | 结论 |",
        "| :--- | :--- |",
        f"| **Risk Tier & Work-Item** | {tier_cell} · `{work_item}` |",
        f"| **Cross-Model Review** | `author={author_model}` → `reviewer={reviewer_model}`（status: `{status}`{f', {coverage}' if coverage else ''}） |",
        f"| **P1 Blockers** | **{len(p1_findings)}**{closed_tag} |",
        f"| **Delta & Scope** | {delta_cell} |",
        "",
    ]
    if not p1_findings and status != "completed":
        lines.append(f"⚠️ AI 评审未完整完成（status: `{status}`），已按 fail-closed 阻断自动合入，请重试或人工复核。")
    elif not p1_findings:
        cta = (
            "CI 全绿后可 Approve、👍、评论 `/enqueue` 或贴 `mq:ready` 入队。"
            if is_gh
            else "CI 全绿后可点 👍 或贴 `mq:ready` 进入串行 FF 合并队列。"
        )
        lines.append(f"✅ Zero P1 blockers reported（未发现可证明的 P1 阻断级缺陷）。**下一步放行**：{cta}")
    else:
        for item in p1_findings[: cfg.max_inline_p1]:
            desc = str(item.get("issue") or item.get("reason") or "").strip()
            title = str(item.get("title") or "高危缺陷").strip()
            detail = desc if (not title or desc.startswith(title)) else (f"**{title}**：{desc}" if desc else f"**{title}**")
            lines.append(f"- **[P1]** `{item.get('file', '?')}:{item.get('line', '?')}` — {detail}（修复：{item.get('fix', '')}）")
        fix_flag = "--forge github --pr <NUM>" if is_gh else "--forge gitlab --mr <IID>"
        lines.append(f"- **一键核查与修复**：贴 `ai:fix-review` 或运行 `ai-devkit ci fix-dispatch {fix_flag}`。")

    if tier == "Tier-3":
        qs = tier3_questions or [
            "该 Tier-3 变更是否具备可验证的零数据损耗回滚预案？",
            "权限、认证或数据持久化边界是否保持 fail-closed，无默认降级风险？",
        ]
        lines += ["", "**Tier-3 人工签核必答**：" + " / ".join(f"{idx}. {q}" for idx, q in enumerate(qs[:3], start=1))]

    detail_lines = [
        f"- **逻辑/运行时文件（{len(logic)}，+{total_logic_lines}/-{total_logic_del} 行）**："
        + (", ".join(f"`{x['path']}` (+{x['added']}/-{x['deleted']})" for x in logic[:12]) or "无"),
        f"- **文档/测试/配置/基线文件（{len(mechanical)}）**："
        + (", ".join(f"`{x['path']}`" for x in mechanical[:10]) or "无"),
    ]
    if cross_file_risks:
        detail_lines += ["", "### Stage-1 跨文件抽查提示", *(f"- {risk}" for risk in cross_file_risks[:5])]
    if spot_checks:
        detail_lines += ["", "### 建议人工抽查项（非 P1 阻断）", *(f"- {item}" for item in spot_checks[:10])]
    advisories: list[str] = []
    if len(logic) > cfg.large_mr_logic_files or total_logic_lines > cfg.large_mr_logic_lines:
        advisories.append(
            f"- **大 {req_word} 建议**：逻辑变更 **{len(logic)} 个文件（+{total_logic_lines} 行）**，"
            f"建议拆分（推荐 <= {cfg.large_mr_logic_files} 文件 / <= {cfg.large_mr_logic_lines} 行）。"
        )
    for ov in (overlaps or [])[:5]:
        shared_str = ", ".join(f"`{p}`" for p in (ov.get("files") or [])[:5])
        advisories.append(f"- **跨 {req_word} 热点冲突**（与 {ov.get('mr', '?')}）：{shared_str}")
    if advisories:
        detail_lines += ["", "### 协作体量提示", *advisories]

    lines += [
        "",
        f"<details><summary>展开详细变更清单与抽查提示（逻辑 {len(logic)} / 机械 {len(mechanical)}）</summary>",
        "",
        *detail_lines,
        "",
        "</details>",
        "",
        "_由 `ai-devkit ci mr-review` 自动幂等更新 — 合并仍须遵循分级人工审批边界。_",
    ]
    return "\n".join(lines) + "\n"


def _write_review_artifact(
    cfg: DevKitConfig,
    meta: dict[str, Any],
    p1_findings: list[dict[str, Any]],
    coverage: str,
    *,
    artifact_path: str = "",
) -> str:
    art_path = Path(artifact_path) if artifact_path else (cfg.repo_root / cfg.review_artifact_path)
    if not art_path.is_absolute():
        art_path = cfg.repo_root / art_path
    art_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        **meta,
        "review": {
            "status": meta["status"],
            "p1_findings": p1_findings,
            "coverage": coverage,
            "omitted_files_count": int(meta.get("omitted_files_count") or 0),
            "skipped_files_count": int(meta.get("skipped_files_count") or 0),
        },
    }
    art_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return str(art_path)
