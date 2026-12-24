"""Developer CLI subcommands: `ai-devkit radar`, `ai-devkit github`, and `ai-devkit kb-sync`."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any, Callable

from . import evolution, github_ops, multica_kb, radar, radar_cache, rsi_advisor, worktree_gc
from .forge.github import GitHubClient
from .forge.github_app import (
    APP_PERMISSION_SCOPES,
    build_app_manifest_guide,
    build_reviewer_app_manifest_guide,
    handle_git_credential_helper,
    mint_installation_token,
    resolve_github_app_credentials,
)


def register_dev_subcommands(
    sub: argparse._SubParsersAction[argparse.ArgumentParser],
    load_cfg_fn: Callable[[argparse.Namespace], Any],
) -> None:
    def _cmd_radar_status(args: argparse.Namespace) -> int:
        cfg = load_cfg_fn(args)
        forge, open_mrs, merged = radar.fetch_open_and_merged(cfg, forge=args.forge)
        wts = radar.inspect_local_worktrees(cfg.repo_root, cfg.default_branch)
        sections = radar.classify_radar_sections(open_mrs, merged, wts, default_branch=cfg.default_branch)
        if args.json:
            print(json.dumps({"forge": forge, **sections}, indent=2, ensure_ascii=False))
        else:
            print(radar.render_radar_report(forge, sections))
        return 0

    def _cmd_radar_enqueue(args: argparse.Namespace) -> int:
        cfg = load_cfg_fn(args)
        res = radar.batch_enqueue(cfg, args.numbers, forge=args.forge, approve_tier3=args.approve_tier3)
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0

    def _cmd_radar_rebase(args: argparse.Namespace) -> int:
        cfg = load_cfg_fn(args)
        print(json.dumps(radar_cache.rebase_change_request(cfg, args.number, forge=args.forge), indent=2, ensure_ascii=False))
        return 0

    def _cmd_radar_overlaps(args: argparse.Namespace) -> int:
        cfg = load_cfg_fn(args)
        wts = radar.inspect_local_worktrees(cfg.repo_root, cfg.default_branch)
        sources = [
            {"label": f"wt:{wt['branch']}", "files": wt["changed_files"]}
            for wt in wts
            if wt["changed_files"] and wt["branch"] not in (cfg.default_branch, "main", "master", "HEAD")
        ]
        print(json.dumps(radar.detect_file_overlaps(sources), indent=2, ensure_ascii=False))
        return 0

    def _cmd_radar_gc(args: argparse.Namespace) -> int:
        cfg = load_cfg_fn(args)
        _, open_mrs, merged = radar.fetch_open_and_merged(cfg, forge=args.forge)
        wts = radar.inspect_local_worktrees(cfg.repo_root, cfg.default_branch)
        sections = radar.classify_radar_sections(open_mrs, merged, wts, default_branch=cfg.default_branch)
        print(json.dumps(radar.gc_merged_worktrees(cfg, sections, apply=args.apply), indent=2, ensure_ascii=False))
        return 0

    def _cmd_worktree_gc(args: argparse.Namespace) -> int:
        cfg = load_cfg_fn(args)
        res = worktree_gc.run_worktree_gc(
            cfg,
            apply=(args.apply and not args.dry_run),
            forge=args.forge,
            offline=args.offline,
            fetch=args.fetch,
            delete_branches=args.delete_branches,
        )
        print(json.dumps(res, indent=2, ensure_ascii=False) if args.json else worktree_gc.render_worktree_gc_report(res))
        return 0 if res.get("ok") else 1

    def _add_worktree_gc_args(parser: argparse.ArgumentParser) -> None:
        parser.add_argument("--dry-run", action="store_true", help="Preview removable worktrees without deleting (default)")
        parser.add_argument("--apply", action="store_true", help="Remove clean merged/remote-gone worktrees and prune")
        parser.add_argument("--forge", choices=("auto", "gitlab", "github", "none"), default="auto")
        parser.add_argument("--offline", action="store_true", help="Skip forge OPEN PR lookup (git ancestry / [gone] only)")
        parser.add_argument("--fetch", action="store_true", help="Run `git fetch --prune origin` before inspecting")
        parser.add_argument("--delete-branches", action="store_true", help="Delete local branch after removing its worktree")
        parser.add_argument("--json", action="store_true")
        parser.set_defaults(func=_cmd_worktree_gc)

    def _cmd_radar_banner(args: argparse.Namespace) -> int:
        cfg = load_cfg_fn(args)
        if args.refresh:
            snap = radar_cache.refresh_cache(cfg, forge=args.forge)
            print(radar_cache.format_red_alert_banner(snap))
            return 0
        banner = radar_cache.read_fast_banner(cfg.repo_root)
        if banner:
            print(banner)
        return 0

    def _cmd_gh_bootstrap(args: argparse.Namespace) -> int:
        cfg = load_cfg_fn(args)
        api, repo, tok = cfg.resolve_github_auth()
        gh = GitHubClient(args.repo_slug or repo, tok, api_url=api)
        dry_run = not args.apply or args.dry_run
        out: dict[str, Any] = {
            "repo": gh.repo,
            "dry_run": dry_run,
            "labels": github_ops.sync_labels(gh, github_ops.load_label_specs(cfg), dry_run=dry_run),
        }
        if args.configure_repo:
            out["repo_settings"] = github_ops.configure_repo_defaults(gh, dry_run=dry_run)
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return 0

    def _cmd_gh_runner(args: argparse.Namespace) -> int:
        cfg = load_cfg_fn(args)
        api, repo, tok = cfg.resolve_github_auth()
        target_repo = args.repo_slug or repo
        gh = GitHubClient(target_repo, tok, api_url=api)
        if args.set_runner:
            print(json.dumps(github_ops.set_runner_variable(target_repo, args.set_runner), indent=2, ensure_ascii=False))
            return 0
        if args.print_install:
            os_tag, arch_tag = github_ops.detect_runner_platform(args.os_override, args.arch_override)
            token_ph = "<REG_TOKEN>"
            if args.fetch_token:
                data = gh.req("POST", f"repos/{target_repo}/actions/runners/registration-token", {})
                token_ph = str((data or {}).get("token") or token_ph)
            print(github_ops.render_install_guide(target_repo, os_tag, arch_tag, token_placeholder=token_ph))
            return 0
        print(json.dumps(github_ops.fetch_runner_status(gh, default_runner=cfg.github_runner), indent=2, ensure_ascii=False))
        return 0

    def _cmd_gh_mint_token(args: argparse.Namespace) -> int:
        cfg = load_cfg_fn(args)
        api, repo = cfg._github_target()
        target_repo = args.repo_slug or repo
        app_id, inst_id, pem, env_scope = resolve_github_app_credentials(cfg.env_prefix)
        if not (app_id and inst_id and pem):
            print("[ai-devkit] ERROR: GitHub App credentials not configured", file=sys.stderr)
            return 2
        res = mint_installation_token(
            app_id, inst_id, pem, api_url=api, scope=args.scope or env_scope,
            repositories=[target_repo] if target_repo else None, force_refresh=args.force_refresh,
        )
        print(json.dumps({"ok": True, "repo": target_repo, **{k: v for k, v in res.items() if k != "token"}}, indent=2, ensure_ascii=False) if args.json else res["token"])
        return 0

    def _cmd_gh_git_credential(args: argparse.Namespace) -> int:
        cfg = load_cfg_fn(args)
        out = handle_git_credential_helper(
            args.action,
            sys.stdin.read(),
            mint_fn=lambda: cfg.resolve_github_auth(scope=args.scope)[2],
        )
        if out:
            sys.stdout.write(out)
        return 0

    def _cmd_gh_app_manifest(args: argparse.Namespace) -> int:
        print(json.dumps(build_app_manifest_guide(args.name), indent=2, ensure_ascii=False))
        return 0

    def _cmd_gh_reviewer_app_manifest(args: argparse.Namespace) -> int:
        print(json.dumps(build_reviewer_app_manifest_guide(args.name), indent=2, ensure_ascii=False))
        return 0

    def _cmd_kb_sync(args: argparse.Namespace) -> int:
        cfg = load_cfg_fn(args)
        print(json.dumps(multica_kb.sync_git_docs_to_multica(cfg, dry_run=args.dry_run), indent=2, ensure_ascii=False))
        return 0

    def _cmd_kb_publish(args: argparse.Namespace) -> int:
        cfg = load_cfg_fn(args)
        body = Path(args.file).read_text(encoding="utf-8")
        res = multica_kb.publish_report_to_multica(
            cfg, title=args.title, markdown_body=body, folder_id=args.folder_id, dry_run=args.dry_run
        )
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0

    def _cmd_evolution_record(args: argparse.Namespace) -> int:
        cfg = load_cfg_fn(args)
        try:
            res = evolution.record_evolution_entry(
                cfg,
                defect_class=args.defect_class,
                summary=args.summary,
                level=args.level,
                gate_paths=args.gate_path,
                rule_text=args.rule,
                source=args.source,
                pr_ref=args.pr,
                work_item=args.work_item,
                author_model=args.author_model,
                reviewer=args.reviewer,
                entry_id=args.entry_id,
                dedup_by=args.dedup_by,
                sync_agents=not args.no_sync_agents,
                allow_missing_paths=args.allow_missing_paths,
                dry_run=args.dry_run,
            )
        except ValueError as exc:
            res = {"ok": False, "error": str(exc)}
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0 if res.get("ok") else 1

    def _cmd_evolution_list(args: argparse.Namespace) -> int:
        cfg = load_cfg_fn(args)
        print(json.dumps(evolution.list_evolution_entries(cfg), indent=2, ensure_ascii=False))
        return 0

    def _cmd_evolution_advise(args: argparse.Namespace) -> int:
        try:
            cfg = load_cfg_fn(args)
            cur = rsi_advisor.load_northstar_snapshot(Path(args.current)) if args.current else None
            prev = rsi_advisor.load_northstar_snapshot(Path(args.previous)) if args.previous else None
            ledger_p = Path(args.ledger) if args.ledger else None
            if ledger_p is not None and not ledger_p.is_file():
                raise ValueError(f"Ledger file not found: {ledger_p}")
            report = rsi_advisor.build_rsi_advisory(
                cfg, current_snapshot=cur, previous_snapshot=prev,
                ledger_path=ledger_p, min_count=args.min_count, top_n=args.top_n,
            )
            out = json.dumps(report, indent=2, ensure_ascii=False, allow_nan=False) if args.format == "json" else rsi_advisor.render_rsi_advisory_markdown(report)
        except (OSError, ValueError, TypeError) as exc:
            if args.format == "json":
                print(json.dumps({"ok": False, "error": str(exc)}, indent=2, ensure_ascii=False))
            else:
                print(f"[ai-devkit] ERROR: {exc}", file=sys.stderr)
            return 2
        print(out, end="" if out.endswith("\n") else "\n")
        return 0

    p_rad = sub.add_parser("radar", help="Local Flight Radar across PRs/MRs and linked worktrees")
    rsub = p_rad.add_subparsers(dest="radar_cmd", required=True)
    rs = rsub.add_parser("status", help="Show 4-section PR/MR & worktree status")
    rs.add_argument("--forge", choices=("auto", "gitlab", "github"), default="auto")
    rs.add_argument("--json", action="store_true")
    rs.set_defaults(func=_cmd_radar_status)
    re_ = rsub.add_parser("enqueue", help="Batch thumbs-up (+ optional tier3:approved) to enqueue PRs/MRs")
    re_.add_argument("numbers", nargs="+")
    re_.add_argument("--forge", choices=("auto", "gitlab", "github"), default="auto")
    re_.add_argument("--approve-tier3", action="store_true")
    re_.set_defaults(func=_cmd_radar_enqueue)
    rr = rsub.add_parser("rebase", help="Trigger server-side rebase / update-branch")
    rr.add_argument("number")
    rr.add_argument("--forge", choices=("auto", "gitlab", "github"), default="auto")
    rr.set_defaults(func=_cmd_radar_rebase)
    ro = rsub.add_parser("overlaps", help="Detect colliding modified files across local worktrees")
    ro.set_defaults(func=_cmd_radar_overlaps)
    rgc = rsub.add_parser("gc", help="Safely remove merged & clean zombie worktrees")
    rgc.add_argument("--forge", choices=("auto", "gitlab", "github"), default="auto")
    rgc.add_argument("--apply", action="store_true")
    rgc.set_defaults(func=_cmd_radar_gc)
    rgcw = rsub.add_parser("gc-worktrees", help="Safely clean merged/remote-gone worktrees & prune (dry-run default)")
    _add_worktree_gc_args(rgcw)
    p_wgc = sub.add_parser("worktree-gc", help="Safely clean merged/remote-gone worktrees & prune (dry-run default)")
    _add_worktree_gc_args(p_wgc)
    rb = rsub.add_parser("banner", help="Print <5ms cached alert banner (or refresh cache)")
    rb.add_argument("--forge", choices=("auto", "gitlab", "github"), default="auto")
    rb.add_argument("--refresh", action="store_true")
    rb.set_defaults(func=_cmd_radar_banner)

    p_gh = sub.add_parser("github", help="GitHub labels, safe repo defaults & Actions runner utilities")
    gsub = p_gh.add_subparsers(dest="gh_cmd", required=True)
    gb = gsub.add_parser("bootstrap", help="Sync declarative .github/labels.yml & optional repo settings")
    gb.add_argument("--repo-slug", default="")
    gb.add_argument("--apply", action="store_true")
    gb.add_argument("--dry-run", action="store_true")
    gb.add_argument("--configure-repo", action="store_true")
    gb.set_defaults(func=_cmd_gh_bootstrap)
    gr = gsub.add_parser("runner-setup", help="Inspect, print install commands, or switch AI_DEVKIT_CI_RUNNER")
    gr.add_argument("--repo-slug", default="")
    gr.add_argument("--status", action="store_true")
    gr.add_argument("--print-install", action="store_true")
    gr.add_argument("--fetch-token", action="store_true")
    gr.add_argument("--os", dest="os_override", default="")
    gr.add_argument("--arch", dest="arch_override", default="")
    gr.add_argument("--set-runner", default="")
    gr.set_defaults(func=_cmd_gh_runner)
    gm = gsub.add_parser("mint-token", help="Mint downscoped short-lived GitHub App installation token")
    gm.add_argument("--scope", choices=sorted(APP_PERMISSION_SCOPES), default="full")
    gm.add_argument("--repo-slug", default="")
    gm.add_argument("--force-refresh", action="store_true")
    gm.add_argument("--json", action="store_true")
    gm.set_defaults(func=_cmd_gh_mint_token)
    gc_ = gsub.add_parser("git-credential", help="Git credential helper backed by GitHub App tokens")
    gc_.add_argument("action", nargs="?", choices=("get", "store", "erase"), default="get")
    gc_.add_argument("--scope", choices=sorted(APP_PERMISSION_SCOPES), default="bot")
    gc_.add_argument("--repo-slug", default="")
    gc_.set_defaults(func=_cmd_gh_git_credential)
    gam = gsub.add_parser("app-manifest", help="Print least-privilege GitHub App manifest creation guide")
    gam.add_argument("--name", default="ai-devkit-devops-app")
    gam.set_defaults(func=_cmd_gh_app_manifest)
    gram = gsub.add_parser("reviewer-app-manifest", help="Print least-privilege independent Reviewer Bot App manifest guide")
    gram.add_argument("--name", default="ai-devkit-reviewer-app")
    gram.set_defaults(func=_cmd_gh_reviewer_app_manifest)

    p_kb = sub.add_parser("kb-sync", help="One-way Git -> Multica Knowledge Base mirror & report publisher")
    ksub = p_kb.add_subparsers(dest="kb_cmd", required=True)
    ks = ksub.add_parser("sync-git", help="Sync configured multica.kb_mirrors docs one-way")
    ks.add_argument("--dry-run", action="store_true")
    ks.set_defaults(func=_cmd_kb_sync)
    kp = ksub.add_parser("publish-report", help="Publish a Markdown report doc into Multica")
    kp.add_argument("--title", required=True)
    kp.add_argument("--file", required=True)
    kp.add_argument("--folder-id", default="")
    kp.add_argument("--dry-run", action="store_true")
    kp.set_defaults(func=_cmd_kb_publish)

    p_evo = sub.add_parser("evolution", help="Evolution ledger (`ledger.jsonl`) & AGENTS.md contract automation")
    esub = p_evo.add_subparsers(dest="evolution_cmd", required=True)
    er = esub.add_parser("record", help="Deduplicate and append a review-intercepted defect into ledger.jsonl")
    er.add_argument("--defect-class", required=True)
    er.add_argument("--summary", required=True)
    er.add_argument("--level", choices=evolution.VALID_ENFORCEMENT_LEVELS, default="E2")
    er.add_argument("--gate-path", action="append", default=[])
    er.add_argument("--rule", default="")
    er.add_argument("--source", default="review-intercept")
    er.add_argument("--pr", default="")
    er.add_argument("--work-item", default="")
    er.add_argument("--author-model", default="")
    er.add_argument("--reviewer", default="")
    er.add_argument("--id", dest="entry_id", default="")
    er.add_argument("--dedup-by", choices=("defect", "class"), default="defect")
    er.add_argument("--no-sync-agents", action="store_true")
    er.add_argument("--allow-missing-paths", action="store_true")
    er.add_argument("--dry-run", action="store_true")
    er.set_defaults(func=_cmd_evolution_record)
    el = esub.add_parser("list", help="List entries stored in tools/evolution/ledger.jsonl")
    el.set_defaults(func=_cmd_evolution_list)
    ea = esub.add_parser("advise", help="Read-only RSI period delta & recurring defect proposal generator")
    ea.add_argument("--current", default="", help="Current-period Northstar snapshot JSON path")
    ea.add_argument("--previous", default="", help="Previous-period Northstar snapshot JSON path")
    ea.add_argument("--ledger", default="", help="Override ledger.jsonl path")
    ea.add_argument("--min-count", type=int, default=2, help="Minimum defect occurrences to propose changes")
    ea.add_argument("--top-n", type=int, default=5, help="Maximum top defect classes to report")
    ea.add_argument("--format", choices=("md", "json"), default="md")
    ea.set_defaults(func=_cmd_evolution_advise)
