"""Stdlib-only GitHub REST + GraphQL client facade with `gh` CLI fallback & PR normalization."""
from __future__ import annotations

from pathlib import Path
import re
import subprocess
import time
from typing import Any, Callable
import urllib.parse

from .github_artifacts import _GitHubArtifactsMixin
from .github_models import (
    API_VERSION,
    DEFAULT_GITHUB_API,
    DEFAULT_IGNORE_CHECK_PREFIXES,
    _TRANSIENT_HTTP_CODES,
    _TRANSIENT_NET_ERRORS,
    _aggregate_check_runs,
    is_github_bot,
    normalize_pr,
    permission_to_access_level,
)
from .github_transport import _GitHubTransportMixin, _NoAuthCrossHostRedirectHandler, _build_opener


class GitHubClient(_GitHubTransportMixin, _GitHubArtifactsMixin):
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

    def list_pull_requests_conditional(
        self, *, state: str = "open", per_page: int = 100, sort: str = "updated", direction: str = "desc"
    ) -> tuple[list[dict[str, Any]], bool]:
        data, not_mod = self.req_conditional(
            f"repos/{self.repo}/pulls",
            params={"state": state, "per_page": per_page, "sort": sort, "direction": direction},
        )
        return ([x for x in data if isinstance(x, dict)] if isinstance(data, list) else []), not_mod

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

    def submit_pr_review(
        self,
        number: int | str,
        *,
        event: str = "APPROVE",
        body: str = "",
        commit_id: str = "",
    ) -> dict[str, Any]:
        eff_event = str(event or "").strip().upper()
        if eff_event not in ("APPROVE", "COMMENT", "REQUEST_CHANGES"):
            raise ValueError(f"unsupported PR review event: {event!r}")
        payload: dict[str, Any] = {"event": eff_event, "body": body}
        if commit_id:
            payload["commit_id"] = str(commit_id).strip()
        return self.req("POST", f"repos/{self.repo}/pulls/{number}/reviews", payload)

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
