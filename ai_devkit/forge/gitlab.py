"""Shared stdlib-only GitLab REST API helpers (JSON requests, pagination, job artifacts)."""
from __future__ import annotations

import json
from typing import Any
import urllib.parse
import urllib.request


def _auth_headers(token: str, job_token: str = "", *, json_body: bool = False) -> dict[str, str]:
    headers: dict[str, str] = {}
    if token:
        headers["PRIVATE-TOKEN"] = token
    elif job_token:
        headers["JOB-TOKEN"] = job_token
    if json_body:
        headers["Content-Type"] = "application/json"
    return headers


def gitlab_request(
    api_url: str,
    token: str,
    path: str,
    *,
    method: str = "GET",
    body: dict[str, Any] | None = None,
    job_token: str = "",
    timeout: int = 25,
) -> Any:
    url = f"{api_url.rstrip('/')}/{path.lstrip('/')}"
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = _auth_headers(token, job_token, json_body=data is not None)
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
        return json.loads(raw) if raw.strip() else {}


def gitlab_get_text(
    api_url: str,
    token: str,
    path: str,
    *,
    job_token: str = "",
    timeout: int = 15,
    tail_chars: int = 0,
) -> str:
    url = f"{api_url.rstrip('/')}/{path.lstrip('/')}"
    headers = _auth_headers(token, job_token)
    req = urllib.request.Request(url, method="GET", headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        text = resp.read().decode("utf-8", errors="replace")
    return text[-tail_chars:] if tail_chars > 0 else text


def gitlab_get_paginated(
    api_url: str,
    token: str,
    path: str,
    *,
    per_page: int = 100,
    max_pages: int = 10,
    job_token: str = "",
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
            job_token=job_token,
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
