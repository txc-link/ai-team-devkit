"""3-minute teammate onboarding, SSOT validation, AAIF Skill mirroring & MetaMCP client sync.

Guarantees:
  - `.agents/skills/` is the single repo authority for skills, mirrored cleanly into gitignored
    `.claude/skills/` and `.cursor/skills/`.
  - Optional team skill registry Git sync into `.agent-state/team-skill-registry/`.
  - Env-var-only MetaMCP client config written to `.cursor/mcp.json` and `~/.codex/config.toml`
    (ZERO plaintext API keys, NEVER touches T3 Code `settings.json`).
  - Optional Multica Workspace Skills push via REST API.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
from typing import Any, Iterable, Mapping
import urllib.error
import urllib.parse
import urllib.request

from .config import DevKitConfig
from .multica import multica_request
from .multica_workspace import sync_autopilots_to_multica, sync_projects_to_multica

PRIVATE_PATH_MARKERS = ("~/.gemini/", "~/.agents/", "~/.claude/")


def _result(name: str, status: str, detail: str) -> dict[str, str]:
    return {"check": name, "status": status, "detail": detail}


def _cmd_version(cmd: list[str]) -> tuple[bool, str]:
    exe = shutil.which(cmd[0])
    if not exe:
        return False, f"{cmd[0]} not found in PATH"
    try:
        out = subprocess.check_output([exe, *cmd[1:]], text=True, stderr=subprocess.STDOUT, timeout=10)
        first = out.strip().splitlines()[0] if out.strip() else "ok"
        return True, first
    except Exception as exc:
        return False, str(exc)


def check_toolchain() -> list[dict[str, str]]:
    results: list[dict[str, str]] = []
    py_ok = sys.version_info >= (3, 11)
    results.append(
        _result(
            "python_version",
            "PASS" if py_ok else "FAIL",
            f"Python {sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro} (requires >=3.11)",
        )
    )
    git_ok, git_out = _cmd_version(["git", "--version"])
    results.append(_result("git_cli", "PASS" if git_ok else "FAIL", git_out))
    glab_ok, glab_out = _cmd_version(["glab", "--version"])
    results.append(
        _result(
            "glab_cli",
            "PASS" if glab_ok else "WARN",
            glab_out if glab_ok else "glab not installed (optional locally; recommended for GitLab MR workflow)",
        )
    )
    gh_ok, gh_out = _cmd_version(["gh", "--version"])
    results.append(
        _result(
            "gh_cli",
            "PASS" if gh_ok else "WARN",
            gh_out if gh_ok else "gh not installed (optional locally; recommended for GitHub PR workflow)",
        )
    )
    return results


def discover_repo_skills(cfg: DevKitConfig) -> list[Path]:
    skills_root = cfg.repo_root / cfg.skills_authority_dir
    if not skills_root.is_dir():
        return []
    return sorted(d for d in skills_root.iterdir() if d.is_dir() and (d / "SKILL.md").is_file())


def parse_skill_frontmatter(skill_md: Path) -> tuple[str, str, str]:
    raw = skill_md.read_text(encoding="utf-8")
    name = skill_md.parent.name
    description = ""
    m = re.match(r"^---\s*\n(.*?)\n---\s*\n?", raw, flags=re.S)
    if m:
        fm = m.group(1)
        nm = re.search(r"^name:\s*(.+?)\s*$", fm, flags=re.M)
        if nm:
            name = nm.group(1).strip().strip("'\"")
        dm_block = re.search(r"^description:\s*[>|]-?\s*\n((?:[ \t]+.+\n?)+)", fm, flags=re.M)
        if dm_block:
            description = " ".join(line.strip() for line in dm_block.group(1).splitlines() if line.strip())
        else:
            dm_inline = re.search(r"^description:\s*(.+?)\s*$", fm, flags=re.M)
            if dm_inline:
                description = dm_inline.group(1).strip().strip("'\"")
    return name, description, raw


def check_github_pr_hygiene_workflow(cfg: DevKitConfig) -> dict[str, str] | None:
    """Verify GitHub repos wire a lightweight `pull_request[edited]` + `merge_group` mr_hygiene workflow."""
    root = cfg.repo_root
    is_github_active = cfg.forge_provider in ("github", "dual") or (
        cfg.forge_provider == "auto" and (root / ".github").is_dir()
    )
    if not is_github_active:
        return None

    def _inspect(path: Path) -> list[str]:
        txt = path.read_text(encoding="utf-8", errors="ignore")
        missing: list[str] = []
        if not ("pull_request" in txt and re.search(r"\bedited\b", txt)):
            missing.append("pull_request[edited]")
        if not re.search(r"(?m)^\s*merge_group\s*:", txt):
            missing.append("merge_group")
        if "mr_hygiene" not in txt:
            missing.append("mr_hygiene")
        if not re.search(r"fetch-depth\s*:\s*['\"]?0['\"]?", txt):
            missing.append("fetch-depth: 0")
        return missing

    strict_status = "FAIL" if cfg.require_two_team_review else "WARN"
    primary = root / ".github" / "workflows" / "pr-hygiene.yml"
    if primary.is_file():
        missing = _inspect(primary)
        if not missing:
            return _result(
                "github_pr_hygiene_workflow",
                "PASS",
                ".github/workflows/pr-hygiene.yml covers pull_request[edited], merge_group, mr_hygiene & fetch-depth: 0",
            )
        return _result(
            "github_pr_hygiene_workflow",
            strict_status,
            f".github/workflows/pr-hygiene.yml missing: {', '.join(missing)}",
        )

    wf_dir = root / ".github" / "workflows"
    if wf_dir.is_dir():
        for wf in sorted(wf_dir.iterdir()):
            if wf.is_file() and wf.suffix.lower() in (".yml", ".yaml"):
                if not _inspect(wf):
                    rel = wf.relative_to(root).as_posix()
                    return _result(
                        "github_pr_hygiene_workflow",
                        "PASS",
                        f"{rel} covers pull_request[edited], merge_group, mr_hygiene & fetch-depth: 0",
                    )

    return _result(
        "github_pr_hygiene_workflow",
        strict_status,
        "missing lightweight .github/workflows/pr-hygiene.yml (run `ai-devkit init --forge github`)",
    )


def check_repo_ssot(cfg: DevKitConfig) -> list[dict[str, str]]:
    root = cfg.repo_root
    results: list[dict[str, str]] = []

    missing_agents = [p for p in cfg.required_agents if not (root / p).is_file()]
    results.append(
        _result(
            "agents_hierarchy",
            "PASS" if not missing_agents else "FAIL",
            f"{len(cfg.required_agents)} AGENTS.md file(s) present"
            if not missing_agents
            else f"missing: {missing_agents}",
        )
    )

    root_agents = root / "AGENTS.md"
    if root_agents.is_file():
        n_lines = len(root_agents.read_text(encoding="utf-8").splitlines())
        results.append(
            _result(
                "root_agents_concise",
                "PASS" if n_lines <= cfg.max_root_agents_lines else "FAIL",
                f"AGENTS.md has {n_lines} lines (limit <= {cfg.max_root_agents_lines})",
            )
        )

    private_leaks: list[str] = []
    for rel in (*cfg.required_agents, *cfg.required_skills):
        fp = root / rel
        if not fp.is_file():
            continue
        text = fp.read_text(encoding="utf-8", errors="ignore")
        for marker in PRIVATE_PATH_MARKERS:
            if marker in text:
                private_leaks.append(f"{rel} contains {marker!r}")
    results.append(
        _result(
            "zero_private_machine_paths",
            "PASS" if not private_leaks else "FAIL",
            "0 private machine path references" if not private_leaks else "; ".join(private_leaks[:5]),
        )
    )

    missing_skills = [p for p in cfg.required_skills if not (root / p).is_file()]
    results.append(
        _result(
            "repo_skills",
            "PASS" if not missing_skills else "FAIL",
            f"{len(cfg.required_skills)} shared skill(s) present under {cfg.skills_authority_dir}/"
            if not missing_skills
            else f"missing: {missing_skills}",
        )
    )

    gitignore = root / ".gitignore"
    gi_lines = (
        {ln.strip() for ln in gitignore.read_text(encoding="utf-8", errors="ignore").splitlines()}
        if gitignore.is_file()
        else set()
    )
    required_gi = [f"/{m.strip('/')}/" for m in cfg.skills_mirrors]
    missing_gi = [e for e in required_gi if e not in gi_lines and e.lstrip("/") not in gi_lines]
    results.append(
        _result(
            "skill_mirror_gitignore",
            "PASS" if not missing_gi else "FAIL",
            "client skill mirror dirs ignored in .gitignore"
            if not missing_gi
            else f"missing .gitignore entries: {missing_gi}",
        )
    )
    hygiene_wf = check_github_pr_hygiene_workflow(cfg)
    if hygiene_wf is not None:
        results.append(hygiene_wf)
    return results


def _is_link_or_junction(path: Path) -> bool:
    if path.is_symlink():
        return True
    if os.name == "nt" and path.exists():
        try:
            st = os.lstat(path)
            return bool(getattr(st, "st_reparse_tag", 0))
        except OSError:
            return False
    return False


def _remove_entry(path: Path) -> None:
    if path.is_symlink() or (os.name == "nt" and _is_link_or_junction(path)):
        if path.is_dir():
            path.rmdir()
        else:
            path.unlink()
    elif path.is_dir():
        shutil.rmtree(path)
    elif path.exists():
        path.unlink()


def _mirror_matches(src: Path, dst: Path) -> bool:
    if not dst.exists() and not dst.is_symlink():
        return False
    if _is_link_or_junction(dst):
        try:
            return dst.resolve() == src.resolve()
        except OSError:
            return False
    src_md, dst_md = src / "SKILL.md", dst / "SKILL.md"
    return dst_md.is_file() and src_md.read_bytes() == dst_md.read_bytes()


def fetch_team_registry_skills(
    cfg: DevKitConfig,
    *,
    registry_url: str = "",
    dry_run: bool = False,
) -> tuple[list[Path], dict[str, str]]:
    url = (registry_url or cfg.team_skill_registry_url).strip()
    if not url:
        return [], _result("team_skill_registry", "WARN", "no team_registry_url configured (skipped)")
    cache_dir = cfg.repo_root / ".agent-state" / "team-skill-registry"
    if dry_run:
        existing = (
            sorted(d for d in (cache_dir / "skills").iterdir() if d.is_dir() and (d / "SKILL.md").is_file())
            if (cache_dir / "skills").is_dir()
            else []
        )
        return existing, _result("team_skill_registry", "PASS", f"dry-run: {len(existing)} cached skills (source={url})")

    cache_dir.parent.mkdir(parents=True, exist_ok=True)
    if (cache_dir / ".git").exists():
        proc = subprocess.run(["git", "-C", str(cache_dir), "pull", "--ff-only"], text=True, capture_output=True)
        if proc.returncode != 0:
            return [], _result("team_skill_registry", "FAIL", f"git pull failed: {proc.stderr.strip()[:160]}")
    else:
        proc = subprocess.run(["git", "clone", "--depth", "1", url, str(cache_dir)], text=True, capture_output=True)
        if proc.returncode != 0:
            return [], _result("team_skill_registry", "FAIL", f"git clone failed ({url}): {proc.stderr.strip()[:160]}")
    skills_root = cache_dir / "skills"
    found = sorted(d for d in skills_root.iterdir() if d.is_dir() and (d / "SKILL.md").is_file()) if skills_root.is_dir() else []
    return found, _result("team_skill_registry", "PASS" if found else "WARN", f"{len(found)} team skills synced from {url}")


def sync_client_skills(
    cfg: DevKitConfig,
    *,
    dry_run: bool = False,
    extra_skill_dirs: list[Path] | None = None,
) -> list[dict[str, str]]:
    all_skills = list(discover_repo_skills(cfg))
    seen_names = {d.name for d in all_skills}
    for extra in extra_skill_dirs or []:
        if extra.name not in seen_names and (extra / "SKILL.md").is_file():
            all_skills.append(extra)
            seen_names.add(extra.name)

    results: list[dict[str, str]] = []
    for rel_mirror in cfg.skills_mirrors:
        mirror_dir = cfg.repo_root / rel_mirror
        actions: list[str] = []
        if not dry_run:
            mirror_dir.mkdir(parents=True, exist_ok=True)
        for src in all_skills:
            dst = mirror_dir / src.name
            if _mirror_matches(src, dst):
                actions.append(f"{src.name}=ok")
                continue
            if dry_run:
                actions.append(f"{src.name}={'would-update' if (dst.exists() or dst.is_symlink()) else 'would-create'}")
                continue
            if dst.exists() or dst.is_symlink():
                _remove_entry(dst)
            rel_src = Path(os.path.relpath(src, dst.parent))
            try:
                os.symlink(rel_src, dst, target_is_directory=True)
                actions.append(f"{src.name}=symlink")
            except OSError:
                shutil.copytree(src, dst)
                actions.append(f"{src.name}=copy")
        prefix = "dry-run " if dry_run else ""
        results.append(_result(f"sync:{rel_mirror}", "PASS", prefix + (", ".join(actions) or "no skills")))
    return results


def sync_local_mcp_clients(
    cfg: DevKitConfig,
    *,
    namespace: str = "",
    dry_run: bool = False,
    codex_config_path: Path | None = None,
) -> list[dict[str, str]]:
    """Write env-var-only MetaMCP config for Cursor & Codex (zero plaintext keys, never edits T3 Code settings.json)."""
    base = cfg.metamcp_url.rstrip("/")
    if not base:
        return [_result("sync_mcp", "WARN", "metamcp.url not configured in .ai-devkit.yml (skipped)")]
    ns = (namespace or cfg.metamcp_default_namespace).strip()
    mcp_url = f"{base}/mcp/{ns}"
    srv_name = cfg.metamcp_server_name or "team-mcp"
    results: list[dict[str, str]] = []

    cursor_path = cfg.repo_root / ".cursor" / "mcp.json"
    existing: dict[str, Any] = {}
    if cursor_path.is_file():
        try:
            loaded = json.loads(cursor_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                existing = loaded
        except Exception:
            existing = {}
    servers = existing.get("mcpServers") if isinstance(existing.get("mcpServers"), dict) else {}
    servers[srv_name] = {
        "url": mcp_url,
        "headers": {"Authorization": "Bearer ${env:METAMCP_API_KEY}"},
    }
    existing["mcpServers"] = servers
    if dry_run:
        results.append(_result("sync_mcp:cursor", "PASS", f"dry-run would write {cursor_path} -> {mcp_url}"))
    else:
        cursor_path.parent.mkdir(parents=True, exist_ok=True)
        cursor_path.write_text(json.dumps(existing, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        results.append(_result("sync_mcp:cursor", "PASS", f"updated {cursor_path} ({srv_name} -> {mcp_url})"))

    codex_path = codex_config_path or (Path.home() / ".codex" / "config.toml")
    section_key = re.sub(r"[^a-zA-Z0-9_]", "_", srv_name)
    section_hdr = f"[mcp_servers.{section_key}]"
    block = "\n".join(
        [
            section_hdr,
            f'url = "{mcp_url}"',
            'bearer_token_env_var = "METAMCP_API_KEY"',
        ]
    )
    if dry_run:
        results.append(_result("sync_mcp:codex", "PASS", f"dry-run would upsert {section_hdr} in {codex_path}"))
    else:
        codex_path.parent.mkdir(parents=True, exist_ok=True)
        prev = codex_path.read_text(encoding="utf-8") if codex_path.is_file() else ""
        sec_re = re.compile(rf"(?ms)^\[mcp_servers\.{re.escape(section_key)}\]\n.*?(?=^\[|\Z)")
        if sec_re.search(prev):
            updated = sec_re.sub(block + "\n\n", prev).rstrip() + "\n"
        else:
            updated = (prev.rstrip() + "\n\n" + block + "\n") if prev.strip() else (block + "\n")
        codex_path.write_text(updated, encoding="utf-8")
        results.append(_result("sync_mcp:codex", "PASS", f"upserted {section_hdr} in {codex_path}"))
    return results


def compute_skill_fingerprint(skill_dirs: Iterable[Path]) -> str:
    """Compute deterministic 16-hex SHA-256 fingerprint across sorted SKILL.md payloads."""
    h = hashlib.sha256()
    entries: list[tuple[str, str]] = []
    for sdir in skill_dirs:
        sm = sdir / "SKILL.md"
        if sm.is_file():
            name, _, content = parse_skill_frontmatter(sm)
            entries.append((name.strip().lower(), content))
    for name, content in sorted(entries):
        h.update(f"{name}\0{content}\n".encode("utf-8"))
    return h.hexdigest()[:16]


def _upsert_multica_skill_on_conflict(url: str, headers: dict[str, str], name: str, desc: str, content: str) -> bool:
    list_req = urllib.request.Request(f"{url}/api/skills", method="GET", headers=headers)
    with urllib.request.urlopen(list_req, timeout=15) as resp:
        data = json.loads(resp.read().decode("utf-8") or "[]")
    items = data.get("skills", data) if isinstance(data, dict) else data
    target = next((s for s in (items or []) if isinstance(s, dict) and str(s.get("name") or "").strip().lower() == name.strip().lower()), None)
    if not target or not target.get("id"):
        return False
    put_body = json.dumps({"description": desc or name, "content": content}).encode("utf-8")
    put_req = urllib.request.Request(f"{url}/api/skills/{target['id']}", data=put_body, method="PUT", headers=headers)
    with urllib.request.urlopen(put_req, timeout=15):
        return True


def sync_skills_to_multica(
    cfg: DevKitConfig,
    *,
    dry_run: bool = False,
    extra_skill_dirs: list[Path] | None = None,
    env: Mapping[str, str] | None = None,
) -> list[dict[str, str]]:
    url, ws_id, token = cfg.resolve_multica_auth(env)
    skills = list(discover_repo_skills(cfg)) + [d for d in (extra_skill_dirs or []) if (d / "SKILL.md").is_file()]
    fingerprint = compute_skill_fingerprint(skills)
    if dry_run:
        return [_result("sync_multica_skills", "PASS", f"dry-run: would upsert {len(skills)} skills (fp={fingerprint}) to {url or '(unset)'}")]
    if not (url and ws_id and token):
        return [_result("sync_multica_skills", "WARN", "MULTICA_URL / WORKSPACE_ID / TOKEN not configured (skipped)")]
    headers = {"Authorization": f"Bearer {token}", "X-Workspace-ID": ws_id, "Content-Type": "application/json"}
    pushed = 0
    for sdir in skills:
        name, desc, content = parse_skill_frontmatter(sdir / "SKILL.md")
        body = json.dumps({"name": name, "description": desc or name, "content": content}).encode("utf-8")
        req = urllib.request.Request(f"{url}/api/skills", data=body, method="POST", headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=15):
                pushed += 1
        except urllib.error.HTTPError as exc:
            if exc.code == 409 and _upsert_multica_skill_on_conflict(url, headers, name, desc, content):
                pushed += 1
            elif exc.code != 409:
                return [_result("sync_multica_skills", "FAIL", f"HTTP {exc.code} pushing {name}")]
    return [_result("sync_multica_skills", "PASS", f"synced {pushed}/{len(skills)} skills (fp={fingerprint}) to Multica workspace {ws_id}")]


_ENV_PLACEHOLDER_RE = re.compile(r"^\$(?:\{(?:env:)?[A-Za-z_][A-Za-z0-9_]*\}|[A-Za-z_][A-Za-z0-9_]*)$")
_FULL_AUTH_PLACEHOLDER_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,20}\s+\$(?:\{(?:env:)?[A-Za-z_][A-Za-z0-9_]*\}|[A-Za-z_][A-Za-z0-9_]*)$")
_HEADER_AUTH_RE = re.compile(r"(?i)^(?:authorization\s*[:=]\s*)?(Bearer|Basic)\s+(\S+)$")
_INLINE_AUTH_RE = re.compile(
    r"(?i)\b(?:authorization\s*[:=]\s*(Bearer|Basic)\s+(\S+)|(Bearer|Basic)\s+((?=[A-Za-z0-9._~+/=-]*[0-9._~+/=-])[A-Za-z0-9._~+/=-]{12,}|[A-Za-z0-9._~+/=-]{20,})(?=\s|$|[\"']))"
)
_URL_CRED_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://[^/\s:@]*:([^/\s@]+)@")
_SECRET_VALUE_PATTERNS = (
    ("sk- token", re.compile(r"(?<![A-Za-z0-9_-])sk-[A-Za-z0-9._-]{4,}")),
    ("GitHub token", re.compile(r"(?<![A-Za-z0-9_])(?:gh[pousr]_[A-Za-z0-9_]{4,}|github_pat_[A-Za-z0-9_]{4,})")),
    ("GitLab token", re.compile(r"(?<![A-Za-z0-9_-])glpat-[A-Za-z0-9._-]{4,}")),
    ("service token", re.compile(r"(?<![A-Za-z0-9_-])(?:xox[baprs]-[A-Za-z0-9-]{6,}|AKIA[0-9A-Z]{16}|AIza[0-9A-Za-z_-]{20,})")),
    ("private key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
)
_SENSITIVE_KEY_RE = re.compile(
    r"(?:^|_)(?:api_?keys?|secrets?|tokens?|passwords?|passwd|pwd|pass|private_?keys?|authorizations?|auth_?tokens?|access_?keys?|bearers?|credentials?|auth)(?:$|_)"
    r"|(?:password|passwd|secret|token|credential|api_?key)s?$"
)
_NON_SECRET_KEY_SUFFIX_RE = re.compile(
    r"(?:_env(?:_var)?|_var|_name|_header|_type|_scheme|_mode|_file|_path|_url|_uri|_endpoint|_format|_length|_ttl|_seconds|_ms|_timeout|_enabled)$"
)


def _is_sensitive_key(key_name: str) -> bool:
    norm = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", key_name).replace("-", "_").lower()
    return bool(norm and not _NON_SECRET_KEY_SUFFIX_RE.search(norm) and _SENSITIVE_KEY_RE.search(norm))


def find_mcp_config_secret_violations(mcp_config: Any, *, prefix: str = "mcp_config") -> list[str]:
    """Recursively reject suspected plaintext credentials inside `mcp_config` without echoing secrets."""
    violations: list[str] = []

    def _walk(node: Any, path: str, in_sensitive: bool) -> None:
        if isinstance(node, Mapping):
            for k, v in node.items():
                _walk(v, f"{path}.{k}", in_sensitive or _is_sensitive_key(str(k)))
        elif isinstance(node, (list, tuple)):
            for idx, item in enumerate(node):
                _walk(item, f"{path}[{idx}]", in_sensitive)
        elif isinstance(node, str) and node.strip():
            val = node.strip()
            hm = _HEADER_AUTH_RE.fullmatch(val)
            if hm and not _ENV_PLACEHOLDER_RE.fullmatch(hm.group(2)):
                return violations.append(f"{path}: plaintext {hm.group(1)} credential (use env var placeholder)")
            for im in _INLINE_AUTH_RE.finditer(val):
                scheme, tok = (im.group(1), im.group(2)) if im.group(1) else (im.group(3), im.group(4))
                if im.group(1) is None and re.fullmatch(r"[a-z]+(?:-[a-z]+)+", tok):
                    continue
                if not _ENV_PLACEHOLDER_RE.fullmatch(tok):
                    return violations.append(f"{path}: plaintext {scheme} credential (use env var placeholder)")
            um = _URL_CRED_RE.search(val)
            if um and not _ENV_PLACEHOLDER_RE.fullmatch(um.group(1)):
                return violations.append(f"{path}: embedded URL credential")
            for label, pat in _SECRET_VALUE_PATTERNS:
                if pat.search(val):
                    return violations.append(f"{path}: suspected plaintext {label}")
            if in_sensitive and not (_ENV_PLACEHOLDER_RE.fullmatch(val) or _FULL_AUTH_PLACEHOLDER_RE.fullmatch(val)):
                violations.append(f"{path}: sensitive field must use env var placeholder")
        elif node is not None and in_sensitive:
            violations.append(f"{path}: sensitive field must use env var placeholder")

    _walk(mcp_config, prefix, False)
    return violations


def _index_multica_named(raw: Any, wrapper_key: str) -> tuple[dict[str, dict[str, Any]], set[str]]:
    items = raw.get(wrapper_key, []) if isinstance(raw, dict) else raw
    by_name: dict[str, dict[str, Any]] = {}
    dups: set[str] = set()
    for item in items if isinstance(items, list) else ():
        key = str(item.get("name") or "").strip().lower() if isinstance(item, dict) else ""
        if key:
            (dups.add(key) if key in by_name else by_name.__setitem__(key, item))
    return by_name, dups


def _extract_remote_skill_ids(agent: Mapping[str, Any], skill_name_to_id: Mapping[str, str]) -> list[str]:
    raw_ids = agent.get("skill_ids")
    raw_skills = agent.get("skills")
    if isinstance(raw_ids, list) and (raw_ids or not (isinstance(raw_skills, list) and raw_skills)):
        return sorted({str(x).strip() for x in raw_ids if str(x).strip()})
    if not isinstance(raw_skills, list):
        return []
    ids: set[str] = set()
    for item in raw_skills:
        if isinstance(item, Mapping):
            sid = str(item.get("id") or item.get("skill_id") or "").strip()
            if not sid and item.get("name"):
                sid = skill_name_to_id.get(str(item["name"]).strip().lower(), "")
        elif isinstance(item, str):
            sid = skill_name_to_id.get(item.strip().lower(), item.strip())
        else:
            continue
        if sid:
            ids.add(sid)
    return sorted(ids)


def _normalize_remote_mcp_config(raw: Any) -> dict[str, Any] | None:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return {}
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        try:
            loaded = json.loads(raw)
            return loaded if isinstance(loaded, dict) else None
        except ValueError:
            return None
    return None


def _validate_agent_profiles(profiles: Any) -> list[dict[str, str]]:
    if not isinstance(profiles, Mapping):
        return [_result("sync_multica_agents", "FAIL", "multica.agent_profiles must be a mapping (fail-closed)")]
    if any(isinstance(v, dict) and "_invalid_root" in v for v in profiles.values()):
        return [_result("sync_multica_agents", "FAIL", "multica.agent_profiles must be a mapping (fail-closed)")]
    errs: list[dict[str, str]] = []
    seen_keys: dict[str, str] = {}
    for agent_name, prof in profiles.items():
        chk = f"sync_multica_agent:{agent_name}"
        if not isinstance(prof, dict) or "_invalid" in prof:
            errs.append(_result(chk, "FAIL", "profile must be a mapping with a non-empty name (fail-closed)"))
            continue
        if "_duplicate_of" in prof:
            errs.append(_result(chk, "FAIL", f"duplicate agent profile name {prof.get('_name', agent_name)!r} conflicts with {prof['_duplicate_of']!r} (fail-closed)"))
            continue
        norm = str(agent_name).strip().lower()
        if norm in seen_keys:
            errs.append(_result(chk, "FAIL", f"duplicate agent profile name {agent_name!r} conflicts with {seen_keys[norm]!r} (fail-closed)"))
            continue
        seen_keys[norm] = str(agent_name)
        for field_name in ("skills", "disabled_runtime_skills"):
            val = prof.get(field_name)
            if not isinstance(val, list) or not all(isinstance(x, str) and x.strip() for x in val):
                errs.append(_result(chk, "FAIL", f"{field_name} must be a list of non-empty strings (fail-closed)"))
        mcp_cfg = prof.get("mcp_config")
        if mcp_cfg is not None and not isinstance(mcp_cfg, dict):
            errs.append(_result(chk, "FAIL", "mcp_config must be a mapping or null (fail-closed)"))
        elif isinstance(mcp_cfg, dict):
            sec_errs = find_mcp_config_secret_violations(mcp_cfg)
            if sec_errs:
                errs.append(_result(chk, "FAIL", f"secret policy violation: {'; '.join(sec_errs[:3])}"))
    return errs


def sync_agent_profiles_to_multica(
    cfg: DevKitConfig, *, dry_run: bool = False, env: Mapping[str, str] | None = None
) -> list[dict[str, str]]:
    """Idempotently align `multica.agent_profiles` (`skills`/`disabled_runtime_skills` declarative, `mcp_config: null` leaves remote untouched)."""
    profiles = getattr(cfg, "multica_agent_profiles", None)
    if profiles is None or (isinstance(profiles, Mapping) and not profiles):
        return [_result("sync_multica_agents", "WARN", "no multica.agent_profiles configured in .ai-devkit.yml (skipped)")]
    val_errs = _validate_agent_profiles(profiles)
    if val_errs:
        return val_errs
    url, ws_id, token = cfg.resolve_multica_auth(env)
    if not (url and ws_id and token):
        return [_result("sync_multica_agents", "WARN", f"{'dry-run: ' if dry_run else ''}MULTICA_URL / WORKSPACE_ID / TOKEN not configured (skipped)")]
    try:
        agents_by_name, dup_agents = _index_multica_named(multica_request(url, token, ws_id, "GET", "/api/agents"), "agents")
        skills_by_name, dup_skills = _index_multica_named(multica_request(url, token, ws_id, "GET", "/api/skills"), "skills")
    except (urllib.error.HTTPError, urllib.error.URLError, OSError, ValueError, TypeError) as exc:
        return [_result("sync_multica_agents", "FAIL", f"failed to query Multica agents/skills: {type(exc).__name__}: {exc}")]
    skill_name_to_id = {k: str(v.get("id") or "").strip() for k, v in skills_by_name.items() if str(v.get("id") or "").strip()}
    results: list[dict[str, str]] = []
    for agent_name, prof in profiles.items():
        chk, akey = f"sync_multica_agent:{agent_name}", str(agent_name).strip().lower()
        remote = agents_by_name.get(akey)
        agent_id = str(remote.get("id") or "").strip() if remote else ""
        if akey in dup_agents or not remote or not agent_id:
            reason = f"ambiguous duplicate Multica agent name {agent_name!r}" if akey in dup_agents else f"unknown Multica agent {agent_name!r}"
            results.append(_result(chk, "FAIL", f"{reason} (fail-closed)"))
            continue
        missing = [s for s in prof["skills"] if s.strip().lower() not in dup_skills and s.strip().lower() not in skill_name_to_id]
        dups = [s for s in prof["skills"] if s.strip().lower() in dup_skills]
        if missing or dups:
            parts = ([f"unknown Multica skill(s): {', '.join(missing)}"] if missing else []) + ([f"ambiguous Multica skill(s): {', '.join(dups)}"] if dups else [])
            results.append(_result(chk, "FAIL", f"{'; '.join(parts)} (fail-closed)"))
            continue
        desired_sids = sorted({skill_name_to_id[s.strip().lower()] for s in prof["skills"]})
        remote_sids = _extract_remote_skill_ids(remote, skill_name_to_id)
        desired_dis = sorted({s.strip() for s in prof["disabled_runtime_skills"] if s.strip()})
        raw_dis = remote.get("disabled_runtime_skills")
        remote_dis = sorted({str(x).strip() for x in raw_dis if str(x).strip()}) if isinstance(raw_dis, list) else []
        desired_mcp = prof.get("mcp_config")
        drifted = [
            name for name, changed in (
                ("skills", desired_sids != remote_sids),
                ("disabled_runtime_skills", desired_dis != remote_dis),
                ("mcp_config", desired_mcp is not None and desired_mcp != _normalize_remote_mcp_config(remote.get("mcp_config"))),
            ) if changed
        ]
        if not drifted:
            results.append(_result(chk, "PASS", f"{'dry-run: ' if dry_run else ''}in-sync (skipped)"))
            continue
        if dry_run:
            results.append(_result(chk, "WARN", f"dry-run: drift detected ({', '.join(drifted)}) — would update"))
            continue
        qid = urllib.parse.quote(agent_id, safe="")
        try:
            if "skills" in drifted:
                multica_request(url, token, ws_id, "PUT", f"/api/agents/{qid}/skills", {"skill_ids": desired_sids})
            patch = {k: v for k, v in (("disabled_runtime_skills", desired_dis), ("mcp_config", desired_mcp)) if k in drifted}
            if patch:
                multica_request(url, token, ws_id, "PUT", f"/api/agents/{qid}", patch)
            results.append(_result(chk, "PASS", f"updated ({', '.join(drifted)})"))
        except (urllib.error.HTTPError, urllib.error.URLError, OSError, ValueError, TypeError) as exc:
            results.append(_result(chk, "FAIL", f"failed updating {agent_name!r}: {type(exc).__name__}: {exc}"))
    return results


def probe_endpoint(name: str, url: str, timeout: float = 3.0) -> dict[str, str]:
    if not url:
        return _result(name, "WARN", "not configured")
    try:
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return _result(name, "PASS", f"HTTP {resp.status} ({url})")
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            return _result(name, "PASS", f"HTTP {exc.code} reachable & auth-protected ({url})")
        return _result(name, "WARN", f"HTTP {exc.code} ({url})")
    except (urllib.error.URLError, socket.timeout, OSError) as exc:
        return _result(name, "FAIL", f"unreachable ({url}): {exc}")


def format_mcp_client_guide(cfg: DevKitConfig) -> str:
    if not cfg.metamcp_url:
        return ""
    ns = cfg.metamcp_default_namespace
    srv = cfg.metamcp_server_name
    url = f"{cfg.metamcp_url.rstrip('/')}/mcp/{ns}"
    lines = [f"=== Unified MetaMCP Gateway Guide ({cfg.metamcp_url}) ==="]
    for ns_name, desc in cfg.metamcp_namespaces.items():
        lines.append(f"  - {cfg.metamcp_url.rstrip('/')}/mcp/{ns_name}  # {desc}")
    lines += [
        "",
        f"1. Claude Code CLI: claude mcp add --transport http {srv} {url} --header \"Authorization: Bearer $METAMCP_API_KEY\"",
        "2. Cursor / Codex: auto-configured via `ai-devkit sync --sync-mcp` (zero plaintext secrets)",
        f"3. T3 Code (never edit settings.json): register `{srv}` via built-in `t3_mcp_server_update` pointing to `{url}`.",
    ]
    return "\n".join(lines)


def check_profile_readiness(cfg: DevKitConfig, target_level: str) -> list[dict[str, str]]:
    """Verify incremental repository readiness for `l2`, `l3-lite`, `l3-full`, or `l4-multica`."""
    level = (target_level or "").strip().lower()
    order = {"l2": 0, "l3-lite": 1, "l3-full": 2, "l4-multica": 3}
    if level not in order:
        return [_result("profile_readiness", "FAIL", f"unsupported target level: {target_level!r}")]
    rank = order[level]
    root = cfg.repo_root
    is_gh = cfg.forge_provider in ("github", "dual") or (cfg.forge_provider == "auto" and (root / ".github").is_dir())
    is_self = (root / "ai_devkit" / "__init__.py").is_file() and (root / "pyproject.toml").is_file()
    out: list[dict[str, str]] = []

    def _req(name: str, ok: bool, ok_msg: str, fail_msg: str, *, warn_only: bool = False) -> None:
        status = "PASS" if ok else ("WARN" if warn_only else "FAIL")
        out.append(_result(name, status, ok_msg if ok else fail_msg))

    if rank >= 0:
        _req("profile_l2_config", cfg.config_path is not None and cfg.config_path.is_file(), ".ai-devkit config present", "missing .ai-devkit.yml")
    if rank >= 1:
        _req("profile_l3_lite_two_team_flag", bool(cfg.require_two_team_review), "require_two_team_review=true", "gates.require_two_team_review must be true for l3-lite+")
        _req("profile_l3_lite_reviewed_sha", bool(cfg.require_reviewed_sha), "require_reviewed_sha=true", "gates.require_reviewed_sha must be true for l3-lite+")
        skill_ok = (root / ".agents" / "skills" / "two-team-delivery" / "SKILL.md").is_file()
        _req("profile_l3_lite_skill", skill_ok, "two-team-delivery skill present", "missing .agents/skills/two-team-delivery/SKILL.md")
        loader_ok = (root / "tools" / "ci" / "_devkit_loader.py").is_file()
        _req("profile_l3_lite_loader", loader_ok, "pinned _devkit_loader.py present", "missing tools/ci/_devkit_loader.py (run `ai-devkit init --with-loader`)", warn_only=is_self)
        if is_gh:
            hyg_wf = root / ".github" / "workflows" / "pr-hygiene.yml"
            _req("profile_l3_lite_pr_hygiene", hyg_wf.is_file(), "pr-hygiene.yml present", "missing .github/workflows/pr-hygiene.yml")
    if rank >= 2:
        _req("profile_l3_full_reviewer_id", bool(cfg.strict_reviewer_identity), "strict_reviewer_identity=true", "gates.strict_reviewer_identity must be true for l3-full+")
        _req("profile_l3_full_auto_tier2", bool(cfg.auto_tier2_two_team), "auto_tier2_two_team=true", "risk_tiers.auto_tier2_two_team must be true for l3-full+")
        _req("profile_l3_full_test_integrity", bool(cfg.require_test_integrity), "require_test_integrity=true", "gates.require_test_integrity must be true for l3-full+")
        if is_gh:
            rev_wf = root / ".github" / "workflows" / "two-team-review.yml"
            _req("profile_l3_full_review_wf", rev_wf.is_file(), "two-team-review.yml present", "missing .github/workflows/two-team-review.yml")
    if rank >= 3:
        _req("profile_l4_allowed_paths", bool(cfg.require_allowed_paths), "require_allowed_paths=true", "gates.require_allowed_paths must be true for l4-multica")
        _req("profile_l4_multica_url", bool(cfg.multica_url), f"multica.url={cfg.multica_url}", "multica.url must be configured for l4-multica")
        if is_gh:
            relay_wf = root / ".github" / "workflows" / "multica-triage-relay.yml"
            _req("profile_l4_relay_wf", relay_wf.is_file(), "multica-triage-relay.yml present", "missing .github/workflows/multica-triage-relay.yml")
    return out
