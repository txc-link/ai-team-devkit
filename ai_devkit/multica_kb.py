"""Config-driven one-way Git -> Multica Knowledge Base mirror & CI report publisher (Multica 0.17.0 compatible)."""
from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any, Mapping
import urllib.error
import urllib.parse

from .config import DevKitConfig
from .multica import multica_request

MIRROR_MARKER_PREFIX = "ai-devkit-kb-mirror"


def mirror_marker(project_slug: str, rel_path: str) -> str:
    digest = hashlib.sha1(f"{project_slug}:{rel_path}".encode("utf-8")).hexdigest()[:12]
    return f"<!-- {MIRROR_MARKER_PREFIX}:{digest}:{rel_path} -->"


def is_mirror_document(content: str, *, marker: str = "") -> bool:
    """Return True only when content carries the exact mirror anchor (or any mirror prefix)."""
    text = str(content or "")
    return (marker in text) if marker else (f"<!-- {MIRROR_MARKER_PREFIX}:" in text)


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


def _list_docs_and_folders(base_url: str, token: str, ws_id: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    res = multica_request(base_url, token, ws_id, "GET", "/api/docs")
    if isinstance(res, dict):
        docs = res.get("docs") or res.get("items") or []
        folders = res.get("folders") or []
    else:
        docs, folders = (res if isinstance(res, list) else []), []
    return [d for d in docs if isinstance(d, dict)], [f for f in folders if isinstance(f, dict)]


def _ensure_folder(
    base_url: str,
    token: str,
    ws_id: str,
    folders: list[dict[str, Any]],
    *,
    folder_id: str = "",
    folder_title: str = "",
    parent_id: str = "",
) -> str:
    if folder_id and any(str(f.get("id") or "") == folder_id for f in folders):
        return folder_id
    if folder_title:
        hit = next(
            (
                f for f in folders
                if str(f.get("title") or "") == folder_title
                and str(f.get("parent_id") or "") == parent_id
            ),
            None,
        )
        if hit and hit.get("id"):
            return str(hit["id"])
        payload: dict[str, Any] = {"title": folder_title, "visibility": "workspace"}
        if parent_id:
            payload["parent_id"] = parent_id
        created = multica_request(base_url, token, ws_id, "POST", "/api/doc-folders", payload)
        if isinstance(created, dict) and created.get("id"):
            folders.append(created)
            return str(created["id"])
    return folder_id


def _patch_doc_with_retry(
    base_url: str,
    token: str,
    ws_id: str,
    doc_id: str,
    *,
    title: str,
    content: str,
    folder_id: str,
    base_revision: int,
    message: str,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "title": title,
        "content": content,
        "base_revision": base_revision,
        "message": message,
    }
    if folder_id:
        body["folder_id"] = folder_id
    qdoc = urllib.parse.quote(doc_id, safe="")
    try:
        res = multica_request(base_url, token, ws_id, "PATCH", f"/api/docs/{qdoc}", body)
        return res if isinstance(res, dict) else {}
    except urllib.error.HTTPError as exc:
        if exc.code != 409:
            raise
        refreshed = multica_request(base_url, token, ws_id, "GET", f"/api/docs/{qdoc}")
        rev = int((refreshed or {}).get("revision") or base_revision) if isinstance(refreshed, dict) else base_revision
        body["base_revision"] = rev
        res = multica_request(base_url, token, ws_id, "PATCH", f"/api/docs/{qdoc}", body)
        return res if isinstance(res, dict) else {}


def sync_git_docs_to_multica(
    cfg: DevKitConfig,
    *,
    dry_run: bool = False,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """One-way sync configured `multica.kb_mirrors` Markdown files into Multica Docs (0.17.0 PATCH contract)."""
    if not cfg.multica_kb_mirrors:
        return {"ok": True, "skipped": True, "reason": "No multica.kb_mirrors configured in .ai-devkit.yml"}
    url, ws_id, tok = cfg.resolve_multica_auth(env)
    if not dry_run and not (url and ws_id and tok):
        return {"ok": False, "skipped": True, "reason": "Multica credentials not configured"}

    docs: list[dict[str, Any]] = []
    folders: list[dict[str, Any]] = []
    doc_cache: dict[str, dict[str, Any]] = {}
    if not dry_run:
        docs, folders = _list_docs_and_folders(url, tok, ws_id)

    synced: list[dict[str, str]] = []
    for entry in cfg.multica_kb_mirrors:
        raw_fid = str(entry.get("folder_id") or cfg.multica_kb_root_folder_id or "").strip()
        f_title = str(entry.get("folder_title") or "").strip()
        parent_id = str(entry.get("parent_id") or cfg.multica_kb_root_folder_id or "").strip()
        folder_id = raw_fid
        if not dry_run:
            folder_id = _ensure_folder(
                url, tok, ws_id, folders,
                folder_id=raw_fid, folder_title=f_title, parent_id=parent_id if f_title else "",
            )
        patterns = [str(p) for p in (entry.get("paths") or []) if str(p).strip()]
        files = _expand_mirror_paths(cfg.repo_root, patterns)
        folder_docs = [d for d in docs if not folder_id or str(d.get("folder_id") or "") == folder_id]
        for fp in files:
            rel = str(fp.relative_to(cfg.repo_root.resolve())).replace("\\", "/")
            marker = mirror_marker(cfg.project_slug or cfg.project_name, rel)
            body = render_mirror_document(cfg, rel, fp.read_text(encoding="utf-8", errors="replace"))
            title = fp.stem if fp.stem.upper() != "README" else f"{fp.parent.name}-README"
            if dry_run:
                synced.append({"path": rel, "folder_id": folder_id, "action": "would_sync"})
                continue
            hit: dict[str, Any] | None = None
            title_collision = False
            ordered = sorted(folder_docs, key=lambda d: (0 if d.get("title") == title else 1))
            for meta in ordered:
                did = str(meta.get("id") or "")
                if not did:
                    continue
                if "content" in meta or "body" in meta:
                    full = meta
                elif did in doc_cache:
                    full = doc_cache[did]
                else:
                    qdid = urllib.parse.quote(did, safe="")
                    raw = multica_request(url, tok, ws_id, "GET", f"/api/docs/{qdid}")
                    full = raw if isinstance(raw, dict) else {}
                    doc_cache[did] = full
                doc_text = str(full.get("content") or full.get("body") or "")
                if is_mirror_document(doc_text, marker=marker):
                    hit = full
                    break
                if str(full.get("title") or "") == title:
                    title_collision = True
            if hit:
                cur_text = str(hit.get("content") or hit.get("body") or "").strip()
                if cur_text == body.strip():
                    synced.append({"path": rel, "action": "unchanged"})
                else:
                    updated = _patch_doc_with_retry(
                        url, tok, ws_id, str(hit["id"]),
                        title=title, content=body, folder_id=folder_id,
                        base_revision=int(hit.get("revision") or 1),
                        message=f"sync {rel}",
                    )
                    if updated:
                        doc_cache[str(hit["id"])] = updated
                    synced.append({"path": rel, "action": "updated"})
            elif title_collision:
                synced.append({
                    "path": rel,
                    "action": "skipped_live_doc",
                    "reason": f"existing doc {title!r} lacks mirror anchor",
                })
            else:
                payload: dict[str, Any] = {"title": title, "content": body, "visibility": "workspace"}
                if folder_id:
                    payload["folder_id"] = folder_id
                created = multica_request(url, tok, ws_id, "POST", "/api/docs", payload)
                if isinstance(created, dict):
                    docs.append(created)
                    folder_docs.append(created)
                    if created.get("id"):
                        doc_cache[str(created["id"])] = created
                synced.append({"path": rel, "action": "created"})
    return {"ok": True, "dry_run": dry_run, "synced": synced}


def publish_report_to_multica(
    cfg: DevKitConfig,
    *,
    title: str,
    markdown_body: str,
    folder_id: str = "",
    folder_title: str = "",
    dry_run: bool = False,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    url, ws_id, tok = cfg.resolve_multica_auth(env)
    target_folder = (folder_id or cfg.multica_kb_root_folder_id).strip()
    if dry_run:
        return {"ok": True, "dry_run": True, "title": title, "folder_id": target_folder}
    if not (url and ws_id and tok):
        return {"ok": False, "skipped": True, "reason": "Multica credentials not configured"}
    if folder_title:
        _, folders = _list_docs_and_folders(url, tok, ws_id)
        target_folder = _ensure_folder(url, tok, ws_id, folders, folder_id=target_folder, folder_title=folder_title)
    payload: dict[str, Any] = {"title": title, "content": markdown_body, "visibility": "workspace"}
    if target_folder:
        payload["folder_id"] = target_folder
    created = multica_request(url, tok, ws_id, "POST", "/api/docs", payload)
    return {"ok": True, "action": "created", "id": created.get("id") if isinstance(created, dict) else None}
