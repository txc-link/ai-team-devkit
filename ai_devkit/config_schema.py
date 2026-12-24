"""Typed `DevKitConfig` dataclass and credential/forge resolver methods (stdlib-only)."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import sys
from typing import Any, Callable, Mapping

from .config_defaults import (
    DEFAULT_GATES,
    DEFAULT_IMMUTABLE_JUDGE_PATHS,
    DEFAULT_REQUIRED_SKILLS,
    DEFAULT_TIER2_PREFIXES,
    DEFAULT_TIER3_LOCKFILES,
    DEFAULT_TIER3_PATTERNS,
    DEFAULT_TIER3_TEXT_KEYWORDS,
)
from .config_yaml import get_env


@dataclass
class DevKitConfig:
    repo_root: Path
    config_path: Path | None = None
    project_name: str = "my-project"
    project_slug: str = ""
    project_profile: str = ""
    project_stacks: tuple[str, ...] = ("python",)
    allowed_slugs: tuple[str, ...] = ()
    default_branch: str = "main"
    work_item_prefix: str = "TASK"
    env_prefix: str = "AI_DEVKIT"

    forge_provider: str = "auto"

    gitlab_host: str = ""
    gitlab_api_url: str = ""
    gitlab_project_id: str = ""
    gitlab_ci_python_image: str = "python:3.12-slim"
    gitlab_runner_tags: tuple[str, ...] = ("docker", "linux")

    github_repo: str = ""
    github_api_url: str = "https://api.github.com"
    github_runner: str = "ubuntu-latest"
    github_labels_path: str = ".github/labels.yml"

    multica_url: str = ""
    multica_workspace_slug: str = ""
    multica_workspace_id: str = ""
    multica_sandbox_agent: str = "sandbox-agent"
    multica_ignore_work_items: tuple[str, ...] = ()
    multica_kb_root_folder_id: str = ""
    multica_kb_mirrors: list[dict[str, Any]] = field(default_factory=list)
    multica_agent_profiles: dict[str, dict[str, Any]] = field(default_factory=dict)
    multica_projects: list[dict[str, Any]] = field(default_factory=list)
    multica_autopilots: list[dict[str, Any]] = field(default_factory=list)

    metamcp_url: str = ""
    metamcp_default_namespace: str = "default-readonly"
    metamcp_server_name: str = "team-mcp"
    metamcp_namespaces: dict[str, str] = field(default_factory=dict)

    skills_authority_dir: str = ".agents/skills"
    skills_mirrors: tuple[str, ...] = (".claude/skills", ".cursor/skills")
    team_skill_registry_url: str = ""

    langfuse_url: str = ""
    northstar_max_escape_rate_pct: float = 5.0

    max_ai_net_lines: int = 350
    max_ai_business_files: int = 8
    max_gc_diff_lines: int = 200
    max_repair_rounds: int = 2
    tier3_patterns: tuple[str, ...] = DEFAULT_TIER3_PATTERNS
    tier3_lockfiles: tuple[str, ...] = DEFAULT_TIER3_LOCKFILES
    tier3_auth_paths: tuple[str, ...] = ()
    tier3_auth_segment_excludes: dict[str, tuple[str, ...]] = field(default_factory=dict)
    tier3_text_keywords: tuple[str, ...] = DEFAULT_TIER3_TEXT_KEYWORDS
    tier2_prefixes: tuple[str, ...] = DEFAULT_TIER2_PREFIXES

    enabled_gates: tuple[str, ...] = DEFAULT_GATES
    require_two_team_review: bool = False
    require_reviewed_sha: bool = False
    strict_reviewer_identity: bool = False
    trusted_review_actors: tuple[str, ...] = ()
    require_test_integrity: bool = False
    min_diff_coverage_pct: float = 0.0
    coverage_report_path: str = ""
    require_allowed_paths: bool = False
    gate_workers: int = 0
    custom_gates: list[dict[str, Any]] = field(default_factory=list)
    immutable_judge_paths: tuple[str, ...] = DEFAULT_IMMUTABLE_JUDGE_PATHS
    max_file_lines: int = 800
    max_root_agents_lines: int = 120
    max_blob_bytes: int = 1024 * 1024
    baselines_dir: str = "tools/gates/baselines"
    ledger_path: str = "tools/evolution/ledger.jsonl"
    required_agents: tuple[str, ...] = ("AGENTS.md",)
    required_skills: tuple[str, ...] = DEFAULT_REQUIRED_SKILLS
    boundary_rules: list[dict[str, Any]] = field(default_factory=list)
    gate_options: dict[str, dict[str, Any]] = field(default_factory=dict)

    ci_reuse_domains: dict[str, list[str]] = field(default_factory=dict)
    ci_npm_registry: str = ""
    ci_pip_index_url: str = ""
    ci_cache_dir: str = ""
    ci_frontend_dir: str = ""
    ci_frontend_routes: tuple[str, ...] = ("/",)
    ci_qa_marker: str = "<!-- ai-devkit-qa-smoke -->"
    ci_test_command: str = ""
    ci_lint_command: str = ""
    ci_typecheck_command: str = ""
    ci_build_command: str = ""
    ci_web_smoke: dict[str, Any] = field(default_factory=dict)
    ci_pytest_db_patterns: tuple[str, ...] = ()
    ci_pytest_pg_env_keys: tuple[str, ...] = ()
    acceptance_holdout: dict[str, Any] = field(default_factory=dict)

    review_marker: str = "<!-- ai-devkit-review -->"
    inline_marker_prefix: str = "ai-devkit-inline"
    diag_marker: str = "<!-- ai-devkit-ci-diagnostic -->"
    overlap_note_prefix: str = "ai-devkit-mr-overlap"
    mq_status_marker: str = "<!-- ai-devkit-mq-status -->"
    conflict_marker: str = "<!-- ai-devkit-mq-conflict -->"
    stacked_target_marker: str = "<!-- ai-devkit-stacked-target-warn -->"
    fix_marker_prefix: str = "ai-devkit-fix-review"
    review_artifact_path: str = "artifacts/mr-review.json"
    review_fix_agent: str = ""
    review_fix_backend: str = "auto"
    review_fix_workflow: str = "agent-autofix.yml"
    review_fix_webhook_url: str = ""
    orchestration_budget: dict[str, Any] = field(default_factory=dict)
    review_skip_paths: tuple[str, ...] = ()
    review_domain_contracts: list[dict[str, Any]] = field(default_factory=list)
    review_author_family_overrides: dict[str, str] = field(default_factory=dict)
    review_bot_routing: dict[str, str] = field(default_factory=dict)
    review_bot_routing_rules: list[dict[str, Any]] = field(default_factory=list)
    review_bot_escalation_order: tuple[str, ...] = ()
    fixing_timeout_minutes: int = 30
    mq_require_ai_zero_p1_tiers: tuple[str, ...] = ("Tier-1",)
    auto_tier2_two_team: bool = False
    mq_freeze_on_main_red: bool = True
    mq_auto_revert_on_main_red: bool = False
    large_mr_logic_lines: int = 600
    large_mr_logic_files: int = 12
    chunk_char_limit: int = 18000
    max_chunks: int = 6
    max_inline_p1: int = 5

    def gate_option(self, gate_name: str, key: str, default: Any = None) -> Any:
        opts = self.gate_options.get(gate_name)
        if isinstance(opts, dict) and key in opts:
            return opts[key]
        return default

    def resolve_multica_auth(self, env: Mapping[str, str] | None = None) -> tuple[str, str, str]:
        p = self.env_prefix.upper().strip("_")
        url = get_env((f"{p}_MULTICA_URL", "AI_DEVKIT_MULTICA_URL", "MULTICA_URL"), env, self.multica_url).rstrip("/")
        ws = get_env(
            (f"{p}_MULTICA_WORKSPACE_ID", "AI_DEVKIT_MULTICA_WORKSPACE_ID", "MULTICA_WORKSPACE_ID"),
            env,
            self.multica_workspace_id,
        )
        tok = get_env((f"{p}_MULTICA_TOKEN", "AI_DEVKIT_MULTICA_TOKEN", "MULTICA_TOKEN"), env, "")
        return url, ws, tok

    def resolve_gitlab_auth(self, env: Mapping[str, str] | None = None) -> tuple[str, str, str]:
        p = self.env_prefix.upper().strip("_")
        api = get_env(
            (f"{p}_GITLAB_API_URL", "GITLAB_API_URL", "CI_API_V4_URL"),
            env,
            self.gitlab_api_url,
        ).rstrip("/")
        proj = get_env(
            (f"{p}_GITLAB_PROJECT_ID", "GITLAB_PROJECT_ID", "CI_PROJECT_ID"),
            env,
            self.gitlab_project_id,
        )
        tok = get_env(
            (f"{p}_GITLAB_TOKEN", "GITLAB_TOKEN", "GITLAB_REVIEW_TOKEN", "GITLAB_WRITE_TOKEN", "GITLAB_MQ_TOKEN"),
            env,
            "",
        )
        return api, proj, tok

    def _github_target(self, env: Mapping[str, str] | None = None) -> tuple[str, str]:
        p = self.env_prefix.upper().strip("_")
        api = get_env((f"{p}_GITHUB_API_URL", "AI_DEVKIT_GITHUB_API_URL", "GITHUB_API_URL"), env, self.github_api_url or "https://api.github.com").rstrip("/")
        repo = get_env((f"{p}_GITHUB_REPO", "AI_DEVKIT_GITHUB_REPO", "GITHUB_REPOSITORY"), env, self.github_repo or self.project_slug).strip("/")
        return api, repo

    def resolve_github_auth(self, env: Mapping[str, str] | None = None, *, scope: str = "") -> tuple[str, str, str]:
        p = self.env_prefix.upper().strip("_")
        api, repo = self._github_target(env)
        pat = get_env((f"{p}_GITHUB_TOKEN", "AI_DEVKIT_GITHUB_TOKEN", "GITHUB_TOKEN", "GH_TOKEN", "GITHUB_REVIEW_TOKEN", "GITHUB_MQ_TOKEN"), env, "")
        from .forge.github_app import mint_installation_token, resolve_github_app_credentials

        app_id, inst_id, pem, env_scope = resolve_github_app_credentials(self.env_prefix, env)
        if app_id and inst_id and pem:
            try:
                tok = mint_installation_token(app_id, inst_id, pem, api_url=api, scope=scope or env_scope, repositories=[repo] if repo else None)["token"]
                return api, repo, str(tok)
            except Exception as exc:
                if pat:
                    print(f"[ai-devkit] WARN: GitHub App mint failed ({type(exc).__name__}); falling back to static token", file=sys.stderr)
                    return api, repo, pat
                raise
        return api, repo, pat

    def build_github_token_provider(self, env: Mapping[str, str] | None = None, *, scope: str = "") -> Callable[[], str] | None:
        from .forge.github_app import mint_installation_token, resolve_github_app_credentials

        api, repo = self._github_target(env)
        app_id, inst_id, pem, env_scope = resolve_github_app_credentials(self.env_prefix, env)
        if not (app_id and inst_id and pem):
            return None
        return lambda: str(mint_installation_token(app_id, inst_id, pem, api_url=api, scope=scope or env_scope, repositories=[repo] if repo else None, force_refresh=True)["token"])

    def detect_forge(self, explicit: str = "", env: Mapping[str, str] | None = None) -> str:
        from .forge.env import detect_forge as _detect_forge

        exp = (explicit or "").strip().lower()
        if exp in ("github", "gitlab"):
            return exp
        if self.forge_provider in ("github", "gitlab"):
            return self.forge_provider
        return _detect_forge(
            repo_root=self.repo_root,
            explicit="",
            env=env,
            env_prefix=self.env_prefix,
        )
