"""Pluggable orchestration adapters: Multica, GitHub workflow_dispatch, and HMAC Webhook."""
from __future__ import annotations

import json
import os
import time
from typing import Any, Mapping, Protocol
import urllib.error
import urllib.parse
import urllib.request

from ..config import DevKitConfig
from ..multica import find_sandbox_agent_id, multica_request
from .contracts import DispatchResult, TaskSpec, sign_hmac_sha256
from .multica_properties import (
    build_issue_properties,
    build_workflow_handoff,
    is_typed_properties_enabled,
    merge_issue_properties,
    read_issue_properties,
    send_issue_with_property_fallback,
)


class OrchestrationAdapter(Protocol):
    backend_name: str

    def submit(self, task: TaskSpec) -> DispatchResult: ...
    def observe(self, external_id: str) -> DispatchResult: ...
    def steer(self, external_id: str, note: str) -> DispatchResult: ...
    def cancel(self, external_id: str) -> DispatchResult: ...


class MulticaAdapter:
    backend_name = "multica"

    def __init__(self, url: str, token: str, workspace_id: str, workspace_slug: str = "") -> None:
        self.url = url.rstrip("/")
        self.token = token
        self.workspace_id = workspace_id
        self.workspace_slug = workspace_slug

    def submit(self, task: TaskSpec) -> DispatchResult:
        if not (self.url and self.token and self.workspace_id):
            return DispatchResult(False, self.backend_name, "error", detail="multica_unconfigured")
        payload: dict[str, Any] = {
            "title": task.title,
            "description": task.description,
            "status": "todo",
            "priority": task.priority,
        }
        if task.agent:
            agent_id = find_sandbox_agent_id(self.url, self.token, self.workspace_id, task.agent)
            if agent_id:
                payload["assignee_id"] = agent_id
                payload["assignee_type"] = "agent"
        props = (
            build_issue_properties(
                risk_tier=task.metadata.get("risk_tier", ""),
                mr_iid=task.metadata.get("mr_iid") or task.metadata.get("pr_number"),
                work_item=task.metadata.get("work_item", ""),
                allowed_paths=task.allowed_paths,
                ci_status=task.metadata.get("ci_status", ""),
            )
            if is_typed_properties_enabled()
            else {}
        )
        created = send_issue_with_property_fallback(
            multica_request, self.url, self.token, self.workspace_id, "POST", "/api/issues", payload, properties=props
        )
        ident = str((created or {}).get("identifier") or (created or {}).get("id") or "")
        card_url = f"{self.url}/{self.workspace_slug}/issues/{ident}" if (self.workspace_slug and ident) else ""
        return DispatchResult(True, self.backend_name, "submitted", external_id=ident, status="todo", url=card_url)

    def observe(self, external_id: str) -> DispatchResult:
        issue = multica_request(self.url, self.token, self.workspace_id, "GET", f"/api/issues/{external_id}")
        status = str((issue or {}).get("status") or "")
        return DispatchResult(True, self.backend_name, "observed", external_id=external_id, status=status)

    def observe_issue(self, external_id: str, *, work_item_prefix: str = "") -> dict[str, Any]:
        """Observe issue along with Multica 0.17.3 structured properties (with Markdown fallback)."""
        issue = multica_request(self.url, self.token, self.workspace_id, "GET", f"/api/issues/{external_id}") or {}
        return {
            "issue": issue,
            "status": str(issue.get("status") or ""),
            "properties": read_issue_properties(issue, work_item_prefix=work_item_prefix),
        }

    def transition_workflow(
        self,
        external_id: str,
        target_status: str,
        *,
        properties: Mapping[str, Any] | None = None,
        ci_status: str = "",
        risk_tier: str = "",
    ) -> DispatchResult:
        """Apply a Multica 0.17.3 typed workflow handoff & property merge (respecting terminal `done`)."""
        issue = multica_request(self.url, self.token, self.workspace_id, "GET", f"/api/issues/{external_id}") or {}
        handoff = build_workflow_handoff(str(issue.get("status") or ""), target_status, ci_status=ci_status, risk_tier=risk_tier)
        if handoff["blocked_by_terminal"]:
            return DispatchResult(True, self.backend_name, "skipped_terminal_done", external_id=external_id, status="done")
        merged_props = merge_issue_properties(issue, properties or {}) if is_typed_properties_enabled() else {}
        body: dict[str, Any] = {"status": handoff["status"]}
        if issue.get("title"):
            body["title"] = issue["title"]
        send_issue_with_property_fallback(
            multica_request, self.url, self.token, self.workspace_id, "PUT", f"/api/issues/{external_id}",
            body, properties=merged_props or None, workflow=handoff["workflow"],
        )
        return DispatchResult(True, self.backend_name, "transitioned", external_id=external_id, status=handoff["status"])

    def steer(self, external_id: str, note: str) -> DispatchResult:
        multica_request(self.url, self.token, self.workspace_id, "POST", f"/api/issues/{external_id}/comments", {"content": note})
        return DispatchResult(True, self.backend_name, "steered", external_id=external_id)

    def cancel(self, external_id: str) -> DispatchResult:
        multica_request(self.url, self.token, self.workspace_id, "PUT", f"/api/issues/{external_id}", {"status": "cancelled"})
        return DispatchResult(True, self.backend_name, "cancelled", external_id=external_id, status="cancelled")


