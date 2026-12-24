"""Declarative Multica Workspace project & autopilot sync (stdlib-only)."""
from __future__ import annotations

import re
from typing import Any, Mapping
import urllib.error
import urllib.parse
import zoneinfo

from .config import DevKitConfig
from .multica import multica_request, validate_multica_projects

_HTTP_ERRS = (urllib.error.HTTPError, urllib.error.URLError, OSError, ValueError, TypeError)
_CRON_BOUNDS = ((0, 59), (0, 23), (1, 31), (1, 12), (0, 7))
_AP_KEYS = frozenset({"title", "assignee_agent", "project", "prompt", "triggers", "enabled"})
_TR_KEYS = frozenset({"kind", "cron", "timezone"})
_URL_RE = re.compile(r"(?i)(?:https?(?::|%3a)(?:/|\\/|%2f){2}|hooks\.slack\.com)[^\s\"'<>]*")
_WH_PATH_RE = re.compile(r"(?i)(?:(?:%2f|/)webhooks?(?:(?:%2f|/)[^\s\"'<>?,}\])]+)?|\bwebhooks?(?:%2f|/)[^\s\"'<>?,}\])]+)")
_BEARER_RE = re.compile(r"(?i)\b(bearer|basic)\s+[\"']?[^\s\"',}]+[\"']?")
_KV_RE = re.compile(r"(?i)([\"']?(?:(?:x-)?(?:webhook|hub)[-_a-z0-9]*|(?:[a-z0-9-]+-)?signature[-_a-z0-9]*|token|secret|authorization|api[-_]?key)[\"']?)\s*[:=]\s*(?:\"[^\"]*\"|'[^']*'|[^\s\"',}]+)")
_FORBIDDEN_VAL_RE = re.compile(r"(?i)(?:https?://[^\s\"'<>]*(?:webhook|hooks\.slack\.com)|hooks\.slack\.com|(?:%2f|/)webhooks?(?:%2f|/|\s|$))")
_STATUS_MAP = {"active": True, "enabled": True, "paused": False, "disabled": False, "inactive": False}


def redact_webhook_secrets(text: str) -> str:
    """Scrub URLs, webhook paths, bearer/basic tokens, and secret/signature KV pairs."""
    out = _URL_RE.sub("[REDACTED_URL]", str(text or ""))
    out = _WH_PATH_RE.sub("/webhook/[REDACTED]", out)
    out = _BEARER_RE.sub(r"\1 [REDACTED]", out)
    return _KV_RE.sub(r"\1=[REDACTED]", out)


def _res(name: str, status: str, detail: str) -> dict[str, str]:
    return {"check": redact_webhook_secrets(name), "status": status, "detail": redact_webhook_secrets(detail)}


def _proj_title(item: Mapping[str, Any]) -> str:
    return str(item.get("title") or item.get("name") or "").strip()


