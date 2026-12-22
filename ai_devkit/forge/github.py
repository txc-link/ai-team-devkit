"""Stdlib-only GitHub REST + GraphQL client with `gh` CLI fallback & PR normalization."""
from __future__ import annotations

import http.client
import io
import json
from pathlib import Path
import re
import ssl
import subprocess
import time
from typing import Any, Callable
import urllib.error
import urllib.parse
import urllib.request
import zipfile

DEFAULT_GITHUB_API = "https://api.github.com"
_TRANSIENT_HTTP_CODES = (500, 502, 503, 504)
_TRANSIENT_NET_ERRORS = (
    urllib.error.URLError,
    ssl.SSLError,
    http.client.HTTPException,
    TimeoutError,
    ConnectionError,
    OSError,
)
DEFAULT_IGNORE_CHECK_PREFIXES = (
    "pr-ai-review",
    "mr-ai-review",
    "frontend-browser-smoke",
    "ci-diagnostic-and-notify",
    "multica-notify",
    "publish-images",
)
API_VERSION = "2022-11-28"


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


def is_github_bot(user: dict[str, Any] | None) -> bool:
    if not isinstance(user, dict):
        return False
    utype = str(user.get("type") or "").strip().lower()
    login = str(user.get("login") or "").strip().lower()
    return utype == "bot" or login.endswith("[bot]")


def permission_to_access_level(permission: str) -> int:
    perm = str(permission or "").strip().lower()
    if perm in ("admin", "maintain"):
        return 40
    if perm == "write":
        return 30
    return 10


def normalize_pr(
    pr: dict[str, Any],
    *,
    head_pipeline: dict[str, Any] | None = None,
    blocking_discussions_resolved: bool | None = None,
    upvotes: int | None = None,
    diverged_commits: int | None = None,
) -> dict[str, Any]:
    """Normalize a GitHub Pull Request JSON object into the canonical MR dict shape."""
    num = int(pr.get("number") or pr.get("iid") or 0)
    raw_state = str(pr.get("state") or "open").lower()
    merged_at = pr.get("merged_at")
    if merged_at or pr.get("merged"):
        state = "merged"
    elif raw_state == "open":
        state = "opened"
    else:
        state = "closed"

    head = pr.get("head") if isinstance(pr.get("head"), dict) else {}
    base = pr.get("base") if isinstance(pr.get("base"), dict) else {}
    user = pr.get("user") if isinstance(pr.get("user"), dict) else {}
    raw_labels = pr.get("labels") if isinstance(pr.get("labels"), list) else []
    labels = [
        str(lb.get("name") if isinstance(lb, dict) else lb).strip()
        for lb in raw_labels
        if str((lb.get("name") if isinstance(lb, dict) else lb) or "").strip()
    ]
    title = str(pr.get("title") or "")
    is_draft = bool(pr.get("draft")) or title.strip().lower().startswith(("draft:", "wip:", "[draft]", "[wip]"))

    mergeable_state = str(pr.get("mergeable_state") or "").strip().lower()
    has_conflicts = mergeable_state == "dirty" or pr.get("mergeable") is False
    if has_conflicts:
        dms = "conflict"
    elif is_draft:
        dms = "draft_status"
    elif mergeable_state == "behind":
        dms = "need_rebase"
    elif mergeable_state in ("clean", "has_hooks", "unstable"):
        dms = "mergeable"
    else:
        dms = mergeable_state

    sha = str(head.get("sha") or pr.get("sha") or "")
    base_sha = str(base.get("sha") or "")
    reactions = pr.get("reactions") if isinstance(pr.get("reactions"), dict) else {}
    rx_plus1 = int(reactions.get("+1") or 0) if upvotes is None else int(upvotes)

    return {
        "iid": num,
        "number": num,
        "title": title,
        "description": str(pr.get("body") or ""),
        "state": state,
        "draft": is_draft,
        "work_in_progress": is_draft,
        "source_branch": str(head.get("ref") or ""),
        "target_branch": str(base.get("ref") or "main"),
        "sha": sha,
        "base_sha": base_sha,
        "web_url": str(pr.get("html_url") or ""),
        "labels": labels,
        "author": {
            "id": user.get("id"),
            "username": str(user.get("login") or ""),
            "login": str(user.get("login") or ""),
            "bot": is_github_bot(user),
        },
        "has_conflicts": has_conflicts,
        "detailed_merge_status": dms,
        "mergeable_state": mergeable_state,
        "diverged_commits_count": int(diverged_commits or 0),
        "blocking_discussions_resolved": True if blocking_discussions_resolved is None else blocking_discussions_resolved,
        "upvotes": rx_plus1,
        "head_pipeline": head_pipeline or {},
        "created_at": str(pr.get("created_at") or ""),
        "updated_at": str(pr.get("updated_at") or ""),
        "merged_at": str(merged_at or ""),
        "diff_refs": {"base_sha": base_sha, "start_sha": base_sha, "head_sha": sha},
        "_forge": "github",
        "_raw": pr,
    }


