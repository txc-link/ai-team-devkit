"""Zero-dependency configuration loader for `.ai-devkit.yml` / `.ai-devkit.json` + env overrides.

All infrastructure endpoints (GitLab, Multica, MetaMCP, Langfuse, Team Skill Registry) and
project boundaries are loaded from repo-local config and environment variables — zero hardcoded
private IPs, company slugs, or secrets.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
from typing import Any, Mapping

CONFIG_FILENAMES = (".ai-devkit.yml", ".ai-devkit.yaml", ".ai-devkit.json")

DEFAULT_TIER3_PATTERNS = (
    "migrations/",
    "alembic",
    ".gitlab-ci.yml",
    "tools/gates/",
    "auth",
    "oidc",
    "session",
)
DEFAULT_TIER2_PREFIXES = ("src/", "packages/", "apps/", "services/", "tools/ci/", "tools/dev/")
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


def parse_simple_yaml(text: str) -> dict[str, Any]:
    """Parse standard config YAML (nested dicts, lists of scalars/dicts, inline JSON lists) with stdlib only."""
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
                if ":" in rest and not rest.startswith(('"', "'", "[", "{")):
                    key, _, vraw = rest.partition(":")
                    entry: dict[str, Any] = {}
                    vraw_s = vraw.strip()
                    if vraw_s:
                        entry[key.strip()] = _parse_scalar(vraw_s)
                        index += 1
                    else:
                        child, index = _parse_block(index + 1, ind + 2)
                        entry[key.strip()] = child
                    while index < len(cleaned_lines) and cleaned_lines[index][0] > ind:
                        sub_ind, sub_txt = cleaned_lines[index]
                        if sub_txt.startswith("- ") or ":" not in sub_txt:
                            break
                        sk, _, sv = sub_txt.partition(":")
                        sv_s = sv.strip()
                        if sv_s:
                            entry[sk.strip()] = _parse_scalar(sv_s)
                            index += 1
                        else:
                            sub_child, index = _parse_block(index + 1, sub_ind + 1)
                            entry[sk.strip()] = sub_child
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
            if txt.startswith("- ") or ":" not in txt:
                break
            key, _, vraw = txt.partition(":")
            key_s = key.strip().strip("'\"")
            vraw_s = vraw.strip()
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
    default_branch: str = "main"
    work_item_prefix: str = "TASK"
    env_prefix: str = "AI_DEVKIT"

    gitlab_host: str = ""
    gitlab_api_url: str = ""
    gitlab_project_id: str = ""
    gitlab_ci_python_image: str = "python:3.12-slim"
    gitlab_runner_tags: tuple[str, ...] = ("docker", "linux")

    multica_url: str = ""
    multica_workspace_slug: str = ""
    multica_workspace_id: str = ""
    multica_sandbox_agent: str = "sandbox-agent"
    multica_ignore_work_items: tuple[str, ...] = ()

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
    tier2_prefixes: tuple[str, ...] = DEFAULT_TIER2_PREFIXES

    enabled_gates: tuple[str, ...] = DEFAULT_GATES
    max_file_lines: int = 800
    max_root_agents_lines: int = 120
    max_blob_bytes: int = 1024 * 1024
    baselines_dir: str = "tools/gates/baselines"
    ledger_path: str = "tools/evolution/ledger.jsonl"
    required_agents: tuple[str, ...] = ("AGENTS.md",)
    required_skills: tuple[str, ...] = DEFAULT_REQUIRED_SKILLS
    boundary_rules: list[dict[str, Any]] = field(default_factory=list)

    review_marker: str = "<!-- ai-devkit-review -->"
    large_mr_logic_lines: int = 600
    large_mr_logic_files: int = 12
    chunk_char_limit: int = 18000
    max_chunks: int = 6
    max_inline_p1: int = 5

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
            (f"{p}_GITLAB_TOKEN", "GITLAB_TOKEN", "GITLAB_REVIEW_TOKEN", "GITLAB_WRITE_TOKEN"),
            env,
            "",
        )
        return api, proj, tok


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
    gl = raw.get("gitlab") if isinstance(raw.get("gitlab"), dict) else {}
    mc = raw.get("multica") if isinstance(raw.get("multica"), dict) else {}
    mm = raw.get("metamcp") if isinstance(raw.get("metamcp"), dict) else {}
    sk = raw.get("skills") if isinstance(raw.get("skills"), dict) else {}
    obs = raw.get("observability") if isinstance(raw.get("observability"), dict) else {}
    rt = raw.get("risk_tiers") if isinstance(raw.get("risk_tiers"), dict) else {}
    gt = raw.get("gates") if isinstance(raw.get("gates"), dict) else {}
    rv = raw.get("review") if isinstance(raw.get("review"), dict) else {}

    def _tup(val: Any, default: tuple[str, ...]) -> tuple[str, ...]:
        if isinstance(val, (list, tuple)):
            return tuple(str(x).strip() for x in val if str(x).strip())
        return default

    proj_name = str(proj.get("name") or root.name).strip()
    env_prefix = str(proj.get("env_prefix") or "AI_DEVKIT").strip().upper()
    gl_host = str(gl.get("host") or "").strip()
    gl_api = str(gl.get("api_url") or (f"https://{gl_host}/api/v4" if gl_host else "")).strip()

    ns_raw = mm.get("namespaces") if isinstance(mm.get("namespaces"), dict) else {}
    namespaces = {str(k): str(v) for k, v in ns_raw.items()}

    return DevKitConfig(
        repo_root=root,
        config_path=chosen,
        project_name=proj_name,
        project_slug=str(proj.get("slug") or "").strip(),
        default_branch=str(proj.get("default_branch") or "main").strip(),
        work_item_prefix=str(proj.get("work_item_prefix") or "TASK").strip().upper(),
        env_prefix=env_prefix,
        gitlab_host=gl_host,
        gitlab_api_url=gl_api,
        gitlab_project_id=str(gl.get("project_id") or "").strip(),
        gitlab_ci_python_image=str(gl.get("ci_python_image") or "python:3.12-slim").strip(),
        gitlab_runner_tags=_tup(gl.get("runner_tags"), ("docker", "linux")),
        multica_url=str(mc.get("url") or "").strip().rstrip("/"),
        multica_workspace_slug=str(mc.get("workspace_slug") or proj_name).strip(),
        multica_workspace_id=str(mc.get("workspace_id") or "").strip(),
        multica_sandbox_agent=str(mc.get("sandbox_agent") or f"{proj_name}-sandbox-agent").strip(),
        multica_ignore_work_items=_tup(mc.get("ignore_work_items"), ()),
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
        tier2_prefixes=_tup(rt.get("tier2_prefixes"), DEFAULT_TIER2_PREFIXES),
        enabled_gates=_tup(gt.get("enabled"), DEFAULT_GATES),
        max_file_lines=int(gt.get("max_file_lines") or 800),
        max_root_agents_lines=int(gt.get("max_root_agents_lines") or 120),
        max_blob_bytes=int(gt.get("max_blob_bytes") or 1024 * 1024),
        baselines_dir=str(gt.get("baselines_dir") or "tools/gates/baselines").strip(),
        ledger_path=str(gt.get("ledger_path") or "tools/evolution/ledger.jsonl").strip(),
        required_agents=_tup(gt.get("required_agents"), ("AGENTS.md",)),
        required_skills=_tup(gt.get("required_skills"), DEFAULT_REQUIRED_SKILLS),
        boundary_rules=list(gt.get("boundary_rules") or []) if isinstance(gt.get("boundary_rules"), list) else [],
        review_marker=str(rv.get("marker") or "<!-- ai-devkit-review -->").strip(),
        large_mr_logic_lines=int(rv.get("large_mr_logic_lines") or 600),
        large_mr_logic_files=int(rv.get("large_mr_logic_files") or 12),
        chunk_char_limit=int(rv.get("chunk_char_limit") or 18000),
        max_chunks=int(rv.get("max_chunks") or 6),
        max_inline_p1=int(rv.get("max_inline_p1") or 5),
    )