def sync_projects_to_multica(
    cfg: DevKitConfig, *, dry_run: bool = False, env: Mapping[str, str] | None = None
) -> list[dict[str, str]]:
    """Idempotently align declarative `multica.projects` against `/api/projects`."""
    projects = getattr(cfg, "multica_projects", None)
    if projects is None or (isinstance(projects, list) and not projects):
        return [_res("sync_multica_projects", "WARN", "no multica.projects configured in .ai-devkit.yml (skipped)")]
    if val_errs := validate_multica_projects(projects):
        return val_errs
    url, ws_id, token = cfg.resolve_multica_auth(env)
    if not (url and ws_id and token):
        return [_res("sync_multica_projects", "WARN", f"{'dry-run: ' if dry_run else ''}MULTICA_URL / WORKSPACE_ID / TOKEN not configured (skipped)")]
    try:
        raw = multica_request(url, token, ws_id, "GET", "/api/projects")
    except _HTTP_ERRS as exc:
        return [_res("sync_multica_projects", "FAIL", f"failed to query Multica projects: {type(exc).__name__}: {exc}")]
    items = raw if isinstance(raw, list) else (raw.get("projects") if isinstance(raw, dict) and isinstance(raw.get("projects"), list) else None)
    if items is None or any(not isinstance(x, Mapping) for x in items):
        return [_res("sync_multica_projects", "FAIL", "unexpected /api/projects response shape (fail-closed)")]
    by_name, by_id, dups = {}, {}, set()
    for it in items:
        if str(it.get("id") or "").strip():
            by_id[str(it["id"]).strip()] = dict(it)
        title = _proj_title(it).lower()
        if title:
            dups.add(title) if title in by_name else by_name.__setitem__(title, dict(it))
    results: list[dict[str, str]] = []
    for item in projects:
        name, desc, cfg_id = item["name"].strip(), item.get("description", ""), str(item.get("id") or "").strip()
        chk, key = f"sync_multica_project:{name}", name.lower()
        if (cfg_id and cfg_id not in by_id) or (not cfg_id and key in dups):
            msg = f"configured project id {cfg_id!r} not found remotely" if cfg_id else f"ambiguous duplicate Multica project name {name!r}"
            results.append(_res(chk, "FAIL", f"{msg} (fail-closed)"))
            continue
        remote = by_id[cfg_id] if cfg_id else by_name.get(key)
        rid = str(remote.get("id") or "").strip() if remote is not None else ""
        if remote is not None and not rid:
            results.append(_res(chk, "FAIL", f"remote project {name!r} missing id (fail-closed)"))
            continue
        drifted = [f for f, ch in (("title", name != _proj_title(remote)), ("description", desc != str(remote.get("description") or "").strip())) if ch] if remote is not None else []
        if remote is not None and not drifted:
            results.append(_res(chk, "PASS", f"{'dry-run: ' if dry_run else ''}in-sync (skipped)"))
            continue
        if dry_run:
            results.append(_res(chk, "WARN", f"dry-run: would create project {name!r}" if remote is None else f"dry-run: drift detected ({', '.join(drifted)}) — would update"))
            continue
        try:
            path, method = ("/api/projects", "POST") if remote is None else (f"/api/projects/{urllib.parse.quote(rid, safe='')}", "PATCH")
            multica_request(url, token, ws_id, method, path, {"title": name, "description": desc})
            results.append(_res(chk, "PASS", "created" if remote is None else f"updated ({', '.join(drifted)})"))
        except _HTTP_ERRS as exc:
            results.append(_res(chk, "FAIL", f"failed syncing project {name!r}: {type(exc).__name__}: {exc}"))
    return results


def _cron_int(s: str) -> int | None:
    return int(s) if s.isascii() and s.isdigit() and len(s) <= 4 else None


def _expand_cron(expr: Any) -> tuple[bool, str, str]:
    """Return `(ok, canonical_key, clean_or_error)` for a 5-field cron expression."""
    if not isinstance(expr, str) or "\n" in expr or "\r" in expr:
        return False, "", "cron must be a single-line 5-field string"
    parts = expr.strip().split()
    if len(parts) != 5:
        return False, "", f"cron must have exactly 5 fields (got {len(parts)})"
    canon: list[str] = []
    for idx, (field, (lo, hi)) in enumerate(zip(parts, _CRON_BOUNDS), start=1):
        vals: set[int] = set()
        for seg in field.split(","):
            if not seg:
                return False, "", f"empty segment in cron field #{idx}"
            base, sep, step_s = seg.partition("/")
            step = _cron_int(step_s) if sep else 1
            if step is None or not (1 <= step <= hi - lo + 1):
                return False, "", f"invalid step in cron field #{idx}"
            if base == "*":
                a, b = lo, hi
            elif "-" in base:
                a_s, _, b_s = base.partition("-")
                a_n, b_n = _cron_int(a_s), _cron_int(b_s)
                if a_n is None or b_n is None or not (lo <= a_n <= b_n <= hi):
                    return False, "", f"invalid range in cron field #{idx}"
                a, b = a_n, b_n
            else:
                b_n = _cron_int(base)
                if b_n is None or not (lo <= b_n <= hi):
                    return False, "", f"out-of-range value in cron field #{idx}"
                a, b = b_n, (hi if sep else b_n)
            vals.update((0 if idx == 5 and v == 7 else v) for v in range(a, b + 1, step))
        canon.append(",".join(str(v) for v in sorted(vals)))
    return True, " ".join(canon), " ".join(parts)


