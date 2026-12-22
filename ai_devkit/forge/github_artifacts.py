"""GitHub Actions check-status, job logs, workflow runs, and artifact zip mixin (stdlib-only)."""
from __future__ import annotations

import io
import json
from typing import Any
import zipfile

from .github_models import DEFAULT_IGNORE_CHECK_PREFIXES, _aggregate_check_runs


class _GitHubArtifactsMixin:
    repo: str
    req: Any
    req_bytes: Any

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
