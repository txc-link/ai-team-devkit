"""GitHub HTTP transport mixin: redirect auth stripping, ETag cache, backoff, and `gh` CLI fallback."""
from __future__ import annotations

import json
import subprocess
import time
from typing import Any, Callable
import urllib.error
import urllib.parse
import urllib.request

from .github_models import API_VERSION, _TRANSIENT_HTTP_CODES, _TRANSIENT_NET_ERRORS


class _NoAuthCrossHostRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Strip Authorization header when following cross-host 302 redirects (e.g. blob artifact storage)."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        new_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new_req is None:
            return None
        old_host = (urllib.parse.urlparse(req.full_url).hostname or "").lower()
        new_host = (urllib.parse.urlparse(newurl).hostname or "").lower()
        if old_host != new_host:
            for hdr in ("Authorization", "authorization"):
                new_req.headers.pop(hdr, None)
                new_req.unredirected_hdrs.pop(hdr, None)
        return new_req


def _build_opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(_NoAuthCrossHostRedirectHandler())


class _GitHubTransportMixin:
    token: str
    api_url: str
    _token_provider: Callable[[], str] | None
    _opener: urllib.request.OpenerDirector
    _etag_cache_path: Any
    _etag_cache: dict[str, dict[str, Any]]
    _sleep: Callable[[float], None]
    _max_backoff_s: float
    last_rate_limit: dict[str, int]

    def _load_etag_cache(self) -> dict[str, dict[str, Any]]:
        if self._etag_cache_path and self._etag_cache_path.is_file():
            try:
                raw = json.loads(self._etag_cache_path.read_text(encoding="utf-8"))
                return raw if isinstance(raw, dict) else {}
            except Exception:
                pass
        return {}

    def _save_etag_cache(self) -> None:
        if not self._etag_cache_path:
            return
        try:
            self._etag_cache_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._etag_cache_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._etag_cache, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self._etag_cache_path)
        except Exception:
            pass

    def _record_rate_limit(self, headers: Any) -> None:
        for hdr, key in (("X-RateLimit-Remaining", "remaining"), ("X-RateLimit-Limit", "limit"), ("X-RateLimit-Reset", "reset")):
            val = str((headers or {}).get(hdr) or "").strip()
            if val.isdigit():
                self.last_rate_limit[key] = int(val)

    def _rate_limit_wait(self, exc: urllib.error.HTTPError, attempt: int) -> float | None:
        hdrs = exc.headers or {}
        ra, rem, rst = str(hdrs.get("Retry-After") or "").strip(), str(hdrs.get("X-RateLimit-Remaining") or "").strip(), str(hdrs.get("X-RateLimit-Reset") or "").strip()
        if exc.code not in (403, 429) or (exc.code == 403 and not ra and rem != "0"):
            return None
        wait = float(ra) if ra.isdigit() else (float(max(1, int(rst) - int(time.time()))) if rst.isdigit() else float(2 ** attempt))
        return min(max(0.0, wait), self._max_backoff_s)

    def _headers(self, *, accept: str = "application/vnd.github+json", content_type: str = "") -> dict[str, str]:
        hdrs = {
            "Accept": accept,
            "User-Agent": "ai-team-devkit-forge-client",
            "X-GitHub-Api-Version": API_VERSION,
        }
        if self.token:
            hdrs["Authorization"] = f"Bearer {self.token}"
        if content_type:
            hdrs["Content-Type"] = content_type
        return hdrs

    def _build_url(self, path: str, params: dict[str, Any] | None = None) -> str:
        full = path if path.startswith(("http://", "https://")) else f"{self.api_url}/{path.lstrip('/')}"
        if params:
            sep = "&" if "?" in full else "?"
            full = f"{full}{sep}{urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})}"
        return full

    def _gh_api(
        self, method: str, path: str, body: dict[str, Any] | None = None, params: dict[str, Any] | None = None
    ) -> str:
        rel = path.lstrip("/")
        if rel.startswith(self.api_url):
            rel = rel[len(self.api_url) :].lstrip("/")
        if params:
            sep = "&" if "?" in rel else "?"
            rel = f"{rel}{sep}{urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})}"
        cmd = ["gh", "api", "-X", method, rel]
        inp: str | None = None
        if body is not None:
            cmd.extend(["--input", "-"])
            inp = json.dumps(body)
        proc = subprocess.run(cmd, input=inp, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
        if proc.returncode != 0:
            raise RuntimeError(f"gh api {method} {rel} failed: {(proc.stderr or proc.stdout).strip()[:300]}")
        return proc.stdout

    def _open_response(
        self, make_req: Callable[[], urllib.request.Request], timeout: int, *, idempotent: bool = True
    ) -> tuple[bytes, Any]:
        refreshed, rl_retries, tr_retries = False, 0, 0
        max_tr = 2 if idempotent else 1
        for _ in range(7):
            try:
                with self._opener.open(make_req(), timeout=timeout) as resp:
                    hdrs = getattr(resp, "headers", None)
                    self._record_rate_limit(hdrs)
                    return resp.read(), hdrs
            except urllib.error.HTTPError as exc:
                self._record_rate_limit(exc.headers)
                if exc.code == 401 and not refreshed and self._token_provider is not None:
                    self.token, refreshed = self._token_provider().strip(), True
                    continue
                if idempotent and exc.code in _TRANSIENT_HTTP_CODES and tr_retries < max_tr:
                    self._sleep(min(0.5 * (2 ** tr_retries), self._max_backoff_s))
                    tr_retries += 1
                    continue
                wait = self._rate_limit_wait(exc, rl_retries) if rl_retries < 2 else None
                if wait is not None:
                    self._sleep(wait)
                    rl_retries += 1
                    continue
                raise
            except _TRANSIENT_NET_ERRORS:
                if tr_retries >= max_tr:
                    raise
                self._sleep(min(0.5 * (2 ** tr_retries), self._max_backoff_s))
                tr_retries += 1
        raise RuntimeError("GitHub request retry exhausted")

    def _open_with_refresh(
        self, make_req: Callable[[], urllib.request.Request], timeout: int, *, idempotent: bool = True
    ) -> bytes:
        return self._open_response(make_req, timeout, idempotent=idempotent)[0]

    def req_conditional(self, path: str, params: dict[str, Any] | None = None) -> tuple[Any, bool]:
        if not self.token:
            return self.req("GET", path, params=params), False
        url = self._build_url(path, params)
        cached = self._etag_cache.get(url)
        try:
            raw_bytes, hdrs = self._open_response(
                lambda: urllib.request.Request(url, method="GET", headers={**self._headers(), **({"If-None-Match": str(cached["etag"])} if isinstance(cached, dict) and cached.get("etag") else {})}),
                timeout=25,
            )
        except urllib.error.HTTPError as exc:
            if exc.code == 304 and isinstance(cached, dict) and "body" in cached:
                return cached["body"], True
            raise
        raw = raw_bytes.decode("utf-8", errors="replace")
        parsed = json.loads(raw) if raw.strip() else {}
        etag = str((hdrs or {}).get("ETag") or "").strip()
        if etag:
            self._etag_cache[url] = {"etag": etag, "body": parsed}
            self._save_etag_cache()
        return parsed, False

    def req(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        *,
        idempotent: bool | None = None,
    ) -> Any:
        if self.token:
            url = self._build_url(path, params)
            data = json.dumps(body).encode("utf-8") if body is not None else None
            eff_idem = (method.upper() != "POST") if idempotent is None else idempotent
            raw_bytes = self._open_with_refresh(
                lambda: urllib.request.Request(
                    url,
                    data=data,
                    method=method,
                    headers=self._headers(content_type="application/json" if body is not None else ""),
                ),
                timeout=25,
                idempotent=eff_idem,
            )
            raw = raw_bytes.decode("utf-8", errors="replace")
            return json.loads(raw) if raw.strip() else {}
        out = self._gh_api(method, path, body=body, params=params)
        return json.loads(out) if out.strip() else {}

    def req_bytes(self, path_or_url: str, *, accept: str = "application/vnd.github+json") -> bytes:
        if self.token:
            url = self._build_url(path_or_url)
            return self._open_with_refresh(
                lambda: urllib.request.Request(url, method="GET", headers=self._headers(accept=accept)),
                timeout=30,
            )
        rel = path_or_url
        if rel.startswith(self.api_url):
            rel = rel[len(self.api_url) :].lstrip("/")
        proc = subprocess.run(["gh", "api", rel.lstrip("/")], capture_output=True, timeout=30)
        if proc.returncode != 0:
            raise RuntimeError(f"gh api bytes {rel} failed: {proc.stderr.decode('utf-8', 'replace')[:200]}")
        return proc.stdout

    def req_paginated(
        self, path: str, *, max_pages: int = 10, per_page: int = 100, list_key: str = ""
    ) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        sep = "&" if "?" in path else "?"
        for page in range(1, max_pages + 1):
            batch_raw = self.req("GET", f"{path}{sep}per_page={per_page}&page={page}")
            batch = batch_raw.get(list_key, []) if (list_key and isinstance(batch_raw, dict)) else batch_raw
            if not isinstance(batch, list) or not batch:
                break
            items.extend(x for x in batch if isinstance(x, dict))
            if len(batch) < per_page:
                break
        return items

    def graphql(self, query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {"query": query}
        if variables:
            payload["variables"] = variables
        res = self.req(
            "POST",
            "graphql",
            body=payload,
            idempotent=not query.lstrip().lower().startswith("mutation"),
        )
        return res if isinstance(res, dict) else {}
