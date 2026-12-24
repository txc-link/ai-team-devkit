"""One-command repository onboarding scaffold (`ai-devkit init`).

Bootstraps any new or existing Git repository with GitLab, GitHub, or Dual-Forge assets:
  - `.ai-devkit.yml` (project & infrastructure config, zero secrets)
  - `AGENTS.md` (engineering operating contract <= 120L)
  - `.agents/skills/` (AAIF shared skills)
  - `.gitlab/` and/or `.github/` templates, labels, CODEOWNERS & CI workflows
  - `tools/evolution/ledger.jsonl` + initial shrink-only gate baselines under `tools/gates/baselines/`
  - `.gitignore` mirror entries (`/.claude/skills/`, `/.cursor/skills/`, `/.agent-state/`, `/.cursor/mcp.json`)
"""
from __future__ import annotations

import json
from pathlib import Path
import shutil
from typing import Any

from .config import load_config
from .gates.engine import run_gates
from .loader_guard import render_devkit_loader_template

TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
VALID_PROFILES: tuple[str, ...] = ("l2", "l3-lite", "l3-full", "l4-multica")
VALID_STACKS: tuple[str, ...] = ("python", "node", "typescript", "go", "rust", "java")
STACK_DEFAULT_CI_COMMANDS: dict[str, dict[str, str]] = {
    "python": {"test": "python -m unittest discover -s tests -v", "lint": "python -m compileall -q ."},
    "node": {"test": "npm test", "lint": "npm run lint", "typecheck": "npx tsc --noEmit"},
    "typescript": {"test": "npm test", "lint": "npm run lint", "typecheck": "npx tsc --noEmit"},
    "go": {"test": "go test ./...", "lint": "go vet ./..."},
    "rust": {"test": "cargo test", "lint": "cargo clippy --all-targets"},
    "java": {"test": "./gradlew test", "build": "./gradlew build -x test"},
}
STACK_CUSTOM_GATES: dict[str, list[dict[str, Any]]] = {
    "node": [{"name": "tsc-typecheck", "command": "npx tsc --noEmit", "fix_pattern": "Fix TypeScript type errors reported by tsc --noEmit.", "reverify_cmd": "npx tsc --noEmit"}],
    "typescript": [{"name": "tsc-typecheck", "command": "npx tsc --noEmit", "fix_pattern": "Fix TypeScript type errors reported by tsc --noEmit.", "reverify_cmd": "npx tsc --noEmit"}],
    "go": [{"name": "go-vet", "command": "go vet ./...", "fix_pattern": "Fix static defects reported by go vet ./...", "reverify_cmd": "go vet ./..."}],
    "rust": [{"name": "cargo-clippy", "command": "cargo clippy --all-targets", "fix_pattern": "Fix clippy warnings reported by cargo clippy --all-targets.", "reverify_cmd": "cargo clippy --all-targets"}],
}
_PY_UNIT_TEST_STEPS_BLOCK = (
    "      - uses: actions/setup-python@v5\n"
    "        with:\n"
    '          python-version: "3.12"\n'
    "      - name: Run tests\n"
    "        run: python -m unittest discover -s tests -v"
)


def _render_github_unit_test_steps(stacks: list[str]) -> str:
    steps: list[str] = []
    seen: set[str] = set()
    for st in stacks or ["python"]:
        key = "node" if st in ("node", "typescript") else st
        if key in seen:
            continue
        seen.add(key)
        if key == "python":
            steps.append(_PY_UNIT_TEST_STEPS_BLOCK)
        elif key == "node":
            steps.append(
                "      - uses: actions/setup-node@v4\n        with:\n          node-version: \"22\"\n"
                "      - name: Install dependencies & test\n        run: |\n          npm ci\n          npx tsc --noEmit\n          npm test"
            )
        elif key == "go":
            steps.append(
                "      - uses: actions/setup-go@v5\n        with:\n          go-version: \"1.23\"\n"
                "      - name: Go vet & test\n        run: |\n          go vet ./...\n          go test ./..."
            )
        elif key == "rust":
            steps.append("      - name: Rust clippy & test\n        run: |\n          cargo clippy --all-targets\n          cargo test")
        elif key == "java":
            steps.append(
                "      - uses: actions/setup-java@v4\n        with:\n          distribution: temurin\n          java-version: \"21\"\n"
                "      - name: Gradle test\n        run: ./gradlew test"
            )
    return "\n".join(steps) if steps else _PY_UNIT_TEST_STEPS_BLOCK