class GitHubWorkflowAdapter:
    backend_name = "github_workflow"

    def __init__(
        self,
        repo: str,
        token: str,
        *,
        workflow: str = "agent-autofix.yml",
        ref: str = "main",
        api_url: str = "https://api.github.com",
    ) -> None:
        self.repo = repo.strip("/")
        self.token = token.strip()
        self.workflow = (workflow or "agent-autofix.yml").strip()
        self.ref = (ref or "main").strip()
        self.api_url = (api_url or "https://api.github.com").rstrip("/")

    def submit(self, task: TaskSpec) -> DispatchResult:
        if not (self.repo and self.token and self.workflow):
            return DispatchResult(False, self.backend_name, "error", detail="github_workflow_unconfigured")
        url = f"{self.api_url}/repos/{self.repo}/actions/workflows/{urllib.parse.quote(self.workflow, safe='')}/dispatches"
        body = json.dumps({
            "ref": self.ref,
            "inputs": {
                "task_id": task.task_id[:120],
                "kind": task.kind,
                "pr_number": str(task.metadata.get("pr_number") or ""),
                "head_branch": task.ref,
                "agent": task.agent,
            },
        }).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=body,
            method="POST",
            headers={
                "Authorization": f"Bearer {self.token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "Content-Type": "application/json",
                "User-Agent": "ai-team-devkit/orchestration",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                return DispatchResult(True, self.backend_name, "dispatched", external_id=self.workflow, status=str(resp.status))
        except urllib.error.HTTPError as exc:
            return DispatchResult(False, self.backend_name, "error", detail=f"http_{exc.code}")
        except Exception as exc:
            return DispatchResult(False, self.backend_name, "error", detail=type(exc).__name__)

    def observe(self, external_id: str) -> DispatchResult:
        return DispatchResult(False, self.backend_name, "unsupported", external_id=external_id, detail="observe_unsupported")

    def steer(self, external_id: str, note: str) -> DispatchResult:
        return DispatchResult(False, self.backend_name, "unsupported", external_id=external_id, detail="steer_unsupported")

    def cancel(self, external_id: str) -> DispatchResult:
        return DispatchResult(False, self.backend_name, "unsupported", external_id=external_id, detail="cancel_unsupported")


class GitLabPipelineAdapter:
    """Zero-external-platform GitLab pipeline/trigger orchestration fallback (parity with GitHubWorkflowAdapter)."""

    backend_name = "gitlab_pipeline"

    def __init__(
        self,
        project_id: str | int,
        *,
        api_url: str = "",
        token: str = "",
        trigger_token: str = "",
        ref: str = "main",
    ) -> None:
        raw_proj = str(project_id or "").strip().strip("/")
        self.project_id = raw_proj
        self.encoded_project_id = urllib.parse.quote(raw_proj, safe="") if "/" in raw_proj else raw_proj
        self.api_url = str(api_url or "").strip().rstrip("/")
        self.token = str(token or "").strip()
        self.trigger_token = str(trigger_token or "").strip()
        self.ref = (ref or "main").strip()

    def submit(self, task: TaskSpec) -> DispatchResult:
        if not (self.encoded_project_id and self.api_url and (self.trigger_token or self.token)):
            return DispatchResult(False, self.backend_name, "error", detail="gitlab_pipeline_unconfigured")
        eff_ref = (task.ref or self.ref or "main").strip()
        variables = {
            "AI_DEVKIT_TASK_ID": task.task_id[:120],
            "AI_DEVKIT_TASK_KIND": task.kind,
            "AI_DEVKIT_MR_IID": str(task.metadata.get("mr_iid") or task.metadata.get("pr_number") or ""),
            "AI_DEVKIT_HEAD_BRANCH": task.ref,
            "AI_DEVKIT_AGENT": task.agent,
        }
        if self.trigger_token:
            url = f"{self.api_url}/projects/{self.encoded_project_id}/trigger/pipeline"
            form: list[tuple[str, str]] = [("token", self.trigger_token), ("ref", eff_ref)]
            for k, v in variables.items():
                if v:
                    form.append((f"variables[{k}]", v))
            req = urllib.request.Request(
                url,
                data=urllib.parse.urlencode(form).encode("utf-8"),
                method="POST",
                headers={"Content-Type": "application/x-www-form-urlencoded", "User-Agent": "ai-team-devkit/orchestration"},
            )
        else:
            url = f"{self.api_url}/projects/{self.encoded_project_id}/pipeline"
            body = json.dumps({
                "ref": eff_ref,
                "variables": [{"key": k, "value": v} for k, v in variables.items() if v],
            }).encode("utf-8")
            req = urllib.request.Request(
                url,
                data=body,
                method="POST",
                headers={"PRIVATE-TOKEN": self.token, "Content-Type": "application/json", "User-Agent": "ai-team-devkit/orchestration"},
            )
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                parsed = json.loads(resp.read().decode("utf-8", errors="replace") or "{}")
                pid = str(parsed.get("id") or "") if isinstance(parsed, dict) else ""
                p_url = str(parsed.get("web_url") or "") if isinstance(parsed, dict) else ""
                p_st = str(parsed.get("status") or resp.status) if isinstance(parsed, dict) else str(resp.status)
                return DispatchResult(True, self.backend_name, "dispatched", external_id=pid, status=p_st, url=p_url)
        except urllib.error.HTTPError as exc:
            return DispatchResult(False, self.backend_name, "error", detail=f"http_{exc.code}")
        except Exception as exc:
            return DispatchResult(False, self.backend_name, "error", detail=type(exc).__name__)

    def observe(self, external_id: str) -> DispatchResult:
        if not (self.encoded_project_id and self.api_url and self.token and str(external_id or "").strip()):
            return DispatchResult(False, self.backend_name, "unsupported", external_id=external_id, detail="observe_requires_api_token")
        url = f"{self.api_url}/projects/{self.encoded_project_id}/pipelines/{urllib.parse.quote(str(external_id).strip(), safe='')}"
        req = urllib.request.Request(url, method="GET", headers={"PRIVATE-TOKEN": self.token, "User-Agent": "ai-team-devkit/orchestration"})
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                parsed = json.loads(resp.read().decode("utf-8", errors="replace") or "{}")
                st = str(parsed.get("status") or "") if isinstance(parsed, dict) else ""
                p_url = str(parsed.get("web_url") or "") if isinstance(parsed, dict) else ""
                return DispatchResult(True, self.backend_name, "observed", external_id=str(external_id), status=st, url=p_url)
        except urllib.error.HTTPError as exc:
            return DispatchResult(False, self.backend_name, "error", external_id=str(external_id), detail=f"http_{exc.code}")
        except Exception as exc:
            return DispatchResult(False, self.backend_name, "error", external_id=str(external_id), detail=type(exc).__name__)

    def steer(self, external_id: str, note: str) -> DispatchResult:
        return DispatchResult(False, self.backend_name, "unsupported", external_id=external_id, detail="steer_unsupported")

    def cancel(self, external_id: str) -> DispatchResult:
        if not (self.encoded_project_id and self.api_url and self.token and str(external_id or "").strip()):
            return DispatchResult(False, self.backend_name, "unsupported", external_id=external_id, detail="cancel_requires_api_token")
        url = f"{self.api_url}/projects/{self.encoded_project_id}/pipelines/{urllib.parse.quote(str(external_id).strip(), safe='')}/cancel"
        req = urllib.request.Request(url, data=b"", method="POST", headers={"PRIVATE-TOKEN": self.token, "User-Agent": "ai-team-devkit/orchestration"})
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                parsed = json.loads(resp.read().decode("utf-8", errors="replace") or "{}")
                st = str(parsed.get("status") or "canceled") if isinstance(parsed, dict) else "canceled"
                return DispatchResult(True, self.backend_name, "cancelled", external_id=str(external_id), status=st)
        except urllib.error.HTTPError as exc:
            return DispatchResult(False, self.backend_name, "error", external_id=str(external_id), detail=f"http_{exc.code}")
        except Exception as exc:
            return DispatchResult(False, self.backend_name, "error", external_id=str(external_id), detail=type(exc).__name__)


class WebhookAdapter:
    backend_name = "webhook"

    def __init__(self, url: str, secret: str = "") -> None:
        parsed = urllib.parse.urlparse(str(url or "").strip())
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError("webhook_url_must_be_http_or_https")
        self.url = str(url).strip()
        self.secret = str(secret or "")

    def _post(self, action: str, payload: dict[str, Any], external_id: str = "") -> DispatchResult:
        raw = json.dumps({"action": action, **payload}, ensure_ascii=False).encode("utf-8")
        ts = str(int(time.time()))
        headers = {"Content-Type": "application/json", "X-DevKit-Timestamp": ts, "User-Agent": "ai-team-devkit/orchestration"}
        if self.secret:
            headers["X-DevKit-Signature-256"] = sign_hmac_sha256(self.secret, ts, raw)
        try:
            with urllib.request.urlopen(urllib.request.Request(self.url, data=raw, method="POST", headers=headers), timeout=20) as resp:
                return DispatchResult(True, self.backend_name, action, external_id=external_id, status=str(resp.status))
        except urllib.error.HTTPError as exc:
            return DispatchResult(False, self.backend_name, "error", detail=f"http_{exc.code}")
        except Exception as exc:
            return DispatchResult(False, self.backend_name, "error", detail=type(exc).__name__)

    def submit(self, task: TaskSpec) -> DispatchResult:
        return self._post("submit", {"task": task.to_dict()}, external_id=task.task_id)
    def observe(self, external_id: str) -> DispatchResult:
        return DispatchResult(False, self.backend_name, "unsupported", external_id=external_id, detail="observe_unsupported")
    def steer(self, external_id: str, note: str) -> DispatchResult:
        return self._post("steer", {"external_id": external_id, "note": note}, external_id=external_id)
    def cancel(self, external_id: str) -> DispatchResult:
        return self._post("cancel", {"external_id": external_id}, external_id=external_id)


def build_dispatcher(cfg: DevKitConfig, *, backend: str = "", env: Mapping[str, str] | None = None) -> OrchestrationAdapter:
    src = env if env is not None else os.environ
    choice = (backend or src.get("AI_DEVKIT_FIX_BACKEND") or cfg.review_fix_backend or "auto").strip().lower()
    mc_url, mc_ws, mc_tok = cfg.resolve_multica_auth(src)
    wh_url = str(src.get("AI_DEVKIT_FIX_WEBHOOK_URL") or cfg.review_fix_webhook_url or "").strip()
    wh_secret = str(src.get("AI_DEVKIT_FIX_WEBHOOK_SECRET") or "").strip()
    if choice == "webhook" or (choice == "auto" and not (mc_url and mc_ws and mc_tok) and wh_url):
        adapter: OrchestrationAdapter = WebhookAdapter(wh_url, secret=wh_secret)
    elif choice == "github_workflow":
        gh_api, gh_repo, gh_tok = cfg.resolve_github_auth(src)
        wf = str(src.get("AI_DEVKIT_FIX_WORKFLOW") or cfg.review_fix_workflow or "agent-autofix.yml").strip()
        adapter = GitHubWorkflowAdapter(gh_repo, gh_tok, workflow=wf, ref=cfg.default_branch, api_url=gh_api)
    elif choice == "gitlab_pipeline":
        gl_api, gl_proj, gl_tok = cfg.resolve_gitlab_auth(src)
        trig_tok = str(src.get("AI_DEVKIT_GITLAB_TRIGGER_TOKEN") or src.get("GITLAB_TRIGGER_TOKEN") or "").strip()
        adapter = GitLabPipelineAdapter(gl_proj, api_url=gl_api, token=gl_tok, trigger_token=trig_tok, ref=cfg.default_branch)
    else:
        adapter = MulticaAdapter(mc_url, mc_tok, mc_ws, cfg.multica_workspace_slug)
    if getattr(cfg, "orchestration_budget", None):
        from .budget_guard import BudgetGuardedAdapter

        return BudgetGuardedAdapter(adapter, cfg, env=src)
    return adapter