def validate_cron_expression(expr: Any) -> tuple[bool, str]:
    """Validate standard 5-field cron expression (bounds, ranges, lists, steps)."""
    ok, _, out = _expand_cron(expr)
    return ok, out


def _validate_timezone(tz: Any) -> bool:
    if not isinstance(tz, str) or not tz or tz.startswith("/") or "\\" in tz or ".." in tz or any(c.isspace() or ord(c) < 32 for c in tz):
        return False
    if tz.upper() == "UTC":
        return True
    try:
        zoneinfo.ZoneInfo(tz)
        return True
    except (zoneinfo.ZoneInfoNotFoundError, ValueError, OSError, KeyError):
        return False


def _norm_trigger(trig: Mapping[str, Any]) -> tuple[str, str, str]:
    kind = str(trig.get("kind") or trig.get("type") or "").strip().lower()
    if kind != "schedule":
        return (kind, "", "")
    raw_cron = str(trig.get("cron") or trig.get("cron_expression") or "").strip()
    ok, canon, _ = _expand_cron(raw_cron)
    tz = str(trig.get("timezone") or "UTC").strip()
    return ("schedule", canon if ok else raw_cron, "UTC" if tz.upper() == "UTC" else tz)


def _has_forbidden_val(val: Any) -> bool:
    return isinstance(val, str) and bool(_FORBIDDEN_VAL_RE.search(val))


def _remote_ref_id(rem: Mapping[str, Any], id_k: str, obj_k: str, name_k: str, lookup: dict[str, dict[str, Any]], dups: set[str]) -> str:
    nested = rem.get(obj_k)
    n_id = nested.get("id") if isinstance(nested, Mapping) else (nested if isinstance(nested, str) else "")
    direct = str(rem.get(id_k) or n_id or "").strip()
    if direct:
        return direct
    nm = str((nested.get("name") or nested.get("title") if isinstance(nested, Mapping) else rem.get(name_k)) or "").strip().lower()
    return str(lookup[nm].get("id") or "").strip() if nm and nm in lookup and nm not in dups else ""