def _collect_stack_custom_gates(stacks: list[str]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for st in stacks or ["python"]:
        for spec in STACK_CUSTOM_GATES.get(st, ()):
            name = str(spec["name"])
            if name not in seen:
                seen.add(name)
                out.append(spec)
    return out


def _resolve_profile_flags(profile: str, *, l3: bool, with_loader: bool) -> tuple[str, dict[str, bool]]:
    eff = (profile or "").strip().lower()
    if not eff and l3:
        eff = "l3-full"
    if eff and eff not in VALID_PROFILES:
        raise ValueError(f"unsupported profile {profile!r}; expected one of {', '.join(VALID_PROFILES)}")
    if eff == "l4-multica":
        return eff, {
            "require_two_team_review": True,
            "require_reviewed_sha": True,
            "strict_reviewer_identity": True,
            "auto_tier2_two_team": True,
            "require_test_integrity": True,
            "require_allowed_paths": True,
            "with_loader": True,
            "two_team_workflow": True,
            "kb_sync_workflow": True,
        }
    if eff == "l3-full":
        return eff, {
            "require_two_team_review": True,
            "require_reviewed_sha": True,
            "strict_reviewer_identity": True,
            "auto_tier2_two_team": True,
            "require_test_integrity": True,
            "require_allowed_paths": False,
            "with_loader": True,
            "two_team_workflow": True,
            "kb_sync_workflow": False,
        }
    if eff == "l3-lite":
        return eff, {
            "require_two_team_review": True,
            "require_reviewed_sha": True,
            "strict_reviewer_identity": False,
            "auto_tier2_two_team": False,
            "require_test_integrity": False,
            "require_allowed_paths": False,
            "with_loader": True,
            "two_team_workflow": False,
            "kb_sync_workflow": False,
        }
    return eff or "l2", {
        "require_two_team_review": False,
        "require_reviewed_sha": False,
        "strict_reviewer_identity": False,
        "auto_tier2_two_team": False,
        "require_test_integrity": False,
        "require_allowed_paths": False,
        "with_loader": bool(with_loader),
        "two_team_workflow": False,
        "kb_sync_workflow": False,
    }


def _write_if_needed(path: Path, content: str, *, force: bool = False) -> str:
    if path.exists() and not force:
        return "skipped"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8", newline="\n")
    return "written"


def _ensure_gitignore(repo_root: Path) -> str:
    snippet = (TEMPLATES_DIR / "gitignore_snippet.txt").read_text(encoding="utf-8").strip()
    gi = repo_root / ".gitignore"
    existing = gi.read_text(encoding="utf-8", errors="ignore") if gi.is_file() else ""
    if "/.claude/skills/" in existing and "/.cursor/skills/" in existing:
        return "ok"
    updated = (existing.rstrip() + "\n\n" + snippet + "\n") if existing.strip() else (snippet + "\n")
    gi.write_text(updated, encoding="utf-8", newline="\n")
    return "updated"


def _render_config_yaml(
    *,
    project_name: str,
    project_slug: str,
    default_branch: str,
    work_item_prefix: str,
    forge: str,
    gitlab_host: str,
    gitlab_project_id: str,
    github_repo: str,
    github_runner: str,
    multica_url: str,
    multica_workspace_id: str,
    metamcp_url: str,
    ci_python_image: str,
    runner_tags: list[str],
    required_skills: list[str],
    gitlab_scheme: str = "https",
    project_profile: str = "",
    project_stacks: list[str] | None = None,
    ci_test_command: str = "",
    ci_lint_command: str = "",
    ci_typecheck_command: str = "",
    ci_build_command: str = "",
    custom_gates: list[dict[str, Any]] | None = None,
    require_two_team_review: bool = False,
    require_reviewed_sha: bool = False,
    strict_reviewer_identity: bool = False,
    auto_tier2_two_team: bool = False,
    require_test_integrity: bool = False,
    require_allowed_paths: bool = False,
) -> str:
    tags_json = json.dumps(runner_tags, ensure_ascii=False)
    skills_json = json.dumps(required_skills, ensure_ascii=False)
    stacks_json = json.dumps(project_stacks or ["python"], ensure_ascii=False)
    req_two_team_s = "true" if require_two_team_review else "false"
    req_rsha_s = "true" if require_reviewed_sha else "false"
    strict_id_s = "true" if strict_reviewer_identity else "false"
    auto_t2_s = "true" if auto_tier2_two_team else "false"
    req_ti_s = "true" if require_test_integrity else "false"
    req_ap_s = "true" if require_allowed_paths else "false"
    env_prefix = "".join(ch if ch.isalnum() else "_" for ch in project_name.upper()).strip("_") or "AI_DEVKIT"
    raw_gl_host = gitlab_host.strip().rstrip("/")
    eff_scheme = gitlab_scheme.strip().lower() if str(gitlab_scheme or "").strip().lower() in ("http", "https") else "https"
    if raw_gl_host.lower().startswith("http://"):
        eff_scheme = "http"
        raw_gl_host = raw_gl_host[7:].strip("/")
    elif raw_gl_host.lower().startswith("https://"):
        eff_scheme = "https"
        raw_gl_host = raw_gl_host[8:].strip("/")
    api_url = f"{eff_scheme}://{raw_gl_host}/api/v4" if raw_gl_host else ""
    forge_val = forge if forge in ("gitlab", "github", "dual") else "auto"
    return "\n".join(
        [
            "# Generated by `ai-devkit init` — keep tokens/secrets in environment variables only.",
            "project:",
            f'  name: "{project_name}"',
            f'  slug: "{project_slug}"',
            f'  profile: "{project_profile}"',
            f"  stacks: {stacks_json}",
            f'  default_branch: "{default_branch}"',
            f'  work_item_prefix: "{work_item_prefix}"',
            f'  env_prefix: "{env_prefix}"',
            "",
            "forge:",
            f'  provider: "{forge_val}"',
            "",
            "gitlab:",
            f'  host: "{raw_gl_host}"',
            f'  api_url: "{api_url}"',
            f'  project_id: "{gitlab_project_id}"',
            f'  ci_python_image: "{ci_python_image}"',
            f"  runner_tags: {tags_json}",
            "",
            "github:",
            f'  repo: "{github_repo or project_slug}"',
            '  api_url: "https://api.github.com"',
            f'  runner: "{github_runner}"',
            '  labels_path: ".github/labels.yml"',
            "",
            "multica:",
            f'  url: "{multica_url}"',
            f'  workspace_slug: "{project_name}"',
            f'  workspace_id: "{multica_workspace_id}"',
            f'  sandbox_agent: "{project_name}-sandbox-agent"',
            "  ignore_work_items: []",
            "",
            "metamcp:",
            f'  url: "{metamcp_url}"',
            f'  default_namespace: "{project_name}-readonly"',
            f'  server_name: "{project_name}-mcp"',
            "  namespaces:",
            f'    {project_name}-readonly: "默认只读开发空间"',
            f'    {project_name}-backend: "后端只读空间"',
            f'    {project_name}-ci: "CI 与运维排障空间"',
            "",
            "skills:",
            '  authority_dir: ".agents/skills"',
            '  mirrors: [".claude/skills", ".cursor/skills"]',
            '  team_registry_url: ""',
            "",
            "risk_tiers:",
            "  max_ai_net_lines: 350",
            "  max_ai_business_files: 8",
            "  max_gc_diff_lines: 200",
            "  max_repair_rounds: 2",
            f"  auto_tier2_two_team: {auto_t2_s}",
            "",
            "ci:",
            f'  test_command: "{ci_test_command}"',
            *([f'  lint_command: "{ci_lint_command}"'] if ci_lint_command else []),
            *([f'  typecheck_command: "{ci_typecheck_command}"'] if ci_typecheck_command else []),
            *([f'  build_command: "{ci_build_command}"'] if ci_build_command else []),
            "",
            "gates:",
            '  enabled: ["file_sizes", "repo_hygiene", "py_undefined_symbols", "py_cycles", "module_boundaries", "evolution_sync", "anti_cheat", "mr_hygiene"]',
            f"  require_two_team_review: {req_two_team_s}",
            f"  require_reviewed_sha: {req_rsha_s}",
            f"  strict_reviewer_identity: {strict_id_s}",
            f"  require_test_integrity: {req_ti_s}",
            f"  require_allowed_paths: {req_ap_s}",
            "  max_file_lines: 800",
            "  max_root_agents_lines: 120",
            '  baselines_dir: "tools/gates/baselines"',
            '  ledger_path: "tools/evolution/ledger.jsonl"',
            '  required_agents: ["AGENTS.md"]',
            f"  required_skills: {skills_json}",
            "  boundary_rules: []",
            f"  custom_gates: {json.dumps(custom_gates or [], ensure_ascii=False)}",
            "",
        ]
    )


def init_repository(
    target_dir: Path,
    *,
    project_name: str = "",
    project_slug: str = "",
    default_branch: str = "main",
    work_item_prefix: str = "TASK",
    forge: str = "gitlab",
    gitlab_host: str = "",
    gitlab_scheme: str = "https",
    gitlab_project_id: str = "",
    github_repo: str = "",
    github_runner: str = "ubuntu-latest",
    multica_url: str = "",
    multica_workspace_id: str = "",
    metamcp_url: str = "",
    ci_python_image: str = "python:3.12-slim",
    runner_tags: list[str] | None = None,
    with_ci: bool = True,
    with_loader: bool = False,
    with_kb_sync: bool = False,
    l3: bool = False,
    profile: str = "",
    stacks: list[str] | None = None,
    force: bool = False,
) -> dict[str, Any]:
    root = target_dir.resolve()
    root.mkdir(parents=True, exist_ok=True)
    name = project_name.strip() or root.name
    tags = runner_tags or ["docker", "linux"]
    eff_forge = (forge or "gitlab").strip().lower()
    if eff_forge not in ("gitlab", "github", "dual"):
        eff_forge = "gitlab"
    include_gitlab = eff_forge in ("gitlab", "dual")
    include_github = eff_forge in ("github", "dual")
    eff_profile, pflags = _resolve_profile_flags(profile, l3=l3, with_loader=with_loader)
    eff_stacks = [s.strip().lower() for s in (stacks or ["python"]) if s and s.strip()]
    for st in eff_stacks:
        if st not in VALID_STACKS:
            raise ValueError(f"unsupported stack {st!r}; expected one of {', '.join(VALID_STACKS)}")
    primary_stack = eff_stacks[0] if eff_stacks else "python"
    ci_defaults = STACK_DEFAULT_CI_COMMANDS.get(primary_stack, {})
    ci_test_cmd = ci_defaults.get("test", "")
    starter_custom_gates = _collect_stack_custom_gates(eff_stacks)
    eff_with_loader = pflags["with_loader"]
    eff_l3 = bool(l3 or eff_profile in ("l3-full", "l4-multica"))
    actions: dict[str, str] = {}

    required_skills = [
        ".agents/skills/ai-autopilot/SKILL.md",
        ".agents/skills/two-team-delivery/SKILL.md",
        ".agents/skills/verify-repo/SKILL.md",
        ".agents/skills/incident-evolution/SKILL.md",
    ]
    if include_gitlab:
        required_skills.insert(1, ".agents/skills/gitlab-mr-delivery/SKILL.md")
    if include_github:
        required_skills.append(".agents/skills/github-pr-delivery/SKILL.md")

    cfg_text = _render_config_yaml(
        project_name=name,
        project_slug=project_slug.strip(),
        default_branch=default_branch,
        work_item_prefix=work_item_prefix.upper(),
        forge=eff_forge,
        gitlab_host=gitlab_host.strip(),
        gitlab_scheme=gitlab_scheme,
        gitlab_project_id=gitlab_project_id.strip(),
        github_repo=github_repo.strip(),
        github_runner=github_runner.strip() or "ubuntu-latest",
        multica_url=multica_url.strip(),
        multica_workspace_id=multica_workspace_id.strip(),
        metamcp_url=metamcp_url.strip(),
        ci_python_image=ci_python_image,
        runner_tags=tags,
        required_skills=required_skills,
        project_profile=eff_profile,
        project_stacks=eff_stacks,
        ci_test_command=ci_test_cmd,
        ci_lint_command=ci_defaults.get("lint", ""),
        ci_typecheck_command=ci_defaults.get("typecheck", ""),
        ci_build_command=ci_defaults.get("build", ""),
        custom_gates=starter_custom_gates,
        require_two_team_review=pflags["require_two_team_review"],
        require_reviewed_sha=pflags["require_reviewed_sha"],
        strict_reviewer_identity=pflags["strict_reviewer_identity"],
        auto_tier2_two_team=pflags["auto_tier2_two_team"],
        require_test_integrity=pflags["require_test_integrity"],
        require_allowed_paths=pflags["require_allowed_paths"],
    )
    actions[".ai-devkit.yml"] = _write_if_needed(root / ".ai-devkit.yml", cfg_text, force=force)

    agents_tmpl = (TEMPLATES_DIR / "AGENTS.md.tmpl").read_text(encoding="utf-8")
    actions["AGENTS.md"] = _write_if_needed(
        root / "AGENTS.md",
        agents_tmpl.format(project_name=name, default_branch=default_branch),
        force=force,
    )

    if include_gitlab:
        actions[".gitlab/issue_templates/agent_ready.md"] = _write_if_needed(
            root / ".gitlab" / "issue_templates" / "agent_ready.md",
            (TEMPLATES_DIR / "gitlab_issue_agent_ready.md.tmpl").read_text(encoding="utf-8"),
            force=force,
        )
        mr_tmpl = (TEMPLATES_DIR / "gitlab_mr_default.md.tmpl").read_text(encoding="utf-8")
        actions[".gitlab/merge_request_templates/Default.md"] = _write_if_needed(
            root / ".gitlab" / "merge_request_templates" / "Default.md",
            mr_tmpl.format(work_item_prefix=work_item_prefix.upper()),
            force=force,
        )
        if with_ci:
            ci_tmpl = (TEMPLATES_DIR / "gitlab-ci.yml.tmpl").read_text(encoding="utf-8")
            tags_yaml = "\n".join(f"    - {t}" for t in tags)
            actions[".gitlab-ci.yml"] = _write_if_needed(
                root / ".gitlab-ci.yml",
                ci_tmpl.format(ci_python_image=ci_python_image, runner_tags_yaml=tags_yaml),
                force=force,
            )

    if include_github:
        actions[".github/labels.yml"] = _write_if_needed(
            root / ".github" / "labels.yml",
            (TEMPLATES_DIR / "github_labels.yml.tmpl").read_text(encoding="utf-8"),
            force=force,
        )
        actions[".github/CODEOWNERS"] = _write_if_needed(
            root / ".github" / "CODEOWNERS",
            (TEMPLATES_DIR / "github_codeowners.tmpl").read_text(encoding="utf-8"),
            force=force,
        )
        actions[".github/ISSUE_TEMPLATE/agent_ready.md"] = _write_if_needed(
            root / ".github" / "ISSUE_TEMPLATE" / "agent_ready.md",
            (TEMPLATES_DIR / "github_issue_agent_ready.md.tmpl").read_text(encoding="utf-8"),
            force=force,
        )
        pr_tmpl = (TEMPLATES_DIR / "github_pr_default.md.tmpl").read_text(encoding="utf-8")
        actions[".github/PULL_REQUEST_TEMPLATE.md"] = _write_if_needed(
            root / ".github" / "PULL_REQUEST_TEMPLATE.md",
            pr_tmpl.format(work_item_prefix=work_item_prefix.upper()),
            force=force,
        )
        if with_ci:
            wf_specs = [
                ("github_ci.yml.tmpl", ".github/workflows/ci.yml"),
                ("github_pr_hygiene.yml.tmpl", ".github/workflows/pr-hygiene.yml"),
                ("github_merge_queue.yml.tmpl", ".github/workflows/pr-merge-queue-and-radar.yml"),
                ("github_flywheel.yml.tmpl", ".github/workflows/scheduled-flywheel.yml"),
                ("github_multica_triage_relay.yml.tmpl", ".github/workflows/multica-triage-relay.yml"),
            ]
            if pflags["two_team_workflow"]:
                wf_specs.append(("github_two_team_review.yml.tmpl", ".github/workflows/two-team-review.yml"))
            if with_kb_sync or pflags["kb_sync_workflow"]:
                wf_specs.append(("github_multica_kb_sync.yml.tmpl", ".github/workflows/multica-kb-sync.yml"))
            for src_name, dst_rel in wf_specs:
                tmpl = (TEMPLATES_DIR / src_name).read_text(encoding="utf-8")
                rendered = tmpl.format(
                    default_branch=default_branch,
                    github_runner=github_runner.strip() or "ubuntu-latest",
                )
                if src_name == "github_ci.yml.tmpl" and eff_stacks != ["python"]:
                    rendered = rendered.replace(_PY_UNIT_TEST_STEPS_BLOCK, _render_github_unit_test_steps(eff_stacks), 1)
                actions[dst_rel] = _write_if_needed(root / dst_rel, rendered, force=force)

    skills_src = TEMPLATES_DIR / "skills"
    allowed_skills = {"ai-autopilot", "two-team-delivery", "verify-repo", "incident-evolution"}
    if include_gitlab:
        allowed_skills.add("gitlab-mr-delivery")
    if include_github:
        allowed_skills.add("github-pr-delivery")
    for sdir in sorted(d for d in skills_src.iterdir() if d.is_dir() and d.name in allowed_skills):
        dst = root / ".agents" / "skills" / sdir.name
        rel = f".agents/skills/{sdir.name}/SKILL.md"
        if dst.exists() and not force:
            actions[rel] = "skipped"
        else:
            if dst.exists():
                shutil.rmtree(dst)
            shutil.copytree(sdir, dst)
            actions[rel] = "written"

    ledger_path = root / "tools" / "evolution" / "ledger.jsonl"
    if not ledger_path.exists() or force:
        ledger_path.parent.mkdir(parents=True, exist_ok=True)
        seed = {
            "id": "EVO-001",
            "defect_class": "architecture-cycle-and-bloat",
            "level": "E3",
            "gate_paths": [".ai-devkit.yml"],
            "summary": "Initial shrink-only baseline guardrails (file size, Python cycles, undefined symbols, anti-cheat).",
        }
        ledger_path.write_text(json.dumps(seed, ensure_ascii=False) + "\n", encoding="utf-8")
        actions["tools/evolution/ledger.jsonl"] = "written"
    else:
        actions["tools/evolution/ledger.jsonl"] = "skipped"

    actions[".gitignore"] = _ensure_gitignore(root)

    if eff_with_loader:
        loader_src = render_devkit_loader_template()
        actions["tools/ci/_devkit_loader.py"] = _write_if_needed(
            root / "tools" / "ci" / "_devkit_loader.py",
            loader_src,
            force=force,
        )

    cfg = load_config(root)
    gate_init = run_gates(cfg, write_baselines=True)
    actions["baselines"] = f"initialized ({gate_init['total']} gates)"
    return {
        "ok": True,
        "repo_root": str(root),
        "project_name": name,
        "forge": eff_forge,
        "profile": eff_profile,
        "stacks": eff_stacks,
        "l3": eff_l3,
        "actions": actions,
    }
