"""Shared stdlib-only GitLab REST API helpers (JSON requests, pagination, job artifacts)."""
from __future__ import annotations

import json
from typing import Any
import urllib.parse
import urllib.request


def gitlab_request(
    api_url: str,
    token: str,
    path: str,
    *,
    method: str = "GET",
    body: dict[str, Any] | None = None,
    timeout: int = 25,
) -> Any:
    url = f"{api_url.rstrip('/')}/{path.lstrip('/')}"
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"PRIVATE-TOKEN": token}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
        return json.loads(raw) if raw.strip() else {}


def gitlab_get_paginated(
    api_url: str,
    token: str,
    path: str,
    *,
    per_page: int = 100,
    max_pages: int = 10,
    timeout: int = 25,
) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    sep = "&" if "?" in path else "?"
    for page in range(1, max_pages + 1):
        batch = gitlab_request(
            api_url,
            token,
            f"{path}{sep}per_page={per_page}&page={page}",
            method="GET",
            timeout=timeout,
        )
        if not isinstance(batch, list) or not batch:
            break
        items.extend(entry for entry in batch if isinstance(entry, dict))
        if len(batch) < per_page:
            break
    return items


def gitlab_download_artifact_json(
    api_url: str,
    token: str,
    project_id: str,
    job_id: int | str,
    artifact_path: str,
    *,
    timeout: int = 20,
) -> dict[str, Any] | None:
    enc_proj = urllib.parse.quote(str(project_id), safe="")
    enc_path = urllib.parse.quote(str(artifact_path).lstrip("/"), safe="/")
    url = f"{api_url.rstrip('/')}/projects/{enc_proj}/jobs/{job_id}/artifacts/{enc_path}"
    req = urllib.request.Request(url, method="GET", headers={"PRIVATE-TOKEN": token})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            data = json.loads(raw)
            return data if isinstance(data, dict) else None
    except Exception:
        return None