def validate_multica_autopilots(autopilots: Any) -> list[dict[str, str]]:
    """Fail-closed validator for `multica.autopilots` (omitted `enabled` defaults to True)."""
    errs: list[dict[str, str]] = []
    _fail = lambda c, d: errs.append(_res(c, "FAIL", f"{d} (fail-closed)"))
    if not isinstance(autopilots, list) or any(isinstance(x, dict) and "_invalid_root" in x for x in autopilots):
        return [_res("sync_multica_autopilots", "FAIL", "multica.autopilots must be a list of mappings (fail-closed)")]
    seen_titles: dict[str, str] = {}
    for idx, item in enumerate(autopilots):
        if not isinstance(item, dict) or "_invalid" in item:
            _fail(f"sync_multica_autopilot:#{idx}", "autopilot entry must be a mapping")
            continue
        raw_title = item.get("title")
        if not isinstance(raw_title, str) or not raw_title.strip():
            _fail(f"sync_multica_autopilot:#{idx}", "title must be a non-empty string")
            continue
        title, low = raw_title.strip(), raw_title.strip().lower()
        chk = f"sync_multica_autopilot:{title}"
        if low in seen_titles:
            _fail(chk, f"duplicate autopilot title {title!r} conflicts with {seen_titles[low]!r}")
            continue
        seen_titles[low] = title
        extra = sorted(set(item.get("_extra_keys") or ()) | ({str(k) for k in item} - _AP_KEYS - {"_extra_keys"}))
        if extra:
            _fail(chk, f"unexpected/forbidden autopilot key(s): {', '.join(extra)}")
            continue
        for bad, msg in (
            (not isinstance(item.get("assignee_agent"), str) or not item["assignee_agent"].strip(), "assignee_agent must be a non-empty string"),
            (not isinstance(item.get("project", ""), str) or (item.get("project", "") != "" and not item.get("project", "").strip()), "project must be omitted, empty, or a non-blank string"),
            (not isinstance(item.get("prompt", ""), str), "prompt must be a string"),
            (any(_has_forbidden_val(item.get(f)) for f in ("title", "assignee_agent", "project", "prompt")), "webhook URL/path forbidden in autopilot fields"),
            (not isinstance(item.get("enabled"), bool), "enabled must be a boolean"),
        ):
            if bad:
                _fail(chk, msg)
        trigs = item.get("triggers")
        if not isinstance(trigs, list):
            _fail(chk, "triggers must be a list")
            continue
        seen_trigs: set[tuple[str, str, str]] = set()
        for tidx, trig in enumerate(trigs):
            if not isinstance(trig, dict):
                _fail(chk, f"trigger #{tidx} must be a mapping")
                continue
            bad_keys = sorted({str(k) for k in trig} - _TR_KEYS)
            if bad_keys or any(_has_forbidden_val(v) for v in trig.values()):
                _fail(chk, f"trigger #{tidx} forbids unexpected or webhook {'key(s): ' + ', '.join(bad_keys) if bad_keys else 'URL/path values'}")
                continue
            kind = trig.get("kind")
            if kind == "schedule":
                ok, canon, info = _expand_cron(trig.get("cron"))
                tz = "UTC" if trig.get("timezone") is None else trig.get("timezone")
                if not ok or not _validate_timezone(tz):
                    _fail(chk, f"trigger #{tidx} invalid {'cron: ' + info if not ok else f'timezone {tz!r}'}")
                    continue
                tz_s = str(tz).strip()
                key = ("schedule", canon, "UTC" if tz_s.upper() == "UTC" else tz_s)
            elif kind == "webhook":
                if trig.get("cron") not in (None, "") and not (cr := _expand_cron(trig.get("cron")))[0]:
                    _fail(chk, f"trigger #{tidx} invalid cron: {cr[2]}")
                    continue
                key = ("webhook", "", "")
            else:
                _fail(chk, f"trigger #{tidx} kind must be 'schedule' or 'webhook'")
                continue
            if key in seen_trigs:
                _fail(chk, f"duplicate {kind} trigger at #{tidx}")
            seen_trigs.add(key)
    return errs


def _index_list(raw: Any, wrap: str, key_fn: Any) -> tuple[dict[str, dict[str, Any]], set[str]] | None:
    items = raw if isinstance(raw, list) else (raw.get(wrap) if isinstance(raw, dict) and isinstance(raw.get(wrap), list) else None)
    if items is None or any(not isinstance(x, Mapping) for x in items):
        return None
    by_key, dups = {}, set()
    for it in items:
        k = str(key_fn(it) or "").strip().lower()
        if k:
            dups.add(k) if k in by_key else by_key.__setitem__(k, dict(it))
    return by_key, dups


