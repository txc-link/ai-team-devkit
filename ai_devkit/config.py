"""Zero-dependency configuration loader for `.ai-devkit.yml` / `.ai-devkit.json` + env overrides.

All infrastructure endpoints (GitLab, GitHub, Multica, MetaMCP, Langfuse, Team Skill Registry) and
project boundaries are loaded from repo-local config and environment variables — zero hardcoded
private IPs, company slugs, or secrets.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import sys
from typing import Any, Callable, Mapping

CONFIG_FILENAMES = (".ai-devkit.yml", ".ai-devkit.yaml", ".ai-devkit.json")

DEFAULT_TIER3_PATTERNS = (
    "migrations/",
    "alembic",
    ".gitlab-ci.yml",
    ".github/workflows/",
    "tools/gates/",
    "tools/ci/",
    "deploy/release/",
    "auth",
    "oidc",
    "session",
)
DEFAULT_TIER3_LOCKFILES = (
    "package-lock.json",
    "pnpm-lock.yaml",
    "yarn.lock",
    "poetry.lock",
    "requirements.lock",
)
DEFAULT_TIER3_TEXT_KEYWORDS = (
    "alembic",
    "migration",
    "migrations/",
    ".gitlab-ci.yml",
    ".github/workflows/",
    "tools/gates/",
    "tools/ci/",
    "oidc",
    "session",
)
DEFAULT_TIER2_PREFIXES = ("src/", "packages/", "apps/", "services/", "contracts/", "tools/dev/", "tools/blueprints/")
DEFAULT_GATES = (
    "file_sizes",
    "repo_hygiene",
    "py_undefined_symbols",
    "py_cycles",
    "module_boundaries",
    "evolution_sync",
    "anti_cheat",
    "mr_hygiene",
)
DEFAULT_REQUIRED_SKILLS = (
    ".agents/skills/ai-autopilot/SKILL.md",
    ".agents/skills/gitlab-mr-delivery/SKILL.md",
    ".agents/skills/verify-repo/SKILL.md",
    ".agents/skills/incident-evolution/SKILL.md",
)
DEFAULT_IMMUTABLE_JUDGE_PATHS = ("tools/gates/", "contracts/golden/")


def _strip_yaml_comment(line: str) -> str:
    in_single = False
    in_double = False
    for idx, ch in enumerate(line):
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            if idx == 0 or line[idx - 1].isspace():
                return line[:idx].rstrip()
    return line.rstrip()


_BOOL_TRUTHY = frozenset({"1", "true", "yes", "on"})


def _parse_bool_flag(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, int):
        return val == 1
    return str(val or "").strip().lower() in _BOOL_TRUTHY


def _parse_scalar(raw: str) -> Any:
    val = raw.strip()
    if val == "" or val in ("null", "~", "None"):
        return None
    if val in ("true", "True"):
        return True
    if val in ("false", "False"):
        return False
    if (val.startswith('"') and val.endswith('"')) or (val.startswith("'") and val.endswith("'")):
        if val.startswith('"'):
            try:
                return json.loads(val)
            except Exception:
                return val[1:-1]
        return val[1:-1]
    if val.startswith("[") and val.endswith("]"):
        try:
            return json.loads(val)
        except Exception:
            try:
                return json.loads(val.replace("'", '"'))
            except Exception:
                inner = val[1:-1].strip()
                return [_parse_scalar(part) for part in inner.split(",") if part.strip()] if inner else []
    if val.startswith("{") and val.endswith("}"):
        try:
            return json.loads(val)
        except Exception:
            return {}
    if re.fullmatch(r"-?\d+", val):
        return int(val)
    if re.fullmatch(r"-?\d+\.\d+", val):
        return float(val)
    return val


def _split_yaml_key_val(txt: str) -> tuple[str, str] | None:
    in_single = False
    in_double = False
    escaped = False
    for idx, ch in enumerate(txt):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and in_double:
            escaped = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == ":" and not in_single and not in_double:
            return txt[:idx].strip().strip("'\""), txt[idx + 1 :].strip()
    return None


def parse_simple_yaml(text: str) -> dict[str, Any]:
    """Parse standard config YAML (nested dicts, lists of scalars/dicts, inline JSON arrays) with stdlib only."""
    cleaned_lines: list[tuple[int, str]] = []
    for raw_line in text.splitlines():
        stripped = _strip_yaml_comment(raw_line)
        if not stripped.strip():
            continue
        indent = len(stripped) - len(stripped.lstrip(" "))
        cleaned_lines.append((indent, stripped.strip()))

    def _parse_block(index: int, min_indent: int) -> tuple[Any, int]:
        if index >= len(cleaned_lines):
            return {}, index
        first_indent, first_text = cleaned_lines[index]
        if first_text.startswith("- "):
            items: list[Any] = []
            while index < len(cleaned_lines):
                ind, txt = cleaned_lines[index]
                if ind < min_indent or not txt.startswith("- "):
                    break
                if ind > first_indent:
                    break
                rest = txt[2:].strip()
                if not rest:
                    child, index = _parse_block(index + 1, ind + 1)
                    items.append(child)
                    continue
                kv = _split_yaml_key_val(rest) if not rest.startswith(("[", "{")) else None
                if kv is not None:
                    key_s, vraw_s = kv
                    entry: dict[str, Any] = {}
                    if vraw_s:
                        entry[key_s] = _parse_scalar(vraw_s)
                        index += 1
                    else:
                        if index + 1 < len(cleaned_lines) and cleaned_lines[index + 1][0] > ind:
                            child, index = _parse_block(index + 1, cleaned_lines[index + 1][0])
                            entry[key_s] = child
                        else:
                            entry[key_s] = {}
                            index += 1
                    while index < len(cleaned_lines) and cleaned_lines[index][0] > ind:
                        sub_ind, sub_txt = cleaned_lines[index]
                        sub_kv = _split_yaml_key_val(sub_txt) if not sub_txt.startswith("- ") else None
                        if sub_kv is None:
                            break
                        sk_s, sv_s = sub_kv
                        if sv_s:
                            entry[sk_s] = _parse_scalar(sv_s)
                            index += 1
                        else:
                            if index + 1 < len(cleaned_lines) and cleaned_lines[index + 1][0] > sub_ind:
                                sub_child, index = _parse_block(index + 1, cleaned_lines[index + 1][0])
                                entry[sk_s] = sub_child
                            else:
                                entry[sk_s] = {}
                                index += 1
                    items.append(entry)
                else:
                    items.append(_parse_scalar(rest))
                    index += 1
            return items, index

        mapping: dict[str, Any] = {}
        while index < len(cleaned_lines):
            ind, txt = cleaned_lines[index]
            if ind < min_indent:
                break
            if ind > first_indent:
                break
            kv = _split_yaml_key_val(txt) if not txt.startswith("- ") else None
            if kv is None:
                break
            key_s, vraw_s = kv
            if vraw_s:
                mapping[key_s] = _parse_scalar(vraw_s)
                index += 1
            else:
                if index + 1 < len(cleaned_lines) and cleaned_lines[index + 1][0] > ind:
                    child, index = _parse_block(index + 1, cleaned_lines[index + 1][0])
                    mapping[key_s] = child
                else:
                    mapping[key_s] = {}
                    index += 1
        return mapping, index

    parsed, _ = _parse_block(0, 0)
    return parsed if isinstance(parsed, dict) else {}


def _read_windows_user_env(name: str) -> str:
    if os.name != "nt":
        return ""
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Environment") as key:
            val, _ = winreg.QueryValueEx(key, name)
            return str(val).strip()
    except OSError:
        return ""


def get_env(names: tuple[str, ...], env: Mapping[str, str] | None = None, default: str = "") -> str:
    src = env if env is not None else os.environ
    for name in names:
        if not name:
            continue
        val = str(src.get(name) or "").strip()
        if val:
            return val
    if env is None:
        for name in names:
            if not name:
                continue
            val = _read_windows_user_env(name)
            if val:
                return val
    return default


@dataclass
class DevKitConfig:
    repo_root: Path
    config_path: Path | None = None
    project_name: str = "my-project"
    project_slug: str = ""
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

    metamcp_url: str = ""
    metamcp_default_namespace: str = "default-readonly"
    metamcp_server_name: str = "team-mcp"
    metamcp_namespaces: dict[str, str] = field(default_factory=dict)

    skills_authority_dir: str = ".agents/skills"
    skills_mirrors: tuple[str, ...] = (".claude/skills", ".cursor/skills")
    team_skill_registry_url: str = ""

    langfuse_url: str = ""

    max_ai_net_lines: int = 350
    max_ai_business_files: int = 8
    max_gc_diff_lines: int = 200
    max_repair_rounds: int = 2
    tier3_patterns: tuple[str, ...] = DEFAULT_TIER3_PATTERNS
    tier3_lockfiles: tuple[str, ...] = DEFAULT_TIER3_LOCKFILES
    tier3_auth_paths: tuple[str, ...] = ()
    tier3_text_keywords: tuple[str, ...] = DEFAULT_TIER3_TEXT_KEYWORDS
    tier2_prefixes: tuple[str, ...] = DEFAULT_TIER2_PREFIXES

    enabled_gates: tuple[str, ...] = DEFAULT_GATES
    require_two_team_review: bool = False
    require_reviewed_sha: bool = False
    strict_reviewer_identity: bool = False
    trusted_review_actors: tuple[str, ...] = ()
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
    ci_pytest_db_patterns: tuple[str, ...] = ()
    ci_pytest_pg_env_keys: tuple[str, ...] = ()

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


def find_repo_root(start: Path | None = None) -> Path:
    cur = (start or Path.cwd()).resolve()
    for candidate in (cur, *cur.parents):
        if any((candidate / name).is_file() for name in CONFIG_FILENAMES) or (candidate / ".git").exists():
            return candidate
    return cur


def load_config(repo_root: Path | None = None, config_file: Path | None = None) -> DevKitConfig:
    root = find_repo_root(repo_root)
    chosen: Path | None = config_file
    if chosen is None:
        for name in CONFIG_FILENAMES:
            cand = root / name
            if cand.is_file():
                chosen = cand
                break

    raw: dict[str, Any] = {}
    if chosen and chosen.is_file():
        text = chosen.read_text(encoding="utf-8")
        if chosen.suffix.lower() == ".json":
            loaded = json.loads(text)
            raw = loaded if isinstance(loaded, dict) else {}
        else:
            raw = parse_simple_yaml(text)

    proj = raw.get("project") if isinstance(raw.get("project"), dict) else {}
    fg = raw.get("forge") if isinstance(raw.get("forge"), dict) else {}
    gl = raw.get("gitlab") if isinstance(raw.get("gitlab"), dict) else {}
    gh = raw.get("github") if isinstance(raw.get("github"), dict) else {}
    mc = raw.get("multica") if isinstance(raw.get("multica"), dict) else {}
    mm = raw.get("metamcp") if isinstance(raw.get("metamcp"), dict) else {}
    sk = raw.get("skills") if isinstance(raw.get("skills"), dict) else {}
    obs = raw.get("observability") if isinstance(raw.get("observability"), dict) else {}
    rt = raw.get("risk_tiers") if isinstance(raw.get("risk_tiers"), dict) else {}
    gt = raw.get("gates") if isinstance(raw.get("gates"), dict) else {}
    ci_sec = raw.get("ci") if isinstance(raw.get("ci"), dict) else {}
    rv = raw.get("review") if isinstance(raw.get("review"), dict) else {}
    mq_sec = raw.get("merge_queue") if isinstance(raw.get("merge_queue"), dict) else {}

    def _tup(val: Any, default: tuple[str, ...]) -> tuple[str, ...]:
        if isinstance(val, (list, tuple)):
            return tuple(str(x).strip() for x in val if str(x).strip())
        return default

    def _list_of_dicts(val: Any) -> list[dict[str, Any]]:
        if not isinstance(val, list):
            return []
        return [dict(item) for item in val if isinstance(item, dict)]

    proj_name = str(proj.get("name") or root.name).strip()
    env_prefix = str(proj.get("env_prefix") or "AI_DEVKIT").strip().upper()
    forge_provider = str(fg.get("provider") or "auto").strip().lower()
    if forge_provider not in ("auto", "github", "gitlab", "dual"):
        forge_provider = "auto"

    gl_host = str(gl.get("host") or "").strip()
    gl_api = str(gl.get("api_url") or (f"https://{gl_host}/api/v4" if gl_host else "")).strip()

    ns_raw = mm.get("namespaces") if isinstance(mm.get("namespaces"), dict) else {}
    namespaces = {str(k): str(v) for k, v in ns_raw.items()}

    domains_raw = ci_sec.get("reuse_domains") if isinstance(ci_sec.get("reuse_domains"), dict) else {}
    reuse_domains = {
        str(k): [str(p).strip() for p in v if str(p).strip()]
        for k, v in domains_raw.items()
        if isinstance(v, list)
    }

    raw_gate_opts = gt.get("options") if isinstance(gt.get("options"), dict) else gt.get("gate_options")
    gate_options: dict[str, dict[str, Any]] = {}
    if isinstance(raw_gate_opts, dict):
        for gname, gopts in raw_gate_opts.items():
            if isinstance(gopts, dict):
                gate_options[str(gname).strip()] = dict(gopts)
    for flat_key, target_gate, target_key in (
        ("required_gitignore", "evolution_sync", "required_gitignore"),
        ("require_non_empty_ledger", "evolution_sync", "require_non_empty_ledger"),
        ("extra_bypass_markers", "anti_cheat", "extra_bypass_markers"),
        ("file_sizes_exclude_tests", "file_sizes", "exclude_tests"),
    ):
        if flat_key in gt and gt[flat_key] is not None:
            bucket = gate_options.setdefault(target_gate, {})
            bucket.setdefault(target_key, gt[flat_key])

    mh_opts = gate_options.get("mr_hygiene") if isinstance(gate_options.get("mr_hygiene"), dict) else {}
    if mh_opts.get("require_two_team_review") is not None:
        raw_two_team = mh_opts.get("require_two_team_review")
    elif gt.get("require_two_team_review") is not None:
        raw_two_team = gt.get("require_two_team_review")
    elif rv.get("require_two_team_review") is not None:
        raw_two_team = rv.get("require_two_team_review")
    else:
        raw_two_team = False

    if mq_sec.get("auto_tier2_two_team") is not None:
        raw_auto_t2 = mq_sec.get("auto_tier2_two_team")
    elif rt.get("auto_tier2_two_team") is not None:
        raw_auto_t2 = rt.get("auto_tier2_two_team")
    elif rv.get("auto_tier2_two_team") is not None:
        raw_auto_t2 = rv.get("auto_tier2_two_team")
    elif ci_sec.get("auto_tier2_two_team") is not None:
        raw_auto_t2 = ci_sec.get("auto_tier2_two_team")
    else:
        raw_auto_t2 = False

    if mh_opts.get("require_reviewed_sha") is not None:
        raw_req_rsha = mh_opts.get("require_reviewed_sha")
    elif gt.get("require_reviewed_sha") is not None:
        raw_req_rsha = gt.get("require_reviewed_sha")
    elif rv.get("require_reviewed_sha") is not None:
        raw_req_rsha = rv.get("require_reviewed_sha")
    elif mq_sec.get("require_reviewed_sha") is not None:
        raw_req_rsha = mq_sec.get("require_reviewed_sha")
    else:
        raw_req_rsha = False

    if mq_sec.get("strict_reviewer_identity") is not None:
        raw_strict_id = mq_sec.get("strict_reviewer_identity")
    elif gt.get("strict_reviewer_identity") is not None:
        raw_strict_id = gt.get("strict_reviewer_identity")
    elif rv.get("strict_reviewer_identity") is not None:
        raw_strict_id = rv.get("strict_reviewer_identity")
    else:
        raw_strict_id = False

    raw_trusted_actors = (
        mq_sec.get("trusted_review_actors")
        if mq_sec.get("trusted_review_actors") is not None
        else rv.get("trusted_review_actors")
    )
    raw_freeze_red = mq_sec.get("freeze_on_main_red")
    raw_auto_revert = mq_sec.get("auto_revert_on_main_red")

    return DevKitConfig(
        repo_root=root,
        config_path=chosen,
        project_name=proj_name,
        project_slug=str(proj.get("slug") or "").strip(),
        allowed_slugs=_tup(proj.get("allowed_slugs"), ()),
        default_branch=str(proj.get("default_branch") or "main").strip(),
        work_item_prefix=str(proj.get("work_item_prefix") or "TASK").strip().upper(),
        env_prefix=env_prefix,
        forge_provider=forge_provider,
        gitlab_host=gl_host,
        gitlab_api_url=gl_api,
        gitlab_project_id=str(gl.get("project_id") or "").strip(),
        gitlab_ci_python_image=str(gl.get("ci_python_image") or "python:3.12-slim").strip(),
        gitlab_runner_tags=_tup(gl.get("runner_tags"), ("docker", "linux")),
        github_repo=str(gh.get("repo") or "").strip(),
        github_api_url=str(gh.get("api_url") or "https://api.github.com").strip().rstrip("/"),
        github_runner=str(gh.get("runner") or "ubuntu-latest").strip(),
        github_labels_path=str(gh.get("labels_path") or ".github/labels.yml").strip(),
        multica_url=str(mc.get("url") or "").strip().rstrip("/"),
        multica_workspace_slug=str(mc.get("workspace_slug") or proj_name).strip(),
        multica_workspace_id=str(mc.get("workspace_id") or "").strip(),
        multica_sandbox_agent=str(mc.get("sandbox_agent") or f"{proj_name}-sandbox-agent").strip(),
        multica_ignore_work_items=_tup(mc.get("ignore_work_items"), ()),
        multica_kb_root_folder_id=str(mc.get("kb_root_folder_id") or "").strip(),
        multica_kb_mirrors=_list_of_dicts(mc.get("kb_mirrors")),
        metamcp_url=str(mm.get("url") or "").strip().rstrip("/"),
        metamcp_default_namespace=str(mm.get("default_namespace") or f"{proj_name}-readonly").strip(),
        metamcp_server_name=str(mm.get("server_name") or f"{proj_name}-mcp").strip(),
        metamcp_namespaces=namespaces,
        skills_authority_dir=str(sk.get("authority_dir") or ".agents/skills").strip(),
        skills_mirrors=_tup(sk.get("mirrors"), (".claude/skills", ".cursor/skills")),
        team_skill_registry_url=str(sk.get("team_registry_url") or "").strip(),
        langfuse_url=str(obs.get("langfuse_url") or "").strip().rstrip("/"),
        max_ai_net_lines=int(rt.get("max_ai_net_lines") or 350),
        max_ai_business_files=int(rt.get("max_ai_business_files") or 8),
        max_gc_diff_lines=int(rt.get("max_gc_diff_lines") or 200),
        max_repair_rounds=int(rt.get("max_repair_rounds") or 2),
        tier3_patterns=_tup(rt.get("tier3_patterns"), DEFAULT_TIER3_PATTERNS),
        tier3_lockfiles=_tup(rt.get("tier3_lockfiles"), DEFAULT_TIER3_LOCKFILES),
        tier3_auth_paths=_tup(rt.get("tier3_auth_paths"), ()),
        tier3_text_keywords=_tup(rt.get("tier3_text_keywords"), DEFAULT_TIER3_TEXT_KEYWORDS),
        tier2_prefixes=_tup(rt.get("tier2_prefixes"), DEFAULT_TIER2_PREFIXES),
        enabled_gates=_tup(gt.get("enabled"), DEFAULT_GATES),
        require_two_team_review=_parse_bool_flag(raw_two_team),
        require_reviewed_sha=_parse_bool_flag(raw_req_rsha),
        strict_reviewer_identity=_parse_bool_flag(raw_strict_id),
        trusted_review_actors=_tup(raw_trusted_actors, ()),
        gate_workers=int(gt.get("workers") or 0),
        custom_gates=_list_of_dicts(gt.get("custom_gates")),
        immutable_judge_paths=_tup(gt.get("immutable_judge_paths"), DEFAULT_IMMUTABLE_JUDGE_PATHS),
        max_file_lines=int(gt.get("max_file_lines") or 800),
        max_root_agents_lines=int(gt.get("max_root_agents_lines") or 120),
        max_blob_bytes=int(gt.get("max_blob_bytes") or 1024 * 1024),
        baselines_dir=str(gt.get("baselines_dir") or "tools/gates/baselines").strip(),
        ledger_path=str(gt.get("ledger_path") or "tools/evolution/ledger.jsonl").strip(),
        required_agents=_tup(gt.get("required_agents"), ("AGENTS.md",)),
        required_skills=_tup(gt.get("required_skills"), DEFAULT_REQUIRED_SKILLS),
        boundary_rules=_list_of_dicts(gt.get("boundary_rules")),
        gate_options=gate_options,
        ci_reuse_domains=reuse_domains,
        ci_npm_registry=str(ci_sec.get("npm_registry") or "").strip(),
        ci_pip_index_url=str(ci_sec.get("pip_index_url") or "").strip(),
        ci_cache_dir=str(ci_sec.get("cache_dir") or "").strip(),
        ci_frontend_dir=str(ci_sec.get("frontend_dir") or "").strip(),
        ci_frontend_routes=_tup(ci_sec.get("frontend_routes"), ("/",)),
        ci_qa_marker=str(ci_sec.get("qa_marker") or "<!-- ai-devkit-qa-smoke -->").strip(),
        ci_pytest_db_patterns=_tup(ci_sec.get("pytest_db_patterns"), ()),
        ci_pytest_pg_env_keys=_tup(ci_sec.get("pytest_pg_env_keys"), ()),
        review_marker=str(rv.get("marker") or "<!-- ai-devkit-review -->").strip(),
        inline_marker_prefix=str(rv.get("inline_marker_prefix") or "ai-devkit-inline").strip(),
        diag_marker=str(rv.get("diag_marker") or "<!-- ai-devkit-ci-diagnostic -->").strip(),
        overlap_note_prefix=str(rv.get("overlap_note_prefix") or "ai-devkit-mr-overlap").strip(),
        mq_status_marker=str(rv.get("mq_status_marker") or "<!-- ai-devkit-mq-status -->").strip(),
        conflict_marker=str(rv.get("conflict_marker") or "<!-- ai-devkit-mq-conflict -->").strip(),
        stacked_target_marker=str(rv.get("stacked_target_marker") or "<!-- ai-devkit-stacked-target-warn -->").strip(),
        fix_marker_prefix=str(rv.get("fix_marker_prefix") or "ai-devkit-fix-review").strip(),
        review_artifact_path=str(rv.get("artifact_path") or "artifacts/mr-review.json").strip(),
        review_fix_agent=str(rv.get("fix_agent") or "").strip(),
        review_domain_contracts=_list_of_dicts(rv.get("domain_contracts")),
        review_author_family_overrides={
            str(k).strip().lower(): str(v).strip().lower()
            for k, v in (rv.get("author_family_overrides") if isinstance(rv.get("author_family_overrides"), dict) else {}).items()
            if str(k).strip() and str(v).strip()
        },
        review_bot_routing={
            str(k).strip().lower(): str(v).strip()
            for k, v in (rv.get("bot_routing") if isinstance(rv.get("bot_routing"), dict) else {}).items()
            if str(k).strip() and str(v).strip()
        },
        review_bot_routing_rules=_list_of_dicts(rv.get("bot_routing_rules")),
        review_bot_escalation_order=_tup(rv.get("bot_escalation_order"), ()),
        fixing_timeout_minutes=int(rv.get("fixing_timeout_minutes") or 30),
        mq_require_ai_zero_p1_tiers=_tup(
            rt.get("mq_require_ai_zero_p1_tiers")
            if rt.get("mq_require_ai_zero_p1_tiers") is not None
            else rv.get("mq_require_ai_zero_p1_tiers"),
            ("Tier-1",),
        ),
        auto_tier2_two_team=_parse_bool_flag(raw_auto_t2),
        mq_freeze_on_main_red=True if raw_freeze_red is None else _parse_bool_flag(raw_freeze_red),
        mq_auto_revert_on_main_red=_parse_bool_flag(raw_auto_revert),
        large_mr_logic_lines=int(rv.get("large_mr_logic_lines") or 600),
        large_mr_logic_files=int(rv.get("large_mr_logic_files") or 12),
        chunk_char_limit=int(rv.get("chunk_char_limit") or 18000),
        max_chunks=int(rv.get("max_chunks") or 6),
        max_inline_p1=int(rv.get("max_inline_p1") or 5),
    )
