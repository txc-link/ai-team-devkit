"""Declarative Multica Workspace project sync (stdlib-only)."""
from __future__ import annotations

from typing import Any, Mapping
import urllib.error
import urllib.parse

from .config import DevKitConfig
from .multica import multica_request, validate_multica_projects

_HTTP_ERRS = (urllib.error.HTTPError, urllib.error.URLError, OSError, ValueError, TypeError)


def _res(name: str, status: str, detail: str) -> dict[str, str]:
    return {"check": name, "status": status, "detail": detail}


def _proj_title(item: Mapping[str, Any]) -> str:
    return str(item.get("title") or item.get("name") or "").strip()


def sync_projects_to_multica(
    cfg: DevKitConfig, *, dry_run: bool = False, env: Mapping[str, str] | None = None
) -> list[dict[str, str]]:
    """Idempotently align declarative `multica.projects` against `/api/projects`."""
    projects = getattr(cfg, "multica_projects", None)
    if projects is None or (isinstance(projects, list) and not projects):
        return [_res("sync_multica_projects", "WARN", "no multica.projects configured in .ai-devkit.yml (skipped)")]
    val_errs = validate_multica_projects(projects)
    if val_errs:
        return val_errs
    url, ws_id, token = cfg.resolve_multica_auth(env)
    if not (url and ws_id and token):
        return [_res("sync_multica_projects", "WARN", f"{'dry-run: ' if dry_run else ''}MULTICA_URL / WORKSPACE_ID / TOKEN not configured (skipped)")]
    try:
        raw = multica_request(url, token, ws_id, "GET", "/api/projects")
    except _HTTP_ERRS as exc:
        return [_res("sync_multica_projects", "FAIL", f"failed to query Multica projects: {type(exc).__name__}: {exc}")]
    items = raw if isinstance(raw, list) else (raw.get("projects") if isinstance(raw, dict) and isinstance(raw.get("projects"), list) else None)
    if items is None:
        return [_res("sync_multica_projects", "FAIL", "unexpected /api/projects response shape (fail-closed)")]
    by_name, by_id, dups = {}, {}, set()
    for it in (x for x in items if isinstance(x, Mapping)):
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
