"""Unified CLI entrypoint (`ai-devkit` / `python -m ai_devkit`)."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys

from . import __version__
from .blueprint import BLUEPRINTS, run_blueprint
from .ci.cli_subcommands import register_ci_subcommands
from .config import load_config
from .deps_audit import audit_repository_dependencies, render_deps_audit_markdown
from .dev_cli_subcommands import register_dev_subcommands
from .release_train import (
    check_release_train,
    check_v3_migration,
    render_release_check_markdown,
    render_v3_migration_markdown,
)
from .orchestration.cli_subcommands import register_orchestration_subcommands
from .gates.engine import format_gate_output, run_gates
from .loader_guard import DevKitLoaderPolicyError, assert_no_ci_dev_version_bypass
from .multica import (
    classify_execution_mode,
    find_sandbox_agent_id,
    format_agent_ready_description,
    install_wip_git_hooks,
    multica_request,
    resolve_multica_project_id,
    sync_all_worktrees,
    upsert_branch_wip,
    verify_repo_project_identity,
)
from .onboard import (
    check_profile_readiness,
    check_repo_ssot,
    check_toolchain,
    fetch_team_registry_skills,
    format_mcp_client_guide,
    probe_endpoint,
    sync_agent_profiles_to_multica,
    sync_autopilots_to_multica,
    sync_client_skills,
    sync_local_mcp_clients,
    sync_projects_to_multica,
    sync_skills_to_multica,
)
from .scaffold import init_repository


def _load(args: argparse.Namespace):
    root = Path(args.repo).resolve() if getattr(args, "repo", "") else None
    return load_config(root)


def _cmd_init(args: argparse.Namespace) -> int:
    tags = [t.strip() for t in args.runner_tags.split(",") if t.strip()] if args.runner_tags else None
    raw_stacks = [s.strip() for item in (args.stack or []) for s in str(item).split(",") if s.strip()]
    res = init_repository(
        Path(args.path),
        project_name=args.name,
        project_slug=args.slug,
        default_branch=args.default_branch,
        work_item_prefix=args.prefix,
        forge=args.forge,
        gitlab_host=args.gitlab_host,
        gitlab_scheme=args.gitlab_scheme,
        gitlab_project_id=args.gitlab_project_id,
        github_repo=args.github_repo,
        github_runner=args.github_runner,
        multica_url=args.multica_url,
        multica_workspace_id=args.multica_workspace_id,
        metamcp_url=args.metamcp_url,
        ci_python_image=args.ci_image,
        runner_tags=tags,
        with_ci=not args.no_ci,
        with_loader=args.with_loader,
        with_kb_sync=args.with_kb_sync,
        l3=args.l3,
        profile=args.profile,
        stacks=raw_stacks or None,
        force=args.force,
    )
    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0


def _cmd_gates(args: argparse.Namespace) -> int:
    cfg = _load(args)
    report = run_gates(cfg, only=args.only or None, write_baselines=args.write_baselines, workers=args.workers)
    print(format_gate_output(report, fmt=args.format))
    return 0 if report["ok"] else 1


def _cmd_onboard(args: argparse.Namespace) -> int:
    cfg = _load(args)
    results = check_toolchain() + check_repo_ssot(cfg)
    if args.target_level:
        results += check_profile_readiness(cfg, args.target_level)
    if args.check_infra:
        if cfg.gitlab_api_url:
            results.append(probe_endpoint("gitlab_api", cfg.gitlab_api_url))
        if cfg.multica_url:
            results.append(probe_endpoint("multica", cfg.multica_url))
        if cfg.metamcp_url:
            results.append(probe_endpoint("metamcp", cfg.metamcp_url))
        if cfg.langfuse_url:
            results.append(probe_endpoint("langfuse", cfg.langfuse_url))
    if not args.skip_gates:
        g = run_gates(cfg)
        results.append(
            {
                "check": "mechanical_gates",
                "status": "PASS" if g["ok"] else "FAIL",
                "detail": f"{g['total'] - g['failed']}/{g['total']} gates green",
            }
        )
    failures = [r for r in results if r["status"] == "FAIL"]
    if args.json:
        print(json.dumps({"ok": not failures, "results": results}, indent=2, ensure_ascii=False))
    else:
        for r in results:
            print(f"[{r['status']}] {r['check']}: {r['detail']}")
        print(f"[ai-devkit onboard] {'PASS' if not failures else f'FAIL ({len(failures)} failed)'}")
    return 1 if failures else 0


def _cmd_sync(args: argparse.Namespace) -> int:
    cfg = _load(args)
    results: list[dict[str, str]] = []
    extra = []
    if args.with_team_skills:
        extra, reg_res = fetch_team_registry_skills(cfg, registry_url=args.team_registry_url, dry_run=args.dry_run)
        results.append(reg_res)
    results += sync_client_skills(cfg, dry_run=args.dry_run, extra_skill_dirs=extra)
    if args.sync_mcp:
        results += sync_local_mcp_clients(cfg, namespace=args.mcp_namespace, dry_run=args.dry_run)
    sync_ws = bool(args.sync_multica_workspace)
    if args.sync_multica or sync_ws:
        results += sync_skills_to_multica(cfg, dry_run=args.dry_run, extra_skill_dirs=extra)
    if args.sync_multica_agents or sync_ws:
        results += sync_agent_profiles_to_multica(cfg, dry_run=args.dry_run)
    if args.sync_multica_projects or sync_ws:
        results += sync_projects_to_multica(cfg, dry_run=args.dry_run)
    if args.sync_multica_autopilots or sync_ws:
        results += sync_autopilots_to_multica(cfg, dry_run=args.dry_run)
    failures = [r for r in results if r["status"] == "FAIL"]
    for r in results:
        print(f"[{r['status']}] {r['check']}: {r['detail']}")
    guide = format_mcp_client_guide(cfg)
    if guide:
        print("\n" + guide)
    return 1 if failures else 0


def _cmd_dispatch_route(args: argparse.Namespace) -> int:
    cfg = _load(args)
    _, _, tok = cfg.resolve_multica_auth()
    dec = classify_execution_mode(
        cfg,
        title=args.title,
        tier=args.tier,
        scope=args.scope,
        estimated_files=args.files,
        estimated_lines=args.lines,
        background_requested=args.background,
        batch_side_task=args.side_task,
        touches_high_coupling=args.high_coupling,
        multica_configured=bool(tok),
    )
    print(json.dumps(dec, indent=2, ensure_ascii=False))
    return 0


def _cmd_dispatch_create(args: argparse.Namespace) -> int:
    cfg = _load(args)
    url, ws_id, tok = cfg.resolve_multica_auth()
    if not args.dry_run and not args.allow_foreign_repo:
        ok, detail = verify_repo_project_identity(cfg)
        if not ok:
            print(f"[ai-devkit dispatch] {detail}", file=sys.stderr)
            return 3
    desc = format_agent_ready_description(
        cfg,
        scope=args.scope,
        io_contract=args.io,
        assertions=args.assertions,
        tier=args.tier,
        blueprint=args.blueprint,
    )
    payload: dict[str, object] = {"title": args.title, "description": desc, "status": args.status}
    if args.project or getattr(cfg, "multica_projects", None):
        route_paths = list(args.path or ()) or [
            tok for raw in str(args.scope or "").replace(",", " ").split()
            for tok in (raw.strip("`'\";:,()[]"),) if tok
        ]
        pid = resolve_multica_project_id(
            cfg, labels=args.label or (), paths=route_paths,
            projects=() if args.dry_run else None, project_name=args.project,
        )
        if pid:
            payload["project_id"] = pid
    if args.dry_run:
        print(json.dumps({"dry_run": True, "multica_url": url, "workspace_id": ws_id, "payload": payload}, indent=2, ensure_ascii=False))
        return 0
    if not (url and ws_id and tok):
        print("[ai-devkit dispatch] MULTICA_URL / MULTICA_WORKSPACE_ID / MULTICA_TOKEN not configured.", file=sys.stderr)
        return 2
    if args.assign_sandbox:
        agent_id = find_sandbox_agent_id(url, tok, ws_id, args.agent_name or cfg.multica_sandbox_agent)
        if agent_id:
            payload["assignee_type"] = "agent"
            payload["assignee_id"] = agent_id
    created = multica_request(url, tok, ws_id, "POST", "/api/issues", payload)
    ident = created.get("identifier") or f"{cfg.work_item_prefix}-{created.get('number', '?')}"
    print(json.dumps({"ok": True, "identifier": ident, "id": created.get("id"), "status": created.get("status")}, indent=2, ensure_ascii=False))
    return 0


def _cmd_wip_sync(args: argparse.Namespace) -> int:
    cfg = _load(args)
    if args.current:
        proc = subprocess.run(["git", "-C", str(cfg.repo_root), "rev-parse", "--abbrev-ref", "HEAD"], capture_output=True, text=True)
        branch = proc.stdout.strip()
        res = upsert_branch_wip(cfg, branch=branch, wt_path=cfg.repo_root, dry_run=args.dry_run)
        if not args.quiet:
            print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0 if res.get("ok") or res.get("skipped") or res.get("dry_run") else 1
    results = sync_all_worktrees(cfg, dry_run=args.dry_run, include_clean=args.include_clean)
    if not args.quiet:
        print(json.dumps(results, indent=2, ensure_ascii=False))
    return 0


def _cmd_hooks(args: argparse.Namespace) -> int:
    cfg = _load(args)
    touched = install_wip_git_hooks(cfg.repo_root, uninstall=args.uninstall)
    print(json.dumps({"ok": True, "hooks": touched}, indent=2, ensure_ascii=False))
    return 0


def _cmd_blueprint(args: argparse.Namespace) -> int:
    cfg = _load(args)
    rc, state = run_blueprint(
        cfg,
        blueprint=args.blueprint,
        work_item=args.work_item,
        goal=args.goal,
        author_model=args.author_model,
        agent_cmd=args.agent_cmd,
        extra_verify_cmds=args.verify,
        auto_worktree=args.auto_worktree,
        auto_mr=args.auto_mr,
        draft_mr=not args.ready,
        watch_ci=args.watch_ci,
        resume=args.resume,
    )
    print(json.dumps(state, indent=2, ensure_ascii=False))
    return rc


def _cmd_deps_audit(args: argparse.Namespace) -> int:
    cfg = _load(args)
    report = audit_repository_dependencies(cfg.repo_root)
    print(json.dumps(report, indent=2, ensure_ascii=False) if args.format == "json" else render_deps_audit_markdown(report))
    if (args.fail_on_conflict and not report["ok"]) or (args.fail_on_unpinned and report["summary"]["unpinned"] > 0):
        return 1
    return 0


def _cmd_release_check(args: argparse.Namespace) -> int:
    try:
        dk_root = Path(args.repo).resolve() if args.repo else Path.cwd().resolve()
        if args.repo and not dk_root.is_dir():
            raise ValueError(f"repository directory does not exist: {args.repo}")
        rep = check_release_train(
            args.target_version,
            gitops_paths=args.gitops_path,
            consumer_root=Path(args.consumer_repo) if args.consumer_repo else None,
            devkit_root=dk_root,
        )
    except (OSError, ValueError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}) if args.format == "json" else f"[ai-devkit] ERROR: {exc}", file=sys.stderr if args.format != "json" else sys.stdout)
        return 2
    print(json.dumps(rep, indent=2, ensure_ascii=False) if args.format == "json" else render_release_check_markdown(rep), end="" if args.format != "json" else "\n")
    return 0 if rep["ok"] else 1


def _cmd_migrate(args: argparse.Namespace) -> int:
    if not (args.to_v3 and args.check):
        msg = "migrate currently supports read-only --to-v3 --check"
        print(json.dumps({"ok": False, "error": msg}) if args.format == "json" else f"[ai-devkit] ERROR: {msg}", file=sys.stderr if args.format != "json" else sys.stdout)
        return 2
    try:
        target = Path(args.repo).resolve() if args.repo else Path.cwd().resolve()
        if args.repo and not target.is_dir():
            raise ValueError(f"repository directory does not exist: {args.repo}")
        rep = check_v3_migration(target)
    except (OSError, ValueError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}) if args.format == "json" else f"[ai-devkit] ERROR: {exc}", file=sys.stderr if args.format != "json" else sys.stdout)
        return 2
    print(json.dumps(rep, indent=2, ensure_ascii=False) if args.format == "json" else render_v3_migration_markdown(rep), end="" if args.format != "json" else "\n")
    return 0 if rep["ok"] else 1


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="ai-devkit", description="Team AI Engineering Workflow DevKit CLI")
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    p.add_argument("--repo", default="", help="Target repository path (defaults to current git repo)")
    sub = p.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="Bootstrap a repository with .ai-devkit.yml, AGENTS.md, skills, templates & baselines")
    p_init.add_argument("path", nargs="?", default=".", help="Target repository directory")
    p_init.add_argument("--name", default="")
    p_init.add_argument("--slug", default="", help="Canonical owner/repo slug for isolation guard")
    p_init.add_argument("--default-branch", default="main")
    p_init.add_argument("--prefix", default="TASK", help="Work item prefix, e.g. PROJ")
    p_init.add_argument("--forge", choices=("gitlab", "github", "dual"), default="gitlab")
    p_init.add_argument("--gitlab-host", default="")
    p_init.add_argument("--gitlab-scheme", choices=("https", "http"), default="https")
    p_init.add_argument("--gitlab-project-id", default="")
    p_init.add_argument("--github-repo", default="")
    p_init.add_argument("--github-runner", default="ubuntu-latest")
    p_init.add_argument("--multica-url", default="")
    p_init.add_argument("--multica-workspace-id", default="")
    p_init.add_argument("--metamcp-url", default="")
    p_init.add_argument("--ci-image", default="python:3.12-slim")
    p_init.add_argument("--runner-tags", default="docker,linux")
    p_init.add_argument("--no-ci", action="store_true")
    p_init.add_argument("--with-loader", action="store_true", help="Also scaffold tools/ci/_devkit_loader.py with CI hard-lock")
    p_init.add_argument("--with-kb-sync", action="store_true", help="Scaffold .github/workflows/multica-kb-sync.yml for Multica KB sync & weekly report")
    p_init.add_argument("--l3", action="store_true", help="Alias for --profile l3-full")
    p_init.add_argument("--profile", choices=("", "l2", "l3-lite", "l3-full", "l4-multica"), default="", help="Onboarding profile tier")
    p_init.add_argument("--stack", action="append", default=[], help="Primary language stack(s): python,node,typescript,go,rust,java (repeatable or comma-separated)")
    p_init.add_argument("--force", action="store_true")
    p_init.set_defaults(func=_cmd_init)

    p_gates = sub.add_parser("gates", help="Run mechanical ratchet gates")
    p_gates.add_argument("--format", choices=("human", "agent", "json"), default="human")
    p_gates.add_argument("--only", action="append", default=[], help="Built-in or custom gate name (repeatable)")
    p_gates.add_argument("--workers", type=int, default=None, help="Max concurrent gate workers (1 for serial)")
    p_gates.add_argument("--write-baselines", action="store_true")
    p_gates.set_defaults(func=_cmd_gates)

    p_onb = sub.add_parser("onboard", help="Verify teammate toolchain, SSOT & optional infra readiness")
    p_onb.add_argument("--skip-gates", action="store_true")
    p_onb.add_argument("--check-infra", action="store_true")
    p_onb.add_argument("--target-level", choices=("", "l2", "l3-lite", "l3-full", "l4-multica"), default="", help="Verify incremental readiness for target profile tier")
    p_onb.add_argument("--json", action="store_true")
    p_onb.set_defaults(func=_cmd_onboard)

    p_sync = sub.add_parser("sync", help="Mirror .agents/skills -> .claude/.cursor and sync MetaMCP / Multica")
    p_sync.add_argument("--sync-mcp", action="store_true")
    p_sync.add_argument("--mcp-namespace", default="")
    p_sync.add_argument("--with-team-skills", action="store_true")
    p_sync.add_argument("--team-registry-url", default="")
    p_sync.add_argument("--sync-multica", action="store_true")
    p_sync.add_argument("--sync-multica-agents", action="store_true")
    p_sync.add_argument("--sync-multica-projects", action="store_true")
    p_sync.add_argument("--sync-multica-autopilots", action="store_true")
    p_sync.add_argument("--sync-multica-workspace", action="store_true")
    p_sync.add_argument("--dry-run", action="store_true")
    p_sync.set_defaults(func=_cmd_sync)

    p_disp = sub.add_parser("dispatch", help="Mode A/B router & Multica cloud sandbox card dispatcher")
    dsub = p_disp.add_subparsers(dest="dispatch_cmd", required=True)
    dr = dsub.add_parser("route", help="Classify task into Mode A (local) vs Mode B (Multica sandbox)")
    dr.add_argument("--title", required=True)
    dr.add_argument("--tier", default="Tier-2", choices=("Tier-1", "Tier-2", "Tier-3"))
    dr.add_argument("--scope", default="")
    dr.add_argument("--files", type=int, default=2)
    dr.add_argument("--lines", type=int, default=80)
    dr.add_argument("--background", action="store_true")
    dr.add_argument("--side-task", action="store_true")
    dr.add_argument("--high-coupling", action="store_true")
    dr.set_defaults(func=_cmd_dispatch_route)

    dc = dsub.add_parser("create", help="Create a 3-Minute Agent-Ready Multica card")
    dc.add_argument("--title", required=True)
    dc.add_argument("--tier", default="Tier-2", choices=("Tier-1", "Tier-2", "Tier-3"))
    dc.add_argument("--scope", default="")
    dc.add_argument("--io", default="")
    dc.add_argument("--assert", dest="assertions", action="append", default=[])
    dc.add_argument("--blueprint", default="bugfix", choices=sorted(BLUEPRINTS))
    dc.add_argument("--status", default="todo", choices=("backlog", "todo", "in_progress"))
    dc.add_argument("--assign-sandbox", action="store_true")
    dc.add_argument("--agent-name", default="")
    dc.add_argument("--project", default="", help="Explicit Multica project name override")
    dc.add_argument("--label", action="append", default=[], help="Label used for project routing (repeatable)")
    dc.add_argument("--path", action="append", default=[], help="Path prefix used for project routing (repeatable)")
    dc.add_argument("--allow-foreign-repo", action="store_true")
    dc.add_argument("--dry-run", action="store_true")
    dc.set_defaults(func=_cmd_dispatch_create)

    p_wip = sub.add_parser("wip-sync", help="Mirror active local / T3 Code worktree branches to Multica in_progress")
    p_wip.add_argument("--current", action="store_true", help="Only mirror current worktree branch")
    p_wip.add_argument("--include-clean", action="store_true")
    p_wip.add_argument("--dry-run", action="store_true")
    p_wip.add_argument("--quiet", action="store_true")
    p_wip.set_defaults(func=_cmd_wip_sync)

    p_hooks = sub.add_parser("hooks", help="Install or uninstall Git post-checkout/post-commit Multica WIP hooks")
    p_hooks.add_argument("--uninstall", action="store_true")
    p_hooks.set_defaults(func=_cmd_hooks)

    p_bp = sub.add_parser("blueprint", help="Run deterministic Blueprint pipeline with handoff & PoW")
    p_bp.add_argument("blueprint", choices=sorted(BLUEPRINTS))
    p_bp.add_argument("--work-item", required=True)
    p_bp.add_argument("--goal", default="")
    p_bp.add_argument("--author-model", default="claude")
    p_bp.add_argument("--agent-cmd", default="")
    p_bp.add_argument("--verify", action="append", default=[])
    p_bp.add_argument("--auto-worktree", action="store_true")
    p_bp.add_argument("--auto-mr", action="store_true")
    p_bp.add_argument("--ready", action="store_true")
    p_bp.add_argument("--watch-ci", action="store_true")
    p_bp.add_argument("--resume", action="store_true")
    p_bp.set_defaults(func=_cmd_blueprint)

    p_da = sub.add_parser("deps-audit", help="Read-only multi-stack dependency version drift & unpinned audit")
    p_da.add_argument("--format", choices=("json", "md"), default="md")
    p_da.add_argument("--fail-on-conflict", action="store_true")
    p_da.add_argument("--fail-on-unpinned", action="store_true")
    p_da.set_defaults(func=_cmd_deps_audit)

    p_rc = sub.add_parser("release-check", help="Read-only three-repo release train monotonicity check")
    p_rc.add_argument("--target-version", default="")
    p_rc.add_argument("--gitops-path", action="append", default=[])
    p_rc.add_argument("--consumer-repo", default="")
    p_rc.add_argument("--format", choices=("json", "md"), default="md")
    p_rc.set_defaults(func=_cmd_release_check)

    p_mig = sub.add_parser("migrate", help="Read-only migration pre-flight check (--to-v3 --check)")
    p_mig.add_argument("--to-v3", action="store_true")
    p_mig.add_argument("--check", action="store_true")
    p_mig.add_argument("--format", choices=("json", "md"), default="md")
    p_mig.set_defaults(func=_cmd_migrate)

    register_dev_subcommands(sub, _load)
    register_ci_subcommands(sub, _load)
    register_orchestration_subcommands(sub, _load)

    return p


def main(argv: list[str] | None = None) -> int:
    try:
        assert_no_ci_dev_version_bypass()
    except DevKitLoaderPolicyError as exc:
        print(f"[ai-devkit] ERROR: {exc}", file=sys.stderr)
        return 2
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    passthrough: list[str] = []
    if "--" in raw_argv:
        sep_idx = raw_argv.index("--")
        if "parallel-pytest" in raw_argv[:sep_idx]:
            passthrough = raw_argv[sep_idx + 1 :]
            raw_argv = raw_argv[:sep_idx]
    parser = build_parser()
    args = parser.parse_args(raw_argv)
    args.passthrough_args = passthrough
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
