"""Stdlib-only GitLab REST client matching the L4 PR/MR daemon and Reviewer Bot protocol."""
from __future__ import annotations

import re
from typing import Any, Mapping
import urllib.parse

from .gitlab import gitlab_download_artifact_json, gitlab_get_paginated, gitlab_get_text, gitlab_request

_SHA_RE = re.compile(r"^[0-9a-f]{7,40}$", re.I)
_GITLAB_BOT_RE = re.compile(r"^(?:project|group)_\d+_bot(?:_[A-Za-z0-9_-]+)?$", re.I)
_VERDICT_RE = re.compile(
    r"^[ \t]*(?:[-*][ \t]*)?(?:\*{0,2})Review-Verdict(?:\*{0,2})[ \t]*[:：][ \t]*([A-Za-z_]+)[ \t]*$",
    re.M | re.I,
)
_REVIEWED_SHA_RE = re.compile(
    r"^[ \t]*(?:[-*][ \t]*)?(?:\*{0,2})Reviewed-SHA(?:\*{0,2})[ \t]*[:：][ \t]*`?([0-9a-f]{7,40})`?[ \t]*$",
    re.M | re.I,
)
_VERDICT_STATE = {
    "APPROVE": "APPROVED",
    "MINOR_REVISION": "CHANGES_REQUESTED",
    "MAJOR_REVISION": "CHANGES_REQUESTED",
    "REJECT": "CHANGES_REQUESTED",
}


def is_gitlab_project_bot(username: str) -> bool:
    """Return True if username matches GitLab internal project/group access-token bot format."""
    return bool(_GITLAB_BOT_RE.match(str(username or "").strip()))


def _encode_project_id(project_id: str | int) -> str:
    raw = str(project_id or "").strip().strip("/")
    return urllib.parse.quote(raw, safe="") if "/" in raw else raw