def sync_autopilots_to_multica(
    cfg: DevKitConfig, *, dry_run: bool = False, env: Mapping[str, str] | None = None
) -> list[dict[str, str]]:
    """Idempotently align declarative `multica.autopilots` & triggers with strict webhook redaction."""
    autopilots = getattr(cfg, "multica_autopilots", None)
    if autopilots is None or (isinstance(autopilots, list) and not autopilots):
        return [_res("sync_multica_autopilots", "WARN", "no multica.autopilots configured in .ai-devkit.yml (skipped)")]
    if val_errs := validate_multica_autopilots(autopilots):
        return val_errs
    url, ws_id, token = cfg.resolve_multica_auth(env)
    if not (url and ws_id and token):
        return [_res("sync_multica_autopilots", "WARN", f"{'dry-run: ' if dry_run else ''}MULTICA_URL / WORKSPACE_ID / TOKEN not configured (skipped)")]
    need_proj = any(bool(a.get("project")) for a in autopilots)
    try:
        agents_idx = _index_list(multica_request(url, token, ws_id, "GET", "/api/agents"), "agents", lambda x: x.get("name"))
        ap_idx = _index_list(multica_request(url, token, ws_id, "GET", "/api/autopilots"), "autopilots", lambda x: x.get("title") or x.get("name"))
        proj_idx = _index_list(multica_request(url, token, ws_id, "GET", "/api/projects"), "projects", _proj_title) if need_proj else ({}, set())
    except _HTTP_ERRS as exc:
        return [_res("sync_multica_autopilots", "FAIL", f"failed to query Multica workspace: {type(exc).__name__}: {exc}")]
    if agents_idx is None or ap_idx is None or proj_idx is None:
        return [_res("sync_multica_autopilots", "FAIL", "unexpected Multica API response shape (fail-closed)")]
    (ag_map, ag_dups), (ap_map, ap_dups), (pr_map, pr_dups) = agents_idx, ap_idx, proj_idx
    results: list[dict[str, str]] = []
    for item in autopilots:
        title, agent_name, proj_name = item["title"].strip(), item["assignee_agent"].strip(), item.get("project", "").strip()
        prompt, enabled = item.get("prompt", ""), item["enabled"]
        chk = f"sync_multica_autopilot:{title}"
        akey, pkey, tkey = agent_name.lower(), proj_name.lower(), title.lower()
        ag = ag_map.get(akey)
        ag_id = str(ag.get("id") or "").strip() if ag and akey not in ag_dups else ""
        if not ag_id:
            results.append(_res(chk, "FAIL", f"{'ambiguous' if akey in ag_dups else 'unknown'} Multica agent {agent_name!r} (fail-closed)"))
            continue
        proj_id = ""
        if proj_name:
            pr = pr_map.get(pkey)
            proj_id = str(pr.get("id") or "").strip() if pr and pkey not in pr_dups else ""
            if not proj_id:
                results.append(_res(chk, "FAIL", f"{'ambiguous' if pkey in pr_dups else 'unknown'} Multica project {proj_name!r} (fail-closed)"))
                continue
        if tkey in ap_dups:
            results.append(_res(chk, "FAIL", f"ambiguous duplicate Multica autopilot {title!r} (fail-closed)"))
            continue
        body: dict[str, Any] = {"title": title, "assignee_id": ag_id, "prompt": prompt, "description": prompt, "enabled": enabled, "status": "active" if enabled else "paused", **({"project_id": proj_id} if proj_id else {})}
        desired_specs: dict[tuple[str, str, str], dict[str, Any]] = {}
        for t in item["triggers"]:
            tz = "UTC" if t.get("timezone") is None or str(t["timezone"]).strip().upper() == "UTC" else str(t["timezone"]).strip()
            nk = _norm_trigger({**t, "timezone": tz})
            desired_specs[nk] = {"kind": "schedule", "cron": _expand_cron(t["cron"])[2], "cron_expression": _expand_cron(t["cron"])[2], "timezone": tz} if nk[0] == "schedule" else {"kind": "webhook"}
        remote = ap_map.get(tkey)
        if remote is None:
            if dry_run:
                results.append(_res(chk, "WARN", f"dry-run: would create autopilot {title!r} (+{len(desired_specs)} trigger(s))"))
                continue
            try:
                created = multica_request(url, token, ws_id, "POST", "/api/autopilots", body)
                cid = str(created.get("id") or "").strip() if isinstance(created, dict) else ""
                if not cid:
                    results.append(_res(chk, "FAIL", f"created autopilot {title!r} missing id (fail-closed)"))
                    continue
                for tb in desired_specs.values():
                    multica_request(url, token, ws_id, "POST", f"/api/autopilots/{urllib.parse.quote(cid, safe='')}/triggers", tb)
                results.append(_res(chk, "PASS", f"created (+{len(desired_specs)} trigger(s))"))
            except _HTTP_ERRS as exc:
                results.append(_res(chk, "FAIL", f"failed creating autopilot {title!r}: {type(exc).__name__}: {exc}"))
            continue
        rid = str(remote.get("id") or "").strip()
        if not rid:
            results.append(_res(chk, "FAIL", f"remote autopilot {title!r} missing id (fail-closed)"))
            continue
        raw_fails = remote.get("consecutive_failures") if remote.get("consecutive_failures") is not None else remote.get("failure_count")
        if isinstance(raw_fails, int) and not isinstance(raw_fails, bool) and raw_fails >= 3:
            results.append(_res(f"sync_multica_autopilot_health:{title}", "WARN", f"consecutive failures detected ({raw_fails} >= 3); inspect run history"))
        r_enabled = remote["enabled"] if isinstance(remote.get("enabled"), bool) else _STATUS_MAP.get(str(remote.get("status") or "").strip().lower())
        if r_enabled is None:
            results.append(_res(chk, "FAIL", f"unknown remote autopilot status {remote.get('status')!r} (fail-closed)"))
            continue
        qrid = urllib.parse.quote(rid, safe="")
        try:
            r_trigs_raw = remote["triggers"] if isinstance(remote.get("triggers"), list) else multica_request(url, token, ws_id, "GET", f"/api/autopilots/{qrid}/triggers")
            r_trigs_list = r_trigs_raw if isinstance(r_trigs_raw, list) else (r_trigs_raw.get("triggers") if isinstance(r_trigs_raw, dict) and isinstance(r_trigs_raw.get("triggers"), list) else None)
            if r_trigs_list is None or any(not isinstance(x, Mapping) for x in r_trigs_list):
                results.append(_res(chk, "FAIL", "unexpected autopilot triggers response shape (fail-closed)"))
                continue
        except _HTTP_ERRS as exc:
            results.append(_res(chk, "FAIL", f"failed fetching triggers for {title!r}: {type(exc).__name__}: {exc}"))
            continue
        r_by_key: dict[tuple[str, str, str], list[str]] = {}
        for rt in r_trigs_list:
            r_by_key.setdefault(_norm_trigger(rt), []).append(str(rt.get("id") or "").strip())
        missing_keys = [k for k in desired_specs if k not in r_by_key]
        extra_ids = [tid for k, ids in r_by_key.items() for tid in (ids if k not in desired_specs else ids[1:])]
        r_ag, r_pr = _remote_ref_id(remote, "assignee_id", "assignee", "assignee_name", ag_map, ag_dups), (_remote_ref_id(remote, "project_id", "project", "project_name", pr_map, pr_dups) if proj_id else "")
        r_prompt = str(remote.get("prompt") if remote.get("prompt") is not None else (remote.get("description") or "")).strip()
        drifted = [f for f, ch in (("assignee_id", ag_id != r_ag), ("project_id", bool(proj_id) and proj_id != r_pr), ("prompt", prompt != r_prompt), ("enabled", enabled != r_enabled)) if ch]
        if not drifted and not missing_keys and not extra_ids:
            results.append(_res(chk, "PASS", f"{'dry-run: ' if dry_run else ''}in-sync (skipped)"))
            continue
        summary = ", ".join(drifted + ([f"+{len(missing_keys)} trigger(s)"] if missing_keys else []) + ([f"-{len(extra_ids)} trigger(s)"] if extra_ids else []))
        if dry_run:
            results.append(_res(chk, "WARN", f"dry-run: drift detected ({summary}) — would update"))
            continue
        if any(not tid for tid in extra_ids):
            results.append(_res(chk, "FAIL", "remote extra/duplicate trigger missing id (fail-closed)"))
            continue
        try:
            if drifted:
                multica_request(url, token, ws_id, "PATCH", f"/api/autopilots/{qrid}", body)
            for tid in extra_ids:
                multica_request(url, token, ws_id, "DELETE", f"/api/autopilots/{qrid}/triggers/{urllib.parse.quote(tid, safe='')}")
            for k in missing_keys:
                multica_request(url, token, ws_id, "POST", f"/api/autopilots/{qrid}/triggers", desired_specs[k])
            results.append(_res(chk, "PASS", f"updated ({summary})"))
        except _HTTP_ERRS as exc:
            results.append(_res(chk, "FAIL", f"failed updating autopilot {title!r}: {type(exc).__name__}: {exc}"))
    return results
