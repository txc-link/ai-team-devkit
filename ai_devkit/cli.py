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
from .ci import autofix, entropy_gc, merge_queue, mr_review, multica_notify, northstar
from .config import load_config
from .gates.engine import GATE_REGISTRY, format_gate_output, run_gates
from .multica import (
    classify_execution_mode,
    find_sandbox_agent_id,
    format_agent_ready_description,
    install_wip_git_hooks,
    multica_request,
    sync_all_worktrees,
    upsert_branch_wip,
    verify_repo_project_identity,
)
from .onboard import (
    check_repo_ssot,
    check_toolchain,
    fetch_team_registry_skills,
    format_mcp_client_guide,
    probe_endpoint,
    sync_client_skills,
    sync_local_mcp_clients,
    sync_skills_to_multica,
)
from .scaffold import init_repository


def _load(args: argparse.Namespace):
    root = Path(args.repo).resolve() if getattr(args, "repo", "") else None
    return load_config(root)


def _cmd_init(args: argparse.Namespace) -> int:
    tags = [t.strip() for t in args.runner_tags.split(",") if t.strip()] if args.runner_tags else None
    res = init_repository(
        Path(args.path),
        project_name=args.name,
        project_slug=args.slug,
        default_branch=args.default_branch,
        work_item_prefix=args.prefix,
        forge=args.forge,
        gitlab_host=args.gitlab_host,
        gitlab_project_id=args.gitlab_project_id,
        github_repo=args.github_repo,
        github_runner=args.github_runner,
        multica_url=args.multica_url,
        multica_workspace_id=args.multica_workspace_id,
        metamcp_url=args.metamcp_url,
        ci_python_image=args.ci_image,
        runner_tags=tags,
        with_ci=not args.no_ci,
        force=args.force,
    )
    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0


def _cmd_gates(args: argparse.Namespace) -> int:
    cfg = _load(args)
    report = run_gates(cfg, only=args.only or None, write_baselines=args.write_baselines)
    print(format_gate_output(report, fmt=args.format))
    return 0 if report["ok"] else 1


def _cmd_onboard(args: argparse.Namespace) -> int:
    cfg = _load(args)
    results = check_toolchain() + check_repo_ssot(cfg)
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
    if args.sync_multica:
        results += sync_skills_to_multica(cfg, dry_run=args.dry_run, extra_skill_dirs=extra)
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


def _cmd_ci_mr_review(args: argparse.Namespace) -> int:
    cfg = _load(args)
    mr_iid = args.mr_iid or (int(os.environ["CI_MERGE_REQUEST_IID"]) if os.environ.get("CI_MERGE_REQUEST_IID", "").isdigit() else None)
    md, meta = mr_review.run_mr_review(cfg, base_ref=args.base_ref, mr_iid=mr_iid, post_comment=args.post)
    if args.out:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(md, encoding="utf-8")
    else:
        print(md)
    if args.json_meta:
        print(json.dumps(meta, indent=2, ensure_ascii=False), file=sys.stderr)
    return 0


def _cmd_ci_multica_notify(args: argparse.Namespace) -> int:
    cfg = _load(args)
    mr_iid = args.mr_iid or (int(os.environ["CI_MERGE_REQUEST_IID"]) if os.environ.get("CI_MERGE_REQUEST_IID", "").isdigit() else None)
    title = args.mr_title or os.environ.get("CI_MERGE_REQUEST_TITLE", "")
    is_draft = args.draft or title.lower().startswith(("draft:", "wip:"))
    src_branch = args.source_branch or os.environ.get("CI_MERGE_REQUEST_SOURCE_BRANCH_NAME") or os.environ.get("CI_COMMIT_BRANCH", "")
    tgt_branch = args.target_branch or os.environ.get("CI_MERGE_REQUEST_TARGET_BRANCH_NAME") or cfg.default_branch
    is_default = args.default_merge or (not mr_iid and src_branch == cfg.default_branch)
    res = multica_notify.sync_ci_event_to_multica(
        cfg,
        mr_iid=mr_iid,
        mr_title=title,
        mr_url=args.mr_url or os.environ.get("CI_MERGE_REQUEST_URL", ""),
        source_branch=src_branch,
        target_branch=tgt_branch,
        commit_message=args.commit_message or os.environ.get("CI_COMMIT_MESSAGE", ""),
        pipeline_url=args.pipeline_url or os.environ.get("CI_PIPELINE_URL", ""),
        pipeline_status=args.pipeline_status,
        is_draft=is_draft,
        is_default_branch_merge=is_default,
        dry_run=args.dry_run,
    )
    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0


def _cmd_ci_merge_queue(args: argparse.Namespace) -> int:
    cfg = _load(args)
    if args.watch:
        merge_queue.watch_merge_queue(
            cfg,
            poll_seconds=args.poll_seconds,
            auto_tier1=args.auto_tier1,
            accept_upvotes=not args.no_upvotes,
            dry_run=args.dry_run,
        )
        return 0
    actions = merge_queue.run_merge_queue_once(
        cfg,
        auto_tier1=args.auto_tier1,
        accept_upvotes=not args.no_upvotes,
        dry_run=args.dry_run,
    )
    print(json.dumps(actions, indent=2, ensure_ascii=False))
    return 0


