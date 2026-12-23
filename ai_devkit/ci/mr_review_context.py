"""Two-stage large-context PR/MR risk triage & dynamic enclosing source-context enrichment."""
from __future__ import annotations

import ast
import json
import os
from pathlib import Path
import re
import sys
from typing import Any, Callable, Mapping
import urllib.request

from ..config import DevKitConfig
from ..forge.env import resolve_change_context

HUNK_NEW_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@(.*)$", re.M)
SYMBOL_RE = re.compile(
    r"^[+-]\s*(?:async\s+def|def|class|export\s+(?:default\s+)?(?:async\s+)?function|export\s+(?:const|class)|(?:async\s+)?function)\s+([A-Za-z_][A-Za-z0-9_]*)",
    re.M,
)

LARGE_CONTEXT_MODEL_HINTS = (
    "deepseek-flash",
    "deepseek-chat",
    "deepseek-reasoner",
    "glm-5",
    "glm-4",
    "gemini",
    "claude",
    "gpt-5",
    "gpt-4.1",
)

DEFAULT_STAGE1_CHAR_LIMIT = 120_000
DEFAULT_LARGE_CHUNK_CHARS = 45_000
DEFAULT_LARGE_MAX_CHUNKS = 8
DEFAULT_SOURCE_CONTEXT_RADIUS = 30
DEFAULT_SOURCE_CONTEXT_MAX_CHARS = 8_000
FULL_FILE_DIRECT_MAX_CHARS = 12_000
MAX_DYNAMIC_FILE_CONTEXT_CHARS = 18_000


def chat_completions_endpoint(base_url: str) -> str:
    """Build an OpenAI-compatible chat completions URL (supports `/v1`, `/api/paas/v4`, bare host)."""
    base = str(base_url or "").rstrip("/")
    if base.endswith("/chat/completions"):
        return base
    if re.search(r"/v\d+$", base):
        return f"{base}/chat/completions"
    return f"{base}/v1/chat/completions"