def normalize_gitlab_mr(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize a GitLab MR payload into a dual-compatible MR/PR dict for L4 loops."""
    mr = dict(raw)
    iid = raw.get("iid") or raw.get("number")
    diff_refs = raw.get("diff_refs") if isinstance(raw.get("diff_refs"), Mapping) else {}
    sha = str(raw.get("sha") or diff_refs.get("head_sha") or "")
    author = raw.get("author") if isinstance(raw.get("author"), Mapping) else {}
    login = str(author.get("username") or author.get("login") or "").strip()
    user = {"id": author.get("id"), "login": login, "username": login, "type": "Bot" if is_gitlab_project_bot(login) else "User"}
    title = str(raw.get("title") or "")
    desc = str(raw.get("description") or raw.get("body") or "")
    url = str(raw.get("web_url") or raw.get("html_url") or "")
    mr.update(
        iid=iid,
        number=iid,
        sha=sha,
        draft=bool(raw.get("draft") or raw.get("work_in_progress") or title.strip().lower().startswith(("draft:", "wip:", "[draft]", "[wip]"))),
        description=desc,
        body=desc,
        user=user,
        author=user,
        head={"sha": sha, "ref": str(raw.get("source_branch") or "")},
        base={"ref": str(raw.get("target_branch") or "")},
        html_url=url,
        web_url=url,
        merge_commit_sha=str(raw.get("merge_commit_sha") or raw.get("squash_commit_sha") or ""),
    )
    return mr


class GitLabClient:
    """Thin stdlib-only GitLab v4 REST client compatible with `GitHubClient` L4 duck typing."""

    forge = "gitlab"

    def __init__(self, project_id: str | int, token: str, *, api_url: str, timeout: int = 25) -> None:
        self.project_id = str(project_id or "").strip().strip("/")
        self.encoded_project_id = _encode_project_id(self.project_id)
        self.repo = self.project_id
        self.token = str(token or "").strip()
        self.api_url = str(api_url or "").rstrip("/")
        self.timeout = int(timeout)

    def req(self, method: str, path: str, body: dict[str, Any] | None = None) -> Any:
        return gitlab_request(self.api_url, self.token, path, method=method, body=body, timeout=self.timeout)

    def req_paginated(self, path: str, *, per_page: int = 100, max_pages: int = 10) -> list[dict[str, Any]]:
        return gitlab_get_paginated(self.api_url, self.token, path, per_page=per_page, max_pages=max_pages, timeout=self.timeout)

    def req_raw(self, path: str) -> str:
        return gitlab_get_text(self.api_url, self.token, path, timeout=self.timeout)

    def download_artifact_json(self, job_id: int | str, artifact_path: str) -> dict[str, Any] | None:
        return gitlab_download_artifact_json(self.api_url, self.token, self.project_id, job_id, artifact_path, timeout=self.timeout)

    def _p(self, suffix: str) -> str:
        return f"projects/{self.encoded_project_id}/{suffix.lstrip('/')}"

    def get_pull_request(self, number: int | str) -> dict[str, Any]:
        iid = str(number).strip().lstrip("!")
        raw = self.req("GET", self._p(f"merge_requests/{iid}?with_merge_status_recheck=true"))
        return normalize_gitlab_mr(raw) if isinstance(raw, Mapping) else {}

    def list_pull_requests(self, *, state: str = "open", max_pages: int = 3, sort: str = "updated", direction: str = "desc") -> list[dict[str, Any]]:
        gl_state = {"open": "opened", "opened": "opened", "closed": "merged", "merged": "merged", "all": "all"}.get(str(state or "open").strip().lower(), "opened")
        order_by = "updated_at" if str(sort or "").startswith("updated") else "created_at"
        sort_dir = "asc" if str(direction or "").lower() == "asc" else "desc"
        raw = self.req_paginated(self._p(f"merge_requests?state={gl_state}&order_by={order_by}&sort={sort_dir}"), max_pages=max_pages)
        return [normalize_gitlab_mr(item) for item in raw if isinstance(item, Mapping)]

    def list_pr_files(self, number: int | str) -> list[str]:
        iid = str(number).strip().lstrip("!")
        seen: set[str] = set()
        out: list[str] = []
        for entry in self.req_paginated(self._p(f"merge_requests/{iid}/diffs"), max_pages=5):
            path = str(entry.get("new_path") or entry.get("old_path") or "").strip()
            if path and path not in seen:
                seen.add(path)
                out.append(path)
        return out

    def list_pr_commits(self, number: int | str) -> list[dict[str, Any]]:
        iid = str(number).strip().lstrip("!")
        out: list[dict[str, Any]] = []
        for c in self.req_paginated(self._p(f"merge_requests/{iid}/commits"), max_pages=5):
            parents = c.get("parent_ids") if isinstance(c.get("parent_ids"), list) else []
            out.append({**c, "sha": str(c.get("id") or ""), "parents": [{"sha": str(p)} for p in parents], "commit": {"message": str(c.get("message") or c.get("title") or "")}})
        return out

    def list_review_threads(self, number: int | str) -> list[dict[str, Any]]:
        iid = str(number).strip().lstrip("!")
        threads: list[dict[str, Any]] = []
        for disc in self.req_paginated(self._p(f"merge_requests/{iid}/discussions"), max_pages=10):
            resolvable = [n for n in (disc.get("notes") or []) if isinstance(n, Mapping) and not n.get("system") and n.get("resolvable")]
            if resolvable:
                threads.append({"id": disc.get("id"), "isResolved": all(bool(n.get("resolved")) for n in resolvable), "notes": resolvable})
        return threads

    def list_pr_reviews(self, number: int | str) -> list[dict[str, Any]]:
        """Synthesize structured MR verdict notes into PR review records for L4 review_loop."""
        iid = str(number).strip().lstrip("!")
        reviews: list[dict[str, Any]] = []
        for note in self.req_paginated(self._p(f"merge_requests/{iid}/notes"), max_pages=5):
            if note.get("system"):
                continue
            body = str(note.get("body") or "")
            matches = list(_VERDICT_RE.finditer(body))
            state = _VERDICT_STATE.get(matches[0].group(1).strip().upper()) if len(matches) == 1 else None
            if not state:
                continue
            author = note.get("author") if isinstance(note.get("author"), Mapping) else {}
            login = str(author.get("username") or author.get("login") or "").strip()
            sha_m = _REVIEWED_SHA_RE.search(body)
            reviews.append({
                "id": note.get("id"),
                "state": state,
                "commit_id": sha_m.group(1) if sha_m else "",
                "submitted_at": str(note.get("updated_at") or note.get("created_at") or ""),
                "user": {"id": author.get("id"), "login": login, "username": login, "type": "Bot" if is_gitlab_project_bot(login) else "User"},
                "body": body,
            })
        return reviews

    def get_commit_check_status(self, ref_or_sha: str) -> dict[str, Any]:
        target = str(ref_or_sha or "").strip()
        if not target:
            return {"status": "unknown", "sha": "", "web_url": "", "failed_jobs": []}
        q = f"sha={urllib.parse.quote(target, safe='')}" if _SHA_RE.match(target) else f"ref={urllib.parse.quote(target, safe='')}"
        pipes = self.req("GET", self._p(f"pipelines?{q}&per_page=1"))
        if not isinstance(pipes, list) or not pipes or not isinstance(pipes[0], Mapping):
            return {"status": "unknown", "sha": target if _SHA_RE.match(target) else "", "web_url": "", "failed_jobs": []}
        top = pipes[0]
        raw_st = str(top.get("status") or "").strip().lower()
        status = {"success": "success", "failed": "failed", "canceled": "canceled", "skipped": "skipped"}.get(raw_st, "pending")
        failed_jobs: list[dict[str, Any]] = []
        if status in ("failed", "canceled") and top.get("id"):
            try:
                for j in self.req_paginated(self._p(f"pipelines/{top['id']}/jobs"), max_pages=2):
                    jst = str(j.get("status") or "").lower()
                    if jst in ("failed", "canceled") and not j.get("allow_failure"):
                        failed_jobs.append({"id": j.get("id"), "name": str(j.get("name") or ""), "conclusion": jst})
            except Exception:
                pass
        return {"status": status, "sha": str(top.get("sha") or ""), "web_url": str(top.get("web_url") or ""), "pipeline_id": top.get("id"), "failed_jobs": failed_jobs}

    def set_pr_labels(self, number: int | str, *, current_labels: list[str] | None = None, add: str = "", remove: str = "") -> bool:
        iid = str(number).strip().lstrip("!")
        labels = list(current_labels) if current_labels is not None else [str(lb) for lb in (self.get_pull_request(iid).get("labels") or [])]
        low = {lb.lower() for lb in labels}
        changed = False
        if add and add.lower() not in low:
            labels.append(add)
            changed = True
        if remove and remove.lower() in low:
            labels = [lb for lb in labels if lb.lower() != remove.lower()]
            changed = True
        if changed:
            self.req("PUT", self._p(f"merge_requests/{iid}"), {"labels": ",".join(labels)})
        return changed

    def create_or_update_pr(self, *, source_branch: str, target_branch: str, title: str, body: str, draft: bool = True) -> dict[str, Any]:
        eff_title = title if (not draft or title.lower().startswith("draft:")) else f"Draft: {title}"
        existing = self.req("GET", self._p(f"merge_requests?state=opened&source_branch={urllib.parse.quote(source_branch, safe='')}"))
        if isinstance(existing, list) and existing and isinstance(existing[0], Mapping):
            iid = existing[0]["iid"]
            updated = self.req("PUT", self._p(f"merge_requests/{iid}"), {"title": eff_title, "description": body})
            url = str((updated or existing[0]).get("web_url") or "")
            return {"iid": iid, "number": iid, "web_url": url, "html_url": url, "action": "updated"}
        created = self.req("POST", self._p("merge_requests"), {"source_branch": source_branch, "target_branch": target_branch, "title": eff_title, "description": body, "remove_source_branch": True})
        iid = created.get("iid") if isinstance(created, Mapping) else None
        url = str(created.get("web_url") or "") if isinstance(created, Mapping) else ""
        return {"iid": iid, "number": iid, "web_url": url, "html_url": url, "action": "created"}

    def create_or_find_issue(self, *, title: str, body: str, labels: list[str] | None = None, dedup_marker: str = "") -> dict[str, Any]:
        if dedup_marker:
            for it in self.req_paginated(self._p("issues?state=opened"), max_pages=3):
                if dedup_marker in str(it.get("description") or ""):
                    url = str(it.get("web_url") or "")
                    return {"number": it["iid"], "iid": it["iid"], "html_url": url, "web_url": url, "action": "existing"}
        payload: dict[str, Any] = {"title": title, "description": body}
        if labels:
            payload["labels"] = ",".join(str(lb) for lb in labels if str(lb).strip())
        created = self.req("POST", self._p("issues"), payload)
        iid = created.get("iid") if isinstance(created, Mapping) else None
        url = str(created.get("web_url") or "") if isinstance(created, Mapping) else ""
        return {"number": iid, "iid": iid, "html_url": url, "web_url": url, "action": "created"}

    def submit_pr_review(self, number: int | str, *, event: str = "APPROVE", body: str = "", commit_id: str = "", approve_mr: bool = False) -> dict[str, Any]:
        """Post an MR attestation note (least-privilege Reporter compatible) with optional native MR approval."""
        iid = str(number).strip().lstrip("!")
        note = self.req("POST", self._p(f"merge_requests/{iid}/notes"), {"body": body})
        approved = False
        if approve_mr and str(event or "").upper() == "APPROVE":
            try:
                self.req("POST", self._p(f"merge_requests/{iid}/approve"), {"sha": commit_id} if commit_id else {})
                approved = True
            except Exception:
                approved = False
        return {"id": note.get("id") if isinstance(note, Mapping) else None, "state": str(event or "APPROVE").upper(), "approved": approved}