def _cmd_ci_autofix(args: argparse.Namespace) -> int:
    cfg = _load(args)
    return autofix.generate_patch(cfg, patch_out=Path(args.patch_out), report_out=Path(args.report_out))


def _cmd_ci_entropy_gc(args: argparse.Namespace) -> int:
    cfg = _load(args)
    plan = entropy_gc.plan_next_gc_item(cfg)
    print(json.dumps(plan, indent=2, ensure_ascii=False))
    return 0


def _cmd_ci_northstar(args: argparse.Namespace) -> int:
    cfg = _load(args)
    digest = northstar.build_weekly_digest(cfg, days=args.days)
    if args.json:
        print(json.dumps(digest, indent=2, ensure_ascii=False))
    else:
        print(northstar.render_weekly_markdown(digest))
    return 0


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
    p_init.add_argument("--gitlab-project-id", default="")
    p_init.add_argument("--github-repo", default="")
    p_init.add_argument("--github-runner", default="ubuntu-latest")
    p_init.add_argument("--multica-url", default="")
    p_init.add_argument("--multica-workspace-id", default="")
    p_init.add_argument("--metamcp-url", default="")
    p_init.add_argument("--ci-image", default="python:3.12-slim")
    p_init.add_argument("--runner-tags", default="docker,linux")
    p_init.add_argument("--no-ci", action="store_true")
    p_init.add_argument("--force", action="store_true")
    p_init.set_defaults(func=_cmd_init)

    p_gates = sub.add_parser("gates", help="Run mechanical ratchet gates")
    p_gates.add_argument("--format", choices=("human", "agent", "json"), default="human")
    p_gates.add_argument("--only", action="append", choices=sorted(GATE_REGISTRY), default=[])
    p_gates.add_argument("--write-baselines", action="store_true")
    p_gates.set_defaults(func=_cmd_gates)

    p_onb = sub.add_parser("onboard", help="Verify teammate toolchain, SSOT & optional infra readiness")
    p_onb.add_argument("--skip-gates", action="store_true")
    p_onb.add_argument("--check-infra", action="store_true")
    p_onb.add_argument("--json", action="store_true")
    p_onb.set_defaults(func=_cmd_onboard)

    p_sync = sub.add_parser("sync", help="Mirror .agents/skills -> .claude/.cursor and sync MetaMCP / Multica")
    p_sync.add_argument("--sync-mcp", action="store_true")
    p_sync.add_argument("--mcp-namespace", default="")
    p_sync.add_argument("--with-team-skills", action="store_true")
    p_sync.add_argument("--team-registry-url", default="")
    p_sync.add_argument("--sync-multica", action="store_true")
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

    p_ci = sub.add_parser("ci", help="GitLab CI & continuous engineering automation subcommands")
    csub = p_ci.add_subparsers(dest="ci_cmd", required=True)

    cmr = csub.add_parser("mr-review", help="Run heterogeneous cross-model P1-only MR review cockpit")
    cmr.add_argument("--base-ref", default="")
    cmr.add_argument("--mr-iid", type=int, default=None)
    cmr.add_argument("--post", action="store_true")
    cmr.add_argument("--out", default="")
    cmr.add_argument("--json-meta", action="store_true")
    cmr.set_defaults(func=_cmd_ci_mr_review)

    cmn = csub.add_parser("multica-notify", help="Sync GitLab CI/MR status to Multica board")
    cmn.add_argument("--mr-iid", type=int, default=None)
    cmn.add_argument("--mr-title", default="")
    cmn.add_argument("--mr-url", default="")
    cmn.add_argument("--source-branch", default="")
    cmn.add_argument("--target-branch", default="")
    cmn.add_argument("--commit-message", default="")
    cmn.add_argument("--pipeline-url", default="")
    cmn.add_argument("--pipeline-status", default="success")
    cmn.add_argument("--draft", action="store_true")
    cmn.add_argument("--default-merge", action="store_true")
    cmn.add_argument("--dry-run", action="store_true")
    cmn.set_defaults(func=_cmd_ci_multica_notify)

    cmq = csub.add_parser("merge-queue", help="Run tiered serial fast-forward Merge Queue worker")
    cmq.add_argument("--auto-tier1", action="store_true")
    cmq.add_argument("--no-upvotes", action="store_true")
    cmq.add_argument("--watch", action="store_true")
    cmq.add_argument("--poll-seconds", type=int, default=30)
    cmq.add_argument("--dry-run", action="store_true")
    cmq.set_defaults(func=_cmd_ci_merge_queue)

    caf = csub.add_parser("autofix", help="Generate stage-1 zero-write-token CI autofix patch")
    caf.add_argument("--patch-out", default="artifacts/fix.patch")
    caf.add_argument("--report-out", default="artifacts/autofix.json")
    caf.set_defaults(func=_cmd_ci_autofix)

    cgc = csub.add_parser("entropy-gc", help="Plan next atomic single-debt Entropy GC item")
    cgc.set_defaults(func=_cmd_ci_entropy_gc)

    cns = csub.add_parser("northstar", help="Generate 5 North-Star KPI weekly digest")
    cns.add_argument("--days", type=int, default=7)
    cns.add_argument("--json", action="store_true")
    cns.set_defaults(func=_cmd_ci_northstar)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