def build_reviewer_extra_payload(model: str, env: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Return optional provider-specific payload flags (e.g. opt-in GLM thinking disable)."""
    src = env if env is not None else os.environ
    low = str(model or "").lower()
    if "glm" in low and str(src.get("AI_REVIEW_DISABLE_THINKING") or "").strip().lower() in ("1", "true", "yes"):
        return {"thinking": {"type": "disabled"}}
    return {}


def resolve_review_budgets(
    model: str,
    cfg: DevKitConfig | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> tuple[int, int]:
    """Return `(chunk_char_limit, max_chunks)`, scaling up for large-context models & config headroom."""
    src = env if env is not None else os.environ
    low = str(model or "").lower()
    is_large = any(h in low for h in LARGE_CONTEXT_MODEL_HINTS)
    default_chars = DEFAULT_LARGE_CHUNK_CHARS if is_large else 18_000
    default_chunks = DEFAULT_LARGE_MAX_CHUNKS if is_large else 6
    if cfg is not None:
        cfg_chars = int(getattr(cfg, "chunk_char_limit", 0) or 0)
        cfg_chunks = int(getattr(cfg, "max_chunks", 0) or 0)
        if cfg_chars > default_chars:
            default_chars = cfg_chars
        if cfg_chunks > default_chunks:
            default_chunks = cfg_chunks
    try:
        chars = int(src.get("AI_REVIEW_CHUNK_CHARS") or default_chars)
    except ValueError:
        chars = default_chars
    try:
        chunks = int(src.get("AI_REVIEW_MAX_CHUNKS") or default_chunks)
    except ValueError:
        chunks = default_chunks
    return max(8_000, min(chars, 120_000)), max(1, min(chunks, 16))


def match_domain_contracts(cfg: DevKitConfig, files: list[str]) -> list[str]:
    """Return domain-specific review prompts configured in `.ai-devkit.yml` matching `files`."""
    prompts: list[str] = []
    seen: set[str] = set()
    for rule in cfg.review_domain_contracts or []:
        if not isinstance(rule, dict):
            continue
        prefixes = [str(p).strip().lower() for p in (rule.get("path_prefixes") or []) if str(p).strip()]
        prompt = str(rule.get("prompt") or "").strip()
        name = str(rule.get("name") or "domain-contract").strip()
        if not prompt or name in seen:
            continue
        if not prefixes or any(any(str(f).lower().startswith(pref) for pref in prefixes) for f in files):
            seen.add(name)
            prompts.append(f"[{name}] {prompt}")
    return prompts


def _summarize_file_diff(rel: str, fdiff: str, priority: int) -> dict[str, Any]:
    added = 0
    deleted = 0
    for ln in fdiff.splitlines():
        if ln.startswith("+") and not ln.startswith("+++"):
            added += 1
        elif ln.startswith("-") and not ln.startswith("---"):
            deleted += 1
    hunks = []
    for match in HUNK_NEW_RE.finditer(fdiff):
        ctx = (match.group(3) or "").strip()[:60]
        hunks.append(f"+{match.group(1)}{(' ' + ctx) if ctx else ''}")
    symbols = list(dict.fromkeys(SYMBOL_RE.findall(fdiff)))[:8]
    tier_weight = {0: 1000, 1: 300, 2: 100, 3: 10}.get(priority, 10)
    risk_score = tier_weight + min(added + deleted, 400) + (20 if symbols else 0)
    return {
        "path": rel,
        "priority": priority,
        "added": added,
        "deleted": deleted,
        "hunks": hunks[:6],
        "symbols": symbols,
        "risk_score": risk_score,
    }


def build_stage1_risk_inventory(
    file_diffs: list[tuple[str, str]],
    *,
    priority_fn: Callable[[str], int],
    skip_fn: Callable[[str], bool] | None = None,
) -> list[dict[str, Any]]:
    """Build a 100%-coverage risk inventory across every reviewable changed file."""
    inv: list[dict[str, Any]] = []
    for rel, fdiff in file_diffs:
        if skip_fn and skip_fn(rel):
            continue
        inv.append(_summarize_file_diff(rel, fdiff, priority_fn(rel)))
    inv.sort(key=lambda x: (-int(x["risk_score"]), str(x["path"])))
    return inv


def render_stage1_inventory_text(inventory: list[dict[str, Any]], *, max_chars: int = DEFAULT_STAGE1_CHAR_LIMIT) -> str:
    lines: list[str] = []
    total_len = 0
    for item in inventory:
        sym = f" syms=[{', '.join(item['symbols'][:5])}]" if item.get("symbols") else ""
        hks = f" hunks=[{', '.join(item['hunks'][:3])}]" if item.get("hunks") else ""
        line = f"- {item['path']} (+{item['added']}/-{item['deleted']}, prio={item['priority']}){sym}{hks}"
        if total_len + len(line) + 1 > max_chars:
            lines.append(f"... ({len(inventory) - len(lines)} more low-priority files summarized)")
            break
        lines.append(line)
        total_len += len(line) + 1
    return "\n".join(lines)


def triage_large_mr_files(
    base_url: str,
    api_key: str,
    model: str,
    tier: str,
    inventory: list[dict[str, Any]],
    *,
    project_name: str = "repository",
    max_focus: int = 24,
) -> tuple[list[str], list[str]]:
    """Stage-1 triage: rank highest-risk files & capture cross-file review hints."""
    det_order = [it["path"] for it in inventory]
    if not api_key or not base_url or len(inventory) <= 12:
        return det_order, []

    valid_set = set(det_order)
    inv_text = render_stage1_inventory_text(inventory)
    sys_prompt = (
        f"You are Stage-1 Staff Triage for a large `{project_name}` Pull/Merge Request. "
        "You are given 100% of changed files with churn, hunks, and changed symbols. "
        f"Select up to {max_focus} highest-risk files that MUST receive deep source-context review "
        "(prioritize auth/OIDC/session, DB migrations, CI/gates, concurrency, and public API boundaries). "
        'Respond strictly in JSON: {"focus_files": ["path1", ...], "cross_file_risks": ["简短中文跨文件抽查建议"]}.'
    )
    user_prompt = f"Risk tier: {tier}\nTotal reviewable files: {len(inventory)}\n\nFull inventory:\n{inv_text}"
    endpoint = chat_completions_endpoint(base_url)
    payload = {
        "model": model,
        "temperature": 0.0,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": sys_prompt},
            {"role": "user", "content": user_prompt},
        ],
        **build_reviewer_extra_payload(model),
    }
    try:
        req = urllib.request.Request(
            endpoint,
            data=json.dumps(payload).encode("utf-8"),
            method="POST",
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=35) as resp:
            raw = json.loads(resp.read().decode("utf-8"))
        parsed = json.loads(raw["choices"][0]["message"]["content"])
        picked = [str(p).strip() for p in (parsed.get("focus_files") or []) if str(p).strip() in valid_set]
        seen = set(picked)
        ordered = list(dict.fromkeys(picked)) + [p for p in det_order if p not in seen]
        risks = [str(r).strip() for r in (parsed.get("cross_file_risks") or []) if str(r).strip()][:5]
        return ordered, risks
    except Exception as exc:
        print(f"[mr_review_context] WARN: Stage-1 triage failed ({exc}); using deterministic rank.", file=sys.stderr)
        return det_order, []


def _format_window_lines(lines: list[str], lo: int, hi: int, budget: int) -> tuple[str, bool]:
    out: list[str] = []
    used = 0
    capped = False
    for idx in range(lo, hi + 1):
        entry = f"L{idx}: {lines[idx - 1]}"
        if out and used + len(entry) + 1 > budget:
            capped = True
            break
        out.append(entry)
        used += len(entry) + 1
    return "\n".join(out), capped


def extract_python_symbol_index(lines: list[str], *, max_chars: int = 1600) -> str:
    """Extract a compact module-level Python symbol index with line numbers for cross-hunk grounding."""
    if not lines or max_chars < 120:
        return ""
    try:
        tree = ast.parse("\n".join(lines))
    except SyntaxError:
        return ""
    entries: list[str] = []
    seen: set[str] = set()
    for node in tree.body:
        items: list[str] = []
        if isinstance(node, ast.FunctionDef):
            items.append(f"L{node.lineno}: def {node.name}")
        elif isinstance(node, ast.AsyncFunctionDef):
            items.append(f"L{node.lineno}: async def {node.name}")
        elif isinstance(node, ast.ClassDef):
            items.append(f"L{node.lineno}: class {node.name}")
        elif isinstance(node, ast.Assign):
            for tgt in node.targets:
                for sub in ast.walk(tgt):
                    if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Store):
                        items.append(f"L{node.lineno}: {sub.id}")
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            items.append(f"L{node.lineno}: {node.target.id}")
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                name = alias.asname or alias.name.split(".", 1)[0]
                if name != "*":
                    items.append(f"L{node.lineno}: import {name}")
        for entry in items:
            if entry not in seen:
                seen.add(entry)
                entries.append(entry)
    if not entries:
        return ""
    out: list[str] = []
    used = 0
    for entry in entries:
        if out and used + len(entry) + 1 > max_chars:
            out.append("... [symbol index truncated]")
            break
        out.append(entry)
        used += len(entry) + 1
    return "\n".join(out)


def extract_enclosing_source_context(
    repo_root: Path | None,
    rel_path: str,
    file_diff: str,
    *,
    radius: int = DEFAULT_SOURCE_CONTEXT_RADIUS,
    max_chars: int = DEFAULT_SOURCE_CONTEXT_MAX_CHARS,
) -> str:
    """Read real enclosing source lines around each modified hunk (full file when compact)."""
    if repo_root is None or not rel_path or not file_diff or max_chars < 250:
        return ""
    fp = (repo_root / rel_path).resolve()
    try:
        fp.relative_to(repo_root.resolve())
    except ValueError:
        return ""
    if not fp.is_file() or fp.stat().st_size > 512 * 1024:
        return ""
    try:
        lines = fp.read_text(encoding="utf-8", errors="ignore").splitlines()
    except OSError:
        return ""
    if not lines:
        return ""

    full_rendered = "\n".join(f"L{idx}: {ln}" for idx, ln in enumerate(lines, start=1))
    if len(full_rendered) + 120 <= min(max_chars, FULL_FILE_DIRECT_MAX_CHARS):
        return (
            f"\n[FULL SOURCE CONTEXT FOR {rel_path}]\n"
            f"--- {rel_path} (lines 1-{len(lines)} of {len(lines)}, complete file) ---\n"
            f"{full_rendered}\n"
        )

    windows: list[tuple[int, int]] = []
    for match in HUNK_NEW_RE.finditer(file_diff):
        start = max(1, int(match.group(1)))
        count = int(match.group(2)) if match.group(2) is not None else 1
        if count > 60:
            before = (max(1, start - radius), min(len(lines), start + 10))
            after = (max(1, start + count - 10), min(len(lines), start + count + radius))
            cand = [before, after] if after[0] > before[1] + 4 else [(before[0], after[1])]
        else:
            cand = [(max(1, start - radius), min(len(lines), start + max(count, 1) + radius))]
        for lo, hi in cand:
            if windows and lo <= windows[-1][1] + 4:
                windows[-1] = (windows[-1][0], max(windows[-1][1], hi))
            else:
                windows.append((lo, hi))
    if not windows:
        return ""

    sym_header = ""
    win_budget = max_chars
    if rel_path.endswith(".py") and max_chars >= 900:
        sym_cap = min(1600, max(250, max_chars // 4))
        sym_idx = extract_python_symbol_index(lines, max_chars=sym_cap)
        if sym_idx:
            cand_hdr = f"\n[MODULE SYMBOL INDEX FOR {rel_path}]\n{sym_idx}\n"
            if max_chars - len(cand_hdr) >= 350:
                sym_header = cand_hdr
                win_budget = max_chars - len(cand_hdr)

    per_win = max(350, (win_budget - 120 * len(windows)) // max(1, len(windows)))
    blocks: list[str] = []
    used = 0
    for idx_w, (lo, hi) in enumerate(windows):
        rem_wins = len(windows) - idx_w
        fair_budget = max(350, min(per_win, (win_budget - used) // max(1, rem_wins)))
        if win_budget - used < 220:
            break
        body, capped = _format_window_lines(lines, lo, hi, fair_budget)
        if not body:
            continue
        hdr = f"--- {rel_path} (lines {lo}-{hi} of {len(lines)}) ---\n"
        suffix = "\n... [surrounding context excerpt capped; unified diff above is COMPLETE]" if capped else ""
        block = hdr + body + suffix
        blocks.append(block)
        used += len(block) + 1
    if not blocks:
        return sym_header
    return f"{sym_header}\n[FULL SOURCE CONTEXT FOR {rel_path}]\n" + "\n".join(blocks) + "\n"


def _compute_file_context_budgets(
    reviewable: list[tuple[str, str]],
    *,
    chunk_limit: int,
    weight_fn: Callable[[str], int] | None = None,
) -> dict[str, int]:
    if not reviewable:
        return {}
    total_diff = sum(len(d) for _, d in reviewable)
    weights = {rel: (weight_fn(rel) if weight_fn else 1) for rel, _ in reviewable}
    total_w = max(1, sum(weights.values()))
    if len(reviewable) <= 8 and total_diff <= int(chunk_limit * 0.65):
        avail = max(0, chunk_limit - total_diff - 1_200)
        return {
            rel: max(2_500, min(MAX_DYNAMIC_FILE_CONTEXT_CHARS, int(avail * weights[rel] / total_w)))
            for rel, _ in reviewable
        }
    base = max(4_000, min(10_000, int(chunk_limit * 0.22)))
    return {
        rel: (min(MAX_DYNAMIC_FILE_CONTEXT_CHARS, base) if weights[rel] >= 2 else max(3_000, base // 2))
        for rel, _ in reviewable
    }


def pack_review_chunks(
    file_diffs: list[tuple[str, str]],
    *,
    chunk_limit: int,
    max_chunks: int,
    skip_fn: Callable[[str], bool],
    repo_root: Path | None = None,
    preferred_order: list[str] | None = None,
    weight_fn: Callable[[str], int] | None = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Pack prioritized per-file diffs enriched with dynamic enclosing source context."""
    ordered = list(file_diffs)
    if preferred_order:
        rank = {p: idx for idx, p in enumerate(preferred_order)}
        ordered.sort(key=lambda item: rank.get(item[0], len(rank)))

    reviewable = [(rel, fdiff) for rel, fdiff in ordered if not skip_fn(rel)]
    ctx_budgets = _compute_file_context_budgets(reviewable, chunk_limit=chunk_limit, weight_fn=weight_fn)

    chunks: list[dict[str, Any]] = []
    omitted: list[str] = []
    cur_files: list[str] = []
    cur_diffs: list[str] = []
    cur_ctxs: list[str] = []
    cur_len = 0
    cur_trunc = False

    def _flush() -> None:
        nonlocal cur_files, cur_diffs, cur_ctxs, cur_len, cur_trunc
        if not cur_diffs:
            return
        diff_only = "".join(cur_diffs)
        source_ctx = "".join(cur_ctxs)
        chunks.append(
            {
                "index": len(chunks) + 1,
                "files": cur_files,
                "diff": diff_only + source_ctx,
                "diff_only": diff_only,
                "source_context": source_ctx,
                "truncated": cur_trunc,
            }
        )
        cur_files, cur_diffs, cur_ctxs, cur_len, cur_trunc = [], [], [], 0, False

    for rel, fdiff in reviewable:
        diff_trunc = len(fdiff) > chunk_limit
        safe_diff = (
            fdiff[:chunk_limit] + "\n... [single-file diff truncated at chunk limit] ...\n"
            if diff_trunc
            else fdiff
        )
        max_ctx = max(0, min(ctx_budgets.get(rel, DEFAULT_SOURCE_CONTEXT_MAX_CHARS), chunk_limit - len(safe_diff) - 200))
        ctx_block = (
            extract_enclosing_source_context(repo_root, rel, fdiff, max_chars=max_ctx)
            if (repo_root is not None and not diff_trunc and max_ctx >= 350)
            else ""
        )
        piece_len = len(safe_diff) + len(ctx_block)
        if cur_diffs and cur_len + piece_len > chunk_limit:
            _flush()
        if len(chunks) >= max_chunks:
            omitted.append(rel)
            continue
        cur_files.append(rel)
        cur_diffs.append(safe_diff)
        if ctx_block:
            cur_ctxs.append(ctx_block)
        cur_len += piece_len
        cur_trunc = cur_trunc or diff_trunc
    _flush()
    return chunks, omitted


def resolve_review_context(
    cfg: DevKitConfig,
    base_arg: str = "",
    *,
    forge: str = "auto",
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Resolve dual-forge PR/MR review context with optional `base_arg` override."""
    ctx = resolve_change_context(
        repo_root=cfg.repo_root,
        explicit_forge="" if forge == "auto" else forge,
        env=env,
        env_prefix=cfg.env_prefix,
    )
    cleaned = str(base_arg or "").strip()
    if cleaned and cleaned != "HEAD~1":
        ctx["base_sha"] = cleaned
    elif not ctx.get("base_sha"):
        ctx["base_sha"] = cleaned or f"origin/{cfg.default_branch}"
    return ctx


def split_diff_by_file(raw_diff: str) -> list[tuple[str, str]]:
    """Parse unified `git diff` output into `(relative_path, diff_block)` pairs."""
    if not raw_diff.strip():
        return []
    blocks = re.split(r"(?m)(?=^diff --git )", raw_diff)
    items: list[tuple[str, str]] = []
    for blk in blocks:
        if not blk.strip():
            continue
        header = blk.splitlines()[0]
        match = re.search(r" b/(.+)$", header)
        rel = match.group(1).strip() if match else header
        items.append((rel, blk))
    return items