def _aggregate_check_runs(
    check_runs: list[dict[str, Any]],
    statuses: list[dict[str, Any]] | None = None,
    *,
    sha: str = "",
    ignore_prefixes: tuple[str, ...] = DEFAULT_IGNORE_CHECK_PREFIXES,
    html_url: str = "",
) -> dict[str, Any]:
    """Aggregate GitHub Check Runs & Commit Statuses into a normalized head_pipeline dict."""
    latest_by_name: dict[str, dict[str, Any]] = {}
    for cr in check_runs:
        if not isinstance(cr, dict):
            continue
        name = str(cr.get("name") or "").strip()
        if not name:
            continue
        prev = latest_by_name.get(name)
        if prev is None or int(cr.get("id") or 0) >= int(prev.get("id") or 0):
            latest_by_name[name] = cr

    failed_jobs: list[dict[str, Any]] = []
    running = 0
    passed = 0
    run_id = ""
    fallback_url = html_url

    for name, cr in latest_by_name.items():
        low = name.lower()
        if any(low.startswith(pfx.lower()) for pfx in ignore_prefixes):
            continue
        if not fallback_url and cr.get("html_url"):
            fallback_url = str(cr["html_url"])
        details_url = str(cr.get("details_url") or cr.get("html_url") or "")
        if not run_id:
            match = re.search(r"/actions/runs/(\d+)", details_url)
            if match:
                run_id = match.group(1)
        st = str(cr.get("status") or "").lower()
        conc = str(cr.get("conclusion") or "").lower()
        if st != "completed":
            running += 1
        elif conc in ("success", "neutral", "skipped"):
            passed += 1
        elif conc in ("failure", "timed_out", "action_required", "cancelled", "stale", "startup_failure"):
            failed_jobs.append({"id": cr.get("id"), "name": name, "conclusion": conc, "web_url": details_url})

    for st_item in statuses or []:
        if not isinstance(st_item, dict):
            continue
        ctx = str(st_item.get("context") or "").strip()
        if any(ctx.lower().startswith(pfx.lower()) for pfx in ignore_prefixes):
            continue
        state = str(st_item.get("state") or "").lower()
        if state == "success":
            passed += 1
        elif state in ("failure", "error"):
            failed_jobs.append(
                {"id": None, "name": ctx or "status", "conclusion": state, "web_url": str(st_item.get("target_url") or "")}
            )
        elif state == "pending":
            running += 1

    if failed_jobs:
        status = "failed"
    elif running > 0:
        status = "running"
    elif passed > 0:
        status = "success"
    else:
        status = "pending"
    return {
        "id": run_id or sha[:8],
        "status": status,
        "sha": sha,
        "web_url": fallback_url,
        "failed_jobs": failed_jobs,
    }


