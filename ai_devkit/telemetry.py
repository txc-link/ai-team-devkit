"""Zero-dependency Fail-Open OpenTelemetry + Langfuse v4 telemetry & score backfill."""
from __future__ import annotations

import base64
import hashlib
import json
import os
import time
from typing import Any, Mapping
import urllib.request

DEFAULT_SERVICE_NAME = "ai-team-devkit"


def _get_env(keys: tuple[str, ...], env: Mapping[str, str] | None = None) -> str:
    src = env if env is not None else os.environ
    for k in keys:
        val = str(src.get(k) or "").strip()
        if val:
            return val
    return ""


def resolve_langfuse_config(cfg: Any = None, env: Mapping[str, str] | None = None) -> tuple[str, str, str]:
    """Return `(host, public_key, secret_key)` or empty strings if disabled/unconfigured."""
    if _get_env(("AI_DEVKIT_TELEMETRY_DISABLED",), env).lower() in ("1", "true", "yes", "on"):
        return "", "", ""
    host = _get_env(("LANGFUSE_OTEL_HOST", "LANGFUSE_HOST"), env).rstrip("/")
    if not host and cfg is not None:
        host = str(getattr(cfg, "langfuse_url", "") or "").strip().rstrip("/")
    pk = _get_env(("LANGFUSE_PUBLIC_KEY", "LANGFUSE_INIT_PROJECT_PUBLIC_KEY"), env)
    sk = _get_env(("LANGFUSE_SECRET_KEY", "LANGFUSE_INIT_PROJECT_SECRET_KEY"), env)
    if not (host and pk and sk):
        return "", "", ""
    return host, pk, sk


def deterministic_trace_id(repo: str, number: int | str, sha: str = "") -> str:
    """Return W3C 32-hex lowercase OTel traceId stable per `(repo, number, sha[:8])`."""
    seed = f"ai-devkit:{str(repo or '').strip()}:{number}:{str(sha or '')[:8].lower()}"
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()[:32]


def deterministic_span_id(seed: str) -> str:
    return hashlib.sha256(str(seed).encode("utf-8")).hexdigest()[:16]


def _otlp_value(val: Any) -> dict[str, Any]:
    if isinstance(val, bool):
        return {"boolValue": val}
    if isinstance(val, int):
        return {"intValue": str(val)}
    if isinstance(val, float):
        return {"doubleValue": val}
    if isinstance(val, (list, tuple)):
        return {"arrayValue": {"values": [_otlp_value(x) for x in val]}}
    return {"stringValue": str(val)}


def _basic_auth_header(pk: str, sk: str) -> str:
    return "Basic " + base64.b64encode(f"{pk}:{sk}".encode("utf-8")).decode("ascii")


def _post_json(url: str, payload: Mapping[str, Any], headers: Mapping[str, str], timeout: float) -> tuple[bool, int, str]:
    try:
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            method="POST",
            headers={"Content-Type": "application/json", **dict(headers)},
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return True, int(getattr(resp, "status", 200)), ""
    except Exception as exc:
        code = int(getattr(exc, "code", 0) or 0)
        return False, code, str(exc)[:200]


def emit_otel_span(
    *,
    name: str,
    trace_id: str,
    attributes: Mapping[str, Any],
    start_ns: int | None = None,
    end_ns: int | None = None,
    obs_type: str = "SPAN",
    tags: list[str] | None = None,
    cfg: Any = None,
    env: Mapping[str, str] | None = None,
    timeout: float = 5.0,
) -> dict[str, Any]:
    """Send a single OTLP/HTTP JSON span to Langfuse v4 (strictly fail-open)."""
    host, pk, sk = resolve_langfuse_config(cfg, env)
    if not host:
        return {"sent": False, "skipped": True, "reason": "disabled_or_unconfigured"}
    t_end = int(end_ns if end_ns is not None else time.time_ns())
    t_start = int(start_ns if start_ns is not None else t_end)
    attrs = [
        {"key": "langfuse.observation.type", "value": {"stringValue": obs_type}},
        {"key": "langfuse.trace.name", "value": {"stringValue": name}},
    ]
    if tags:
        attrs.append({"key": "langfuse.trace.tags", "value": _otlp_value(list(tags))})
    for k, v in attributes.items():
        if v is not None and str(k).strip():
            attrs.append({"key": str(k), "value": _otlp_value(v)})
    payload = {
        "resourceSpans": [{
            "resource": {"attributes": [{"key": "service.name", "value": {"stringValue": DEFAULT_SERVICE_NAME}}]},
            "scopeSpans": [{
                "scope": {"name": DEFAULT_SERVICE_NAME},
                "spans": [{
                    "traceId": trace_id,
                    "spanId": deterministic_span_id(f"{trace_id}:{name}:{t_start}"),
                    "name": name,
                    "kind": 1,
                    "startTimeUnixNano": str(t_start),
                    "endTimeUnixNano": str(max(t_end, t_start)),
                    "attributes": attrs,
                }],
            }],
        }]
    }
    ok, code, err = _post_json(f"{host}/api/public/otel/v1/traces", payload, {"Authorization": _basic_auth_header(pk, sk)}, timeout)
    return {"sent": ok, "status": code, "trace_id": trace_id, **({"error": err} if err else {})}


