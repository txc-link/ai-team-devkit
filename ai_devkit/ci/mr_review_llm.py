"""Heterogeneous model-family selection and OpenAI-compatible reviewer invocation (stdlib-only)."""
from __future__ import annotations

import http.client
import json
import os
import re
import ssl
import time
from typing import Any, Mapping
import urllib.error
import urllib.request

from ..config import DevKitConfig
from ..gates.two_team_sod import (
    is_auto_tier2_two_team_enabled,
    is_truthy_flag,
    is_two_team_review_required,
)
from .mr_review_context import build_reviewer_extra_payload, chat_completions_endpoint

_JSON_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*(.*?)\s*```\s*$", re.S | re.I)
_REVIEW_SCHEMA_KEYS = ("p1_findings", "spot_checks", "reverse_questions", "tier3_questions", "summary")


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


def _strip_markdown_json_fence(raw: str) -> str:
    txt = str(raw or "").strip()
    m = _JSON_FENCE_RE.match(txt)
    return m.group(1).strip() if m else txt


def is_strict_cross_family_review(cfg: DevKitConfig, *, env: Mapping[str, str] | None = None) -> bool:
    """Return True when same-family fallback must fail closed instead of running self-review."""
    if is_two_team_review_required(cfg, env=env) or is_auto_tier2_two_team_enabled(cfg, env=env):
        return True
    src = env if env is not None else os.environ
    p = (cfg.env_prefix if cfg is not None else "AI_DEVKIT").upper().strip("_")
    keys: list[str] = ["AI_DEVKIT_STRICT_CROSS_FAMILY_REVIEW"]
    if p and p != "AI_DEVKIT":
        keys.insert(0, f"{p}_STRICT_CROSS_FAMILY_REVIEW")
    return any(is_truthy_flag(src.get(k)) for k in keys)


def _reviewer_error(code: str, summary: str) -> dict[str, Any]:
    return {
        "status": "error",
        "error": code,
        "p1_findings": [],
        "spot_checks": [],
        "reverse_questions": [],
        "tier3_questions": [],
        "summary": summary,
    }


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
    raw_sug = out.get("suggestion") or out.get("suggested_code") or out.get("replacement_code")
    if isinstance(raw_sug, str) and raw_sug.strip():
        out["suggestion"] = raw_sug
    elif isinstance(raw_sug, dict) and str(raw_sug.get("code") or "").strip():
        out["suggestion"] = raw_sug
    for k in ("suggestion_lines_above", "suggestion_lines_below"):
        if k in out and out[k] is not None and not isinstance(out[k], bool):
            try:
                out[k] = max(0, int(out[k]))
            except (TypeError, ValueError):
                out.pop(k, None)
    return out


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
        '{"p1_findings": [{"file": "...", "line": 1, "title": "...", "reason": "...", "fix": "...", '
        '"suggestion": "可选：确定性单行/局部修复时提供可直接替换的精确代码（不含反引号围栏）；跨文件或需设计权衡时省略", '
        '"suggestion_lines_above": 0, "suggestion_lines_below": 0}], '
        '"spot_checks": ["..."], "reverse_questions": ["..."], "tier3_questions": ["..."], "summary": "一句中文结论"}。'
        "严禁对截断或未完整展示的文件报 P1，请放入 spot_checks。"
        "在声称任何符号未定义/NameError 前，必须先核对 [MODULE SYMBOL INDEX] 与 [FULL SOURCE CONTEXT]；不确定或位于不可见上下文中时必须放入 spot_checks 而非 p1_findings。"
        "严禁将 [PR/MR INTENT CONTEXT] 或领域不变量中明确要求的安全加固/fail-closed 默认值/收紧过宽鉴权边界误报为破坏向后兼容的 P1。"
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
            {"role": "system", "content": "Output valid JSON only with keys p1_findings, spot_checks, reverse_questions, tier3_questions, and summary."},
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
    for attempt in range(2):
        try:
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            break
        except urllib.error.HTTPError as exc:
            if attempt == 0 and exc.code in (502, 503, 504):
                time.sleep(1.0)
                continue
            raise
        except (urllib.error.URLError, ssl.SSLError, http.client.HTTPException, TimeoutError, ConnectionError):
            if attempt == 0:
                time.sleep(1.0)
                continue
            raise
    choices = data.get("choices") if isinstance(data, dict) else None
    raw_content = (
        (((choices or [{}])[0].get("message") or {}).get("content"))
        if isinstance(choices, list) and choices and isinstance(choices[0], dict)
        else ""
    )
    content = _strip_markdown_json_fence(str(raw_content or ""))
    if not content:
        return _reviewer_error("empty_reviewer_response", "reviewer returned empty response")
    try:
        parsed = json.loads(content)
    except json.JSONDecodeError as exc:
        return _reviewer_error(f"invalid_json_response: {exc.msg}", f"reviewer returned invalid JSON: {exc.msg}")
    if not isinstance(parsed, dict):
        return _reviewer_error(
            "non_object_json_response",
            f"reviewer returned non-object JSON ({type(parsed).__name__})",
        )
    if not any(k in parsed for k in _REVIEW_SCHEMA_KEYS):
        return _reviewer_error("missing_review_schema_keys", "reviewer JSON missing expected schema keys")
    raw_p1s = parsed.get("p1_findings", [])
    if not isinstance(raw_p1s, list):
        return _reviewer_error("invalid_p1_findings_type", "reviewer JSON field p1_findings is not a list")
    findings = [_normalize_p1_finding(item) for item in raw_p1s if isinstance(item, dict)]
    questions = list(dict.fromkeys(
        str(q).strip()
        for q in (parsed.get("tier3_questions") or []) + (parsed.get("reverse_questions") or [])
        if str(q).strip()
    ))
    return {
        **parsed,
        "status": "completed",
        "p1_findings": findings,
        "spot_checks": [str(s).strip() for s in (parsed.get("spot_checks") or []) if str(s).strip()],
        "reverse_questions": questions,
        "tier3_questions": questions,
        "summary": str(parsed.get("summary") or "").strip(),
    }