class GitHubClient:
    """Thin stdlib-only GitHub REST + GraphQL client with `gh` CLI fallback."""

    def __init__(
        self,
        repo: str,
        token: str = "",
        api_url: str = DEFAULT_GITHUB_API,
        token_provider: Callable[[], str] | None = None,
        etag_cache_path: Path | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        max_backoff_s: float = 60.0,
    ):
        self.repo = repo.strip().strip("/")
        self.token = token.strip()
        self.api_url = api_url.rstrip("/")
        self._token_provider = token_provider
        self._opener = _build_opener()
        self._role_cache: dict[str, dict[str, Any]] = {}
        self._etag_cache_path = Path(etag_cache_path) if etag_cache_path else None
        self._etag_cache: dict[str, dict[str, Any]] = self._load_etag_cache()
        self._sleep = sleep_fn
        self._max_backoff_s = max_backoff_s
        self.last_rate_limit: dict[str, int] = {}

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

    def list_pull_requests_conditional(
        self, *, state: str = "open", per_page: int = 100, sort: str = "updated", direction: str = "desc"
    ) -> tuple[list[dict[str, Any]], bool]:
        data, not_mod = self.req_conditional(
            f"repos/{self.repo}/pulls",
            params={"state": state, "per_page": per_page, "sort": sort, "direction": direction},
        )
        return ([x for x in data if isinstance(x, dict)] if isinstance(data, list) else []), not_mod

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

    def list_pull_requests(
        self, *, state: str = "open", max_pages: int = 5, sort: str = "created", direction: str = "asc"
    ) -> list[dict[str, Any]]:
        return self.req_paginated(
            f"repos/{self.repo}/pulls?state={state}&sort={sort}&direction={direction}",
            max_pages=max_pages,
        )

    def get_pull_request(self, number: int | str) -> dict[str, Any]:
        return self.req("GET", f"repos/{self.repo}/pulls/{number}")

    def list_pr_files(self, number: int | str) -> list[str]:
        files = self.req_paginated(f"repos/{self.repo}/pulls/{number}/files", max_pages=10)
        out: list[str] = []
        seen: set[str] = set()
        for item in files:
            for key in ("filename", "previous_filename"):
                rel = str(item.get(key) or "").strip()
                if rel and rel not in seen:
                    seen.add(rel)
                    out.append(rel)
        return out

    def list_issue_comments(self, number: int | str) -> list[dict[str, Any]]:
        return self.req_paginated(f"repos/{self.repo}/issues/{number}/comments", max_pages=10)

    def upsert_pr_comment(self, number: int | str, marker: str, body: str) -> str:
        comments = self.list_issue_comments(number)
        existing = next((c for c in comments if marker in str(c.get("body") or "")), None)
        if existing is not None:
            if str(existing.get("body") or "").strip() == body.strip():
                return "unchanged"
            self.req("PATCH", f"repos/{self.repo}/issues/comments/{existing['id']}", {"body": body})
            return f"updated:{existing['id']}"
        created = self.req("POST", f"repos/{self.repo}/issues/{number}/comments", {"body": body})
        return f"created:{created.get('id') if isinstance(created, dict) else '?'}"

    def list_pr_review_comments(self, number: int | str) -> list[dict[str, Any]]:
        return self.req_paginated(f"repos/{self.repo}/pulls/{number}/comments", max_pages=10)

    def post_inline_p1_comments(
        self,
        number: int | str,
        commit_sha: str,
        p1_findings: list[dict[str, Any]],
        *,
        marker_prefix: str = "ai-devkit-inline",
        max_inline: int = 5,
    ) -> int:
        if not p1_findings:
            return 0
        try:
            existing_comments = self.list_pr_review_comments(number) + self.list_issue_comments(number)
        except Exception:
            existing_comments = []
        existing = {
            m.group(0)
            for c in existing_comments
            for m in re.finditer(rf"<!--\s*{re.escape(marker_prefix)}:[^>\s]+\s*-->", str(c.get("body") or ""))
        }
        posted = 0
        for item in p1_findings:
            if posted >= max_inline:
                break
            rel = str(item.get("file") or "").strip().split(":", 1)[0]
            line_m = re.match(r"^\s*(\d+)", str(item.get("line") or ""))
            line_num = int(line_m.group(1)) if line_m else 0
            if not rel or line_num <= 0:
                continue
            marker = f"<!-- {marker_prefix}:{rel}:{line_num} -->"
            if marker in existing:
                continue
            issue_desc = str(item.get("issue") or "").strip()
            if not issue_desc:
                issue_desc = " — ".join(
                    p for p in (str(item.get("title") or "").strip(), str(item.get("reason") or "").strip()) if p
                )
            body_txt = (
                f"{marker}\n**[AI P1 阻断项]** `{rel}:{line_num}` — {issue_desc}\n\n"
                f"**修复建议**：{item.get('fix', '')}"
            )
            ok = False
            if commit_sha:
                try:
                    self.req(
                        "POST",
                        f"repos/{self.repo}/pulls/{number}/comments",
                        {"body": body_txt, "commit_id": commit_sha, "path": rel, "line": line_num, "side": "RIGHT"},
                    )
                    ok = True
                except Exception:
                    ok = False
            if not ok:
                try:
                    self.req("POST", f"repos/{self.repo}/issues/{number}/comments", {"body": body_txt})
                    ok = True
                except Exception:
                    continue
            if ok:
                existing.add(marker)
                posted += 1
        return posted

    def list_review_threads(self, number: int | str) -> list[dict[str, Any]]:
        if "/" not in self.repo:
            return []
        owner, name = self.repo.split("/", 1)
        query = (
            "query($owner:String!,$name:String!,$num:Int!){"
            "repository(owner:$owner,name:$name){pullRequest(number:$num){"
            "reviewThreads(first:100){nodes{id isResolved path line "
            "comments(first:20){nodes{databaseId body createdAt author{login}}}}}}}}"
        )
        try:
            res = self.graphql(query, {"owner": owner, "name": name, "num": int(number)})
            nodes = (
                (((res.get("data") or {}).get("repository") or {}).get("pullRequest") or {})
                .get("reviewThreads", {})
                .get("nodes")
                or []
            )
            return [n for n in nodes if isinstance(n, dict)]
        except Exception:
            return []

    def list_pr_reviews(self, number: int | str) -> list[dict[str, Any]]:
        return self.req_paginated(f"repos/{self.repo}/pulls/{number}/reviews", max_pages=5)

    def list_pr_commits(self, number: int | str) -> list[dict[str, Any]]:
        return self.req_paginated(f"repos/{self.repo}/pulls/{number}/commits", max_pages=5)

    def list_pr_reactions(self, number: int | str) -> list[dict[str, Any]]:
        return self.req_paginated(f"repos/{self.repo}/issues/{number}/reactions", max_pages=5)

    def add_pr_reaction(self, number: int | str, content: str = "+1") -> dict[str, Any]:
        return self.req("POST", f"repos/{self.repo}/issues/{number}/reactions", {"content": content})

    def list_issue_events(self, number: int | str) -> list[dict[str, Any]]:
        return self.req_paginated(f"repos/{self.repo}/issues/{number}/events", max_pages=10)

    def get_collaborator_role(self, username: str, user_obj: dict[str, Any] | None = None) -> dict[str, Any]:
        login = str(username or "").strip()
        if not login or is_github_bot(user_obj) or login.lower().endswith("[bot]"):
            return {"username": login, "access_level": 0, "bot": True}
        key = login.lower()
        if key in self._role_cache:
            return self._role_cache[key]
        try:
            data = self.req("GET", f"repos/{self.repo}/collaborators/{urllib.parse.quote(login)}/permission")
            perm = str((data or {}).get("permission") or "none")
            user = (data or {}).get("user") if isinstance((data or {}).get("user"), dict) else user_obj
            info = {
                "username": login,
                "permission": perm,
                "access_level": permission_to_access_level(perm),
                "bot": is_github_bot(user),
            }
        except Exception:
            info = {"username": login, "permission": "none", "access_level": 0, "bot": is_github_bot(user_obj)}
        self._role_cache[key] = info
        return info

    def set_pr_labels(
        self, number: int | str, *, current_labels: list[str] | None = None, add: str = "", remove: str = ""
    ) -> bool:
        labels = (
            list(current_labels)
            if current_labels is not None
            else [str(lb.get("name") or "") for lb in (self.get_pull_request(number).get("labels") or []) if isinstance(lb, dict)]
        )
        low = {lb.lower() for lb in labels}
        changed = False
        if add and add.lower() not in low:
            labels.append(add)
            low.add(add.lower())
            changed = True
        if remove and remove.lower() in low:
            labels = [lb for lb in labels if lb.lower() != remove.lower()]
            changed = True
        if changed:
            self.req("PUT", f"repos/{self.repo}/issues/{number}/labels", {"labels": labels})
        return changed

    def get_commit_check_status(
        self, sha: str, *, ignore_prefixes: tuple[str, ...] = DEFAULT_IGNORE_CHECK_PREFIXES, html_url: str = ""
    ) -> dict[str, Any]:
        checks_raw = self.req("GET", f"repos/{self.repo}/commits/{sha}/check-runs?per_page=100")
        check_runs = checks_raw.get("check_runs", []) if isinstance(checks_raw, dict) else []
        try:
            st_raw = self.req("GET", f"repos/{self.repo}/commits/{sha}/status")
            statuses = st_raw.get("statuses", []) if isinstance(st_raw, dict) else []
        except Exception:
            statuses = []
        return _aggregate_check_runs(check_runs, statuses, sha=sha, ignore_prefixes=ignore_prefixes, html_url=html_url)

    def fetch_run_jobs(self, run_id: int | str) -> list[dict[str, Any]]:
        raw = self.req("GET", f"repos/{self.repo}/actions/runs/{run_id}/jobs?per_page=100")
        jobs = raw.get("jobs", []) if isinstance(raw, dict) else []
        return [j for j in jobs if isinstance(j, dict)]

    def fetch_job_log_tail(self, job_id: int | str, max_bytes: int = 24576) -> str:
        raw = self.req_bytes(f"repos/{self.repo}/actions/jobs/{job_id}/logs")
        return raw.decode("utf-8", errors="replace")[-max_bytes:]

    def update_pr_branch(self, number: int | str) -> dict[str, Any]:
        return self.req("PUT", f"repos/{self.repo}/pulls/{number}/update-branch", {})

    def merge_pr(self, number: int | str, sha: str, *, method: str = "rebase") -> dict[str, Any]:
        return self.req("PUT", f"repos/{self.repo}/pulls/{number}/merge", {"sha": sha, "merge_method": method})

    def delete_branch(self, branch: str) -> bool:
        try:
            self.req("DELETE", f"repos/{self.repo}/git/refs/heads/{urllib.parse.quote(branch, safe='/')}")
            return True
        except Exception:
            return False

    def compare_commits(self, base: str, head: str) -> dict[str, Any]:
        q_base = urllib.parse.quote(base, safe="")
        q_head = urllib.parse.quote(head, safe="")
        res = self.req("GET", f"repos/{self.repo}/compare/{q_base}...{q_head}")
        return res if isinstance(res, dict) else {}

    def list_workflow_runs(self, *, branch: str = "", event: str = "", per_page: int = 20) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"per_page": per_page}
        if branch:
            params["branch"] = branch
        if event:
            params["event"] = event
        raw = self.req("GET", f"repos/{self.repo}/actions/runs", params=params)
        runs = raw.get("workflow_runs", []) if isinstance(raw, dict) else []
        return [r for r in runs if isinstance(r, dict)]

    def download_artifact_json(
        self, run_id: int | str, artifact_name: str, member_suffix: str = ".json"
    ) -> dict[str, Any] | None:
        raw = self.req("GET", f"repos/{self.repo}/actions/runs/{run_id}/artifacts?per_page=50")
        arts = raw.get("artifacts", []) if isinstance(raw, dict) else []
        match = next(
            (a for a in arts if isinstance(a, dict) and a.get("name") == artifact_name and not a.get("expired")),
            None,
        )
        if not match or not match.get("id"):
            return None
        zip_bytes = self.req_bytes(f"repos/{self.repo}/actions/artifacts/{match['id']}/zip")
        with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
            for member in zf.namelist():
                if member.endswith(member_suffix):
                    parsed = json.loads(zf.read(member).decode("utf-8", errors="replace"))
                    return parsed if isinstance(parsed, dict) else None
        return None

    def create_or_update_pr(
        self, *, source_branch: str, target_branch: str, title: str, body: str, draft: bool = True
    ) -> dict[str, Any]:
        owner = self.repo.split("/", 1)[0] if "/" in self.repo else ""
        head_q = f"{owner}:{source_branch}" if owner else source_branch
        existing = self.req("GET", f"repos/{self.repo}/pulls", params={"state": "open", "head": head_q})
        if isinstance(existing, list) and existing:
            pr = existing[0]
            self.req("PATCH", f"repos/{self.repo}/pulls/{pr['number']}", {"title": title, "body": body})
            return {"iid": pr["number"], "number": pr["number"], "web_url": pr.get("html_url", ""), "action": "updated"}
        if self.token:
            created = self.req(
                "POST",
                f"repos/{self.repo}/pulls",
                {"title": title, "head": source_branch, "base": target_branch, "body": body, "draft": draft},
            )
            return {"iid": created["number"], "number": created["number"], "web_url": created.get("html_url", ""), "action": "created"}
        cmd = ["gh", "pr", "create", "--head", source_branch, "--base", target_branch, "--title", title, "--body", body]
        if draft:
            cmd.append("--draft")
        proc = subprocess.run(cmd, capture_output=True, text=True, check=True)
        url = proc.stdout.strip().splitlines()[-1] if proc.stdout.strip() else ""
        match = re.search(r"/pull/(\d+)", url)
        num = int(match.group(1)) if match else None
        return {"iid": num, "number": num, "web_url": url, "action": "created"}

    def create_or_find_issue(
        self, *, title: str, body: str, labels: list[str] | None = None, dedup_marker: str = ""
    ) -> dict[str, Any]:
        if dedup_marker:
            issues = self.req_paginated(f"repos/{self.repo}/issues?state=open", max_pages=3)
            for it in issues:
                if "pull_request" not in it and dedup_marker in str(it.get("body") or ""):
                    return {"number": it["number"], "html_url": it.get("html_url", ""), "action": "existing"}
        payload: dict[str, Any] = {"title": title, "body": body}
        if labels:
            payload["labels"] = labels
        created = self.req("POST", f"repos/{self.repo}/issues", payload)
        return {"number": created["number"], "html_url": created.get("html_url", ""), "action": "created"}