def post_langfuse_score(
    *,
    trace_id: str,
    name: str,
    value: float,
    comment: str = "",
    score_id: str = "",
    data_type: str = "NUMERIC",
    cfg: Any = None,
    env: Mapping[str, str] | None = None,
    timeout: float = 5.0,
) -> dict[str, Any]:
    """Post a Langfuse score via `/api/public/scores` (verified on Langfuse 4.98 events_only, fail-open)."""
    host, pk, sk = resolve_langfuse_config(cfg, env)
    if not host:
        return {"sent": False, "skipped": True, "reason": "disabled_or_unconfigured"}
    payload: dict[str, Any] = {"traceId": trace_id, "name": name, "value": float(value), "dataType": data_type}
    if comment:
        payload["comment"] = comment[:500]
    if score_id:
        payload["id"] = score_id
    ok, code, err = _post_json(f"{host}/api/public/scores", payload, {"Authorization": _basic_auth_header(pk, sk)}, timeout)
    return {"sent": ok, "status": code, "trace_id": trace_id, **({"error": err} if err else {})}


def backfill_review_scores(
    cfg: Any,
    feedback: Mapping[str, Any],
    *,
    repo: str = "",
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Backfill TP (`1.0`) / FP (`0.0`) review verdict scores into Langfuse (fail-open)."""
    host, _, _ = resolve_langfuse_config(cfg, env)
    if not host:
        return {"enabled": False, "attempted": 0, "sent": 0, "failed": 0}
    attempted = sent = failed = 0
    for it in feedback.get("items") or []:
        if not isinstance(it, Mapping) or it.get("verdict") not in ("tp", "fp"):
            continue
        attempted += 1
        verdict = str(it["verdict"])
        num = it.get("pr_number") or it.get("mr_iid") or 0
        sha = str(it.get("commit_sha") or "")
        trace_id = deterministic_trace_id(repo or str(getattr(cfg, "project_name", "")), num, sha)
        sid = hashlib.sha256(f"{trace_id}:{it.get('file')}:{it.get('line')}:{verdict}".encode("utf-8")).hexdigest()[:24]
        res = post_langfuse_score(
            trace_id=trace_id, name="ai_review_verdict", value=1.0 if verdict == "tp" else 0.0,
            comment=f"{verdict}:{it.get('reason', '')} {it.get('file', '')}:{it.get('line', '')}".strip(),
            score_id=sid, cfg=cfg, env=env,
        )
        sent += 1 if res.get("sent") else 0
        failed += 0 if res.get("sent") else 1
    return {"enabled": True, "attempted": attempted, "sent": sent, "failed": failed}


def emit_two_team_review_telemetry(
    *,
    repo: str,
    number: int | str,
    sha: str = "",
    author_model: str = "",
    reviewer: str = "",
    verdict: str = "",
    sod_passed: bool = True,
    rework_rounds: int = 0,
    first_pass_approved: bool | None = None,
    p1_intercepted: int = 0,
    tier: str = "",
    cfg: Any = None,
    env: Mapping[str, str] | None = None,
    timeout: float = 5.0,
) -> dict[str, Any]:
    """Emit OTel span and deterministic Langfuse scores for one two-team review (fail-open)."""
    rework_i = max(0, int(rework_rounds or 0))
    p1_i = max(0, int(p1_intercepted or 0))
    norm_verdict = str(verdict or "").strip().upper()
    first_pass = (
        (norm_verdict == "APPROVE" and bool(sod_passed) and rework_i == 0)
        if first_pass_approved is None
        else bool(first_pass_approved)
    )
    trace_id = deterministic_trace_id(repo, number, sha)
    tags = ["two-team", tier] if tier else ["two-team"]
    span = emit_otel_span(
        name="ai_devkit.two_team_review",
        trace_id=trace_id,
        attributes={
            "repo": repo,
            "change_number": str(number),
            "author_model": author_model,
            "independent_reviewer": reviewer,
            "review_verdict": norm_verdict,
            "sod_passed": bool(sod_passed),
            "first_pass_approved": first_pass,
            "rework_rounds": rework_i,
            "p1_intercepted": p1_i,
            "tier": tier,
        },
        tags=tags,
        cfg=cfg,
        env=env,
        timeout=timeout,
    )
    scores: dict[str, dict[str, Any]] = {}
    if not span.get("skipped"):
        for sname, sval in (
            ("two_team_first_pass", 1.0 if first_pass else 0.0),
            ("two_team_rework_rounds", float(rework_i)),
            ("two_team_p1_intercepted", float(p1_i)),
        ):
            sid = hashlib.sha256(f"{trace_id}:{sname}".encode("utf-8")).hexdigest()[:24]
            scores[sname] = post_langfuse_score(
                trace_id=trace_id,
                name=sname,
                value=sval,
                comment=f"verdict={norm_verdict or 'n/a'} sod={bool(sod_passed)}",
                score_id=sid,
                cfg=cfg,
                env=env,
                timeout=timeout,
            )
    return {
        "enabled": not span.get("skipped", False),
        "trace_id": trace_id,
        "span": span,
        "scores": scores,
    }


def backfill_two_team_metrics(
    cfg: Any,
    metrics: Mapping[str, Any],
    *,
    repo: str = "",
    window_days: int = 7,
    week_key: str = "",
    env: Mapping[str, str] | None = None,
    timeout: float = 5.0,
) -> dict[str, Any]:
    """Emit weekly two-team KPI summary span and scores to Langfuse (strictly fail-open)."""
    host, _, _ = resolve_langfuse_config(cfg, env)
    if not host:
        return {"enabled": False, "attempted": 0, "sent": 0, "failed": 0}
    eff_repo = repo or str(getattr(cfg, "project_name", "") or DEFAULT_SERVICE_NAME)
    eff_week = str(week_key or time.strftime("%Y-%m-%d", time.gmtime()))[:10]
    trace_id = deterministic_trace_id(eff_repo, f"two-team-weekly-{eff_week}-{int(window_days)}")
    span = emit_otel_span(
        name="ai_devkit.two_team_weekly_metrics",
        trace_id=trace_id,
        attributes={
            "repo": eff_repo,
            "window_days": int(window_days),
            "reviewed_prs": int(metrics.get("reviewed_prs") or 0),
            "first_pass_approval_rate_pct": metrics.get("first_pass_approval_rate_pct"),
            "avg_rework_rounds": metrics.get("avg_rework_rounds"),
            "p1_interception_rate_pct": metrics.get("p1_interception_rate_pct"),
            "p1_intercepted": int(metrics.get("p1_intercepted") or 0),
            "p1_escaped": int(metrics.get("p1_escaped") or 0),
        },
        tags=["two-team", "northstar"],
        cfg=cfg,
        env=env,
        timeout=timeout,
    )
    attempted = sent = failed = 0
    for src_key, score_name in (
        ("first_pass_approval_rate_pct", "two_team_first_pass_approval_rate_pct"),
        ("avg_rework_rounds", "two_team_avg_rework_rounds"),
        ("p1_interception_rate_pct", "two_team_p1_interception_rate_pct"),
    ):
        raw_val = metrics.get(src_key)
        if raw_val is None:
            continue
        attempted += 1
        sid = hashlib.sha256(f"{trace_id}:{score_name}".encode("utf-8")).hexdigest()[:24]
        res = post_langfuse_score(
            trace_id=trace_id,
            name=score_name,
            value=float(raw_val),
            comment=f"window={int(window_days)}d reviewed={int(metrics.get('reviewed_prs') or 0)}",
            score_id=sid,
            cfg=cfg,
            env=env,
            timeout=timeout,
        )
        sent += 1 if res.get("sent") else 0
        failed += 0 if res.get("sent") else 1
    return {
        "enabled": True,
        "trace_id": trace_id,
        "span_sent": bool(span.get("sent")),
        "attempted": attempted,
        "sent": sent,
        "failed": failed,
    }
