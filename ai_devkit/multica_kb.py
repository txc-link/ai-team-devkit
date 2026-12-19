"""Config-driven one-way Git -> Multica Knowledge Base mirror & CI report publisher."""
from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any, Mapping

from .config import DevKitConfig
from .multica import multica_request

MIRROR_MARKER_PREFIX = "ai-devkit-kb-mirror"


def mirror_marker(project_slug: str, rel_path: str) -> str:
    digest = hashlib.sha1(f"{project_slug}:{rel_path}".encode("utf-8")).hexdigest()[:12]
    return f"<!-- {MIRROR_MARKER_PREFIX}:{digest}:{rel_path} -->"


def _expand_mirror_paths(repo_root: Path, patterns: list[str]) -> list[Path]:
    found: list[Path] = []
    seen: set[Path] = set()
    for pat in patterns:
        p_str = str(pat or "").strip()
        if not p_str:
            continue
        direct = repo_root / p_str
        candidates = [direct] if direct.is_file() else sorted(repo_root.glob(p_str))
        for fp in candidates:
            resolved = fp.resolve()
            if resolved.is_file() and resolved not in seen:
                try:
                    resolved.relative_to(repo_root.resolve())
                except ValueError:
                    continue
                seen.add(resolved)
                found.append(resolved)
    return found


def render_mirror_document(cfg: DevKitConfig, rel_path: str, content: str) -> str:
    marker = mirror_marker(cfg.project_slug or cfg.project_name, rel_path)
    header = (
        f"{marker}\n"
        f"> **单向只读镜像**（权威源：`{rel_path}`）。请通过 Git PR/MR 修改，勿在此处直接编辑。\n\n"
    )
    return header + content.rstrip() + "\n"


def _list_folder_docs(base_url: str, token: str, ws_id: str, folder_id: str) -> list[dict[str, Any]]:
    res = multica_request(base_url, token, ws_id, "GET", f"/api/docs?folder_id={folder_id}")
    if isinstance(res, dict):
        items = res.get("docs") or res.get("items") or []
    else:
        items = res if isinstance(res, list) else []
    return [it for it in items if isinstance(it, dict)]


def sync_git_docs_to_multica(
    cfg: DevKitConfig,
    *,
    dry_run: bool = False,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """One-way sync configured `multica.kb_mirrors` Markdown files into Multica Docs."""
    if not cfg.multica_kb_mirrors:
        return {"ok": True, "skipped": True, "reason": "No multica.kb_mirrors configured in .ai-devkit.yml"}
    url, ws_id, tok = cfg.resolve_multica_auth(env)
    if not dry_run and not (url and ws_id and tok):
        return {"ok": False, "skipped": True, "reason": "Multica credentials not configured"}

    synced: list[dict[str, str]] = []
    for entry in cfg.multica_kb_mirrors:
        folder_id = str(entry.get("folder_id") or cfg.multica_kb_root_folder_id or "").strip()
        patterns = [str(p) for p in (entry.get("paths") or []) if str(p).strip()]
        files = _expand_mirror_paths(cfg.repo_root, patterns)
        existing_docs = _list_folder_docs(url, tok, ws_id, folder_id) if (not dry_run and folder_id) else []
        for fp in files:
            rel = str(fp.relative_to(cfg.repo_root.resolve())).replace("\\", "/")
            marker = mirror_marker(cfg.project_slug or cfg.project_name, rel)
            body = render_mirror_document(cfg, rel, fp.read_text(encoding="utf-8", errors="replace"))
            title = fp.stem if fp.stem.upper() != "README" else f"{fp.parent.name}-README"
            if dry_run:
                synced.append({"path": rel, "folder_id": folder_id, "action": "would_sync"})
                continue
            hit = next((d for d in existing_docs if marker in str(d.get("content") or d.get("body") or "")), None)
            if hit:
                if str(hit.get("content") or hit.get("body") or "").strip() == body.strip():
                    synced.append({"path": rel, "action": "unchanged"})
                else:
                    multica_request(url, tok, ws_id, "PUT", f"/api/docs/{hit['id']}", {"title": title, "content": body})
                    synced.append({"path": rel, "action": "updated"})
            else:
                payload: dict[str, Any] = {"title": title, "content": body}
                if folder_id:
                    payload["folder_id"] = folder_id
                multica_request(url, tok, ws_id, "POST", "/api/docs", payload)
                synced.append({"path": rel, "action": "created"})
    return {"ok": True, "dry_run": dry_run, "synced": synced}


def publish_report_to_multica(
    cfg: DevKitConfig,
    *,
    title: str,
    markdown_body: str,
    folder_id: str = "",
    dry_run: bool = False,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    url, ws_id, tok = cfg.resolve_multica_auth(env)
    target_folder = (folder_id or cfg.multica_kb_root_folder_id).strip()
    if dry_run:
        return {"ok": True, "dry_run": True, "title": title, "folder_id": target_folder}
    if not (url and ws_id and tok):
        return {"ok": False, "skipped": True, "reason": "Multica credentials not configured"}
    payload: dict[str, Any] = {"title": title, "content": markdown_body}
    if target_folder:
        payload["folder_id"] = target_folder
    created = multica_request(url, tok, ws_id, "POST", "/api/docs", payload)
    return {"ok": True, "action": "created", "id": created.get("id") if isinstance(created, dict) else None}
