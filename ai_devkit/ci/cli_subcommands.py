"""CI subcommand registration and handlers (`ai-devkit ci ...`)."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
from typing import Any, Callable

from ..forge.env import resolve_change_context
from ..forge.github import GitHubClient
from . import (
    autofix,
    conflict_fast_fail,
    dep_cache,
    entropy_gc,
    failure_diagnoser,
    github_merge_queue,
    health_radar,
    merge_queue,
    mr_review,
    multica_notify,
    northstar,
    overlap_notifier,
    radar_daemon,
    rebase_reuse,
    review_fix_dispatch,
)


def register_ci_subcommands(
    sub: argparse._SubParsersAction[argparse.ArgumentParser],
    load_cfg_fn: Callable[[argparse.Namespace], Any],
) -> None:
    def _cmd_mr_review(args: argparse.Namespace) -> int:
        cfg = load_cfg_fn(args)
        mr_iid = args.mr_iid if args.mr_iid is not None else args.pr
        if mr_iid is None:
            raw = os.environ.get("CI_MERGE_REQUEST_IID") or os.environ.get("GITHUB_PR_NUMBER") or ""
            mr_iid = int(raw) if raw.isdigit() else None
        cockpit, meta = mr_review.run_mr_review(
            cfg, base_ref=args.base_ref, mr_iid=mr_iid, post_comment=args.post, forge=args.forge
        )
        if args.out:
            out_path = Path(args.out)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(cockpit, encoding="utf-8")
        print(cockpit)
        if args.json_meta:
            print(json.dumps(meta, indent=2, ensure_ascii=False), file=sys.stderr)
        return 0

    def _cmd_multica_notify(args: argparse.Namespace) -> int:
        cfg = load_cfg_fn(args)
        forge = args.forge
        mr_iid = args.mr_iid if args.mr_iid is not None else args.pr
        if mr_iid is None:
            raw = os.environ.get("CI_MERGE_REQUEST_IID") or os.environ.get("GITHUB_PR_NUMBER") or ""
            mr_iid = int(raw) if raw.isdigit() else None
        title = args.mr_title or os.environ.get("CI_MERGE_REQUEST_TITLE", "")
        src_branch = (
            args.source_branch
            or os.environ.get("CI_MERGE_REQUEST_SOURCE_BRANCH_NAME")
            or os.environ.get("GITHUB_HEAD_REF")
            or os.environ.get("CI_COMMIT_BRANCH")
            or os.environ.get("GITHUB_REF_NAME")
            or ""
        )
        res = multica_notify.sync_ci_event_to_multica(
            cfg,
            forge=forge,
            mr_iid=mr_iid,
            pr_number=args.pr,
            mr_title=title,
            mr_url=args.mr_url or os.environ.get("CI_MERGE_REQUEST_URL", ""),
            source_branch=src_branch,
            target_branch=args.target_branch or os.environ.get("CI_MERGE_REQUEST_TARGET_BRANCH_NAME") or os.environ.get("GITHUB_BASE_REF") or cfg.default_branch,
            commit_message=args.commit_message or os.environ.get("CI_COMMIT_MESSAGE", ""),
            pipeline_url=args.pipeline_url or os.environ.get("CI_PIPELINE_URL", ""),
            pipeline_status=args.pipeline_status,
            is_draft=args.draft or title.lower().startswith(("draft:", "wip:")),
            is_default_branch_merge=args.default_merge or (not mr_iid and src_branch == cfg.default_branch),
            dry_run=args.dry_run,
        )
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0

    def _cmd_merge_queue(args: argparse.Namespace) -> int:
        cfg = load_cfg_fn(args)
        forge = cfg.detect_forge(explicit="" if args.forge == "auto" else args.forge)
        if forge == "github":
            api_url, repo, tok = cfg.resolve_github_auth()
            gh = GitHubClient(args.repo_slug or repo, tok, api_url=api_url)
            if args.slash_command:
                out = github_merge_queue.handle_slash_command(gh, args.pr, args.slash_command, args.actor, dry_run=args.dry_run)
            else:
                out = {}
                if not args.radar_only:
                    out["queue"] = github_merge_queue.process_github_queue(
                        cfg, gh, label=args.label, accept_upvotes=not args.no_upvotes,
                        auto_tier1=args.auto_tier1, dry_run=args.dry_run, merge_method=args.merge_method,
                    )
                if not args.queue_only:
                    disable_dispatch = args.no_dispatch_fixes or (
                        os.environ.get("AI_DEVKIT_EXTERNAL_RADAR_DISPATCH", "").strip() == "1"
                    )
                    out["radar"] = github_merge_queue.run_github_health_radar(
                        cfg,
                        gh,
                        dry_run=args.dry_run,
                        dispatch_fixes=not disable_dispatch,
                        fix_dispatcher_fn=None
                        if disable_dispatch
                        else (lambda num, mode: review_fix_dispatch.dispatch_fix_task(cfg, forge="github", number=num, mode=mode)),
                    )
            print(json.dumps(out, indent=2, ensure_ascii=False))
            return 0
        if args.watch or args.daemon:
            merge_queue.watch_merge_queue(cfg, poll_seconds=args.poll_seconds, auto_tier1=args.auto_tier1, accept_upvotes=not args.no_upvotes, dry_run=args.dry_run)
            return 0
        res = merge_queue.process_gitlab_queue(cfg, label=args.label, auto_tier1=args.auto_tier1, accept_upvotes=not args.no_upvotes, dry_run=args.dry_run)
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0

    def _cmd_conflict_fast_fail(args: argparse.Namespace) -> int:
        cfg = load_cfg_fn(args)
        rc, msg, _ = conflict_fast_fail.run_conflict_fast_fail(cfg.repo_root, target=args.target, head=args.head, force=args.force)
        print(msg, file=sys.stderr if rc != 0 else sys.stdout)
        return rc

    def _cmd_health_radar(args: argparse.Namespace) -> int:
        cfg = load_cfg_fn(args)
        forge = cfg.detect_forge(explicit="" if args.forge == "auto" else args.forge)
        if forge == "github":
            api_url, repo, tok = cfg.resolve_github_auth()
            gh = GitHubClient(args.repo_slug or repo, tok, api_url=api_url)
            res = github_merge_queue.run_github_health_radar(cfg, gh, dry_run=args.dry_run)
        else:
            api, proj, tok = cfg.resolve_gitlab_auth()
            client = merge_queue.GitLabMergeQueueClient(api, tok)
            res = health_radar.run_health_radar_tick(
                cfg, client, proj, state=health_radar.RadarState(), fetch_files_fn=merge_queue._fetch_mr_changes_cached, dry_run=args.dry_run
            )
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0

    def _cmd_overlap_notify(args: argparse.Namespace) -> int:
        cfg = load_cfg_fn(args)
        print(json.dumps(overlap_notifier.run_overlap_notify(cfg, forge=args.forge, number=args.number, review_json=args.review_json, dry_run=args.dry_run), indent=2, ensure_ascii=False))
        return 0

    def _cmd_rebase_reuse(args: argparse.Namespace) -> int:
        cfg = load_cfg_fn(args)
        if args.check:
            ok, msg = rebase_reuse.check_job_reusable(cfg.repo_root, Path(args.plan_file), args.check, Path(args.output) if args.output else None)
            print(f"[rebase-reuse] {msg}")
            return 0 if ok else 1
        ctx = resolve_change_context(repo_root=cfg.repo_root, explicit_forge="" if args.forge == "auto" else args.forge, env_prefix=cfg.env_prefix)
        gh_client = None
        if ctx["forge"] == "github":
            api, repo, tok = cfg.resolve_github_auth()
            if repo and tok:
                gh_client = GitHubClient(repo, tok, api_url=api)
        plan = rebase_reuse.plan_rebase_reuse(
            cfg, base_ref=args.base or ctx["base_sha"], forge=ctx["forge"], github_client=gh_client,
            project_id=ctx["repo"] if ctx["forge"] == "github" else cfg.gitlab_project_id,
            mr_iid=ctx["number"], source_branch=ctx["source_branch"], labels=ctx["labels"], is_draft=bool(ctx["draft"]),
        )
        if args.output:
            out_p = Path(args.output)
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_text(json.dumps(plan, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        print(json.dumps(plan, indent=2, ensure_ascii=False))
        return 0

    def _cmd_diagnose(args: argparse.Namespace) -> int:
        cfg = load_cfg_fn(args)
        res = failure_diagnoser.run_diagnose_and_post(
            cfg, forge=args.forge, number=args.number, run_id=args.run_id,
            verdict=args.verdict, pipeline_url=args.pipeline_url, dry_run=args.dry_run,
        )
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0

    def _cmd_fix_dispatch(args: argparse.Namespace) -> int:
        cfg = load_cfg_fn(args)
        res = review_fix_dispatch.dispatch_fix_task(cfg, forge=args.forge, number=args.number, mode=args.mode, dry_run=args.dry_run)
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0

    def _cmd_dep_cache(args: argparse.Namespace) -> int:
        cfg = load_cfg_fn(args)
        if args.kind == "node":
            res = dep_cache.ensure_node_deps(
                project_dir=Path(args.project_dir), bucket=args.bucket,
                legacy_peer_deps=args.legacy_peer_deps, omit_dev=args.omit_dev,
                registry=args.registry or cfg.ci_npm_registry, cache_dir=args.cache_dir or cfg.ci_cache_dir,
                link_mode=args.link_mode,
            )
        else:
            res = dep_cache.ensure_python_venv(
                bucket=args.bucket, requirements=Path(args.requirements) if args.requirements else None,
                extras=list(args.extra or []), index_url=args.index_url or cfg.ci_pip_index_url,
                cache_dir=args.cache_dir or cfg.ci_cache_dir,
            )
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0

    def _cmd_autofix(args: argparse.Namespace) -> int:
        cfg = load_cfg_fn(args)
        return autofix.generate_patch(cfg, patch_out=Path(args.patch_out), report_out=Path(args.report_out))

    def _cmd_entropy_gc(args: argparse.Namespace) -> int:
        print(json.dumps(entropy_gc.plan_next_gc_item(load_cfg_fn(args)), indent=2, ensure_ascii=False))
        return 0

    def _cmd_northstar(args: argparse.Namespace) -> int:
        cfg = load_cfg_fn(args)
        digest = northstar.build_weekly_digest(cfg, days=args.days, forge=args.forge)
        if args.post_issue and digest.get("forge") == "github":
            digest["posted_issue"] = northstar.post_northstar_github_issue(cfg, digest)
        print(json.dumps(digest, indent=2, ensure_ascii=False) if args.json else northstar.render_weekly_markdown(digest))
        return 0

    def _cmd_radar_daemon(args: argparse.Namespace) -> int:
        try:
            dcfg = radar_daemon.load_daemon_config(
                repos=args.repos if args.repos != "" else None,
                work_dir=args.work_dir or None,
                poll_seconds=args.poll_seconds,
                reconcile_seconds=args.reconcile_seconds,
                github_app_scope=args.scope or None,
                default_branch=args.default_branch or None,
                fallback_pat_file=args.fallback_pat_file or None,
                multica_token_file=args.multica_token_file or None,
                enable_local_fix_dispatch=False if args.no_local_fix_dispatch else None,
                dispatch_fixes=not args.no_dispatch_fixes,
                reconcile_board=not args.no_reconcile,
                dry_run=args.dry_run,
            )
        except ValueError as exc:
            print(f"[radar-daemon] ERROR: {exc}", file=sys.stderr)
            return 2
        if not dcfg.repos:
            print("[radar-daemon] ERROR: RADAR_REPOS or --repos is required", file=sys.stderr)
            return 2
        radar_daemon.run_daemon(dcfg, once=args.once, emit_json=args.json)
        return 0

    p_ci = sub.add_parser("ci", help="Dual-forge CI & continuous engineering automation subcommands")
    csub = p_ci.add_subparsers(dest="ci_cmd", required=True)

    cmr = csub.add_parser("mr-review", help="Run two-stage heterogeneous P1-only PR/MR review cockpit")
    cmr.add_argument("--forge", choices=("auto", "gitlab", "github"), default="auto")
    cmr.add_argument("--base-ref", default="")
    cmr.add_argument("--mr-iid", type=int, default=None)
    cmr.add_argument("--pr", type=int, default=None)
    cmr.add_argument("--post", action="store_true")
    cmr.add_argument("--out", default="")
    cmr.add_argument("--json-meta", action="store_true")
    cmr.set_defaults(func=_cmd_mr_review)

    cmn = csub.add_parser("multica-notify", help="Sync CI/MR/PR status to Multica board")
    cmn.add_argument("--forge", choices=("auto", "gitlab", "github"), default="auto")
    cmn.add_argument("--mr-iid", type=int, default=None)
    cmn.add_argument("--pr", type=int, default=None)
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
    cmn.set_defaults(func=_cmd_multica_notify)

    cmq = csub.add_parser("merge-queue", help="Run tiered serial Merge Queue worker (GitLab + GitHub)")
    cmq.add_argument("--forge", choices=("auto", "gitlab", "github"), default="auto")
    cmq.add_argument("--repo-slug", default="")
    cmq.add_argument("--label", default="mq:ready")
    cmq.add_argument("--accept-upvotes", action="store_true")
    cmq.add_argument("--no-upvotes", action="store_true")
    cmq.add_argument("--auto-tier1", action="store_true")
    cmq.add_argument("--radar-only", action="store_true")
    cmq.add_argument("--queue-only", action="store_true")
    cmq.add_argument("--no-dispatch-fixes", action="store_true")
    cmq.add_argument("--slash-command", default="")
    cmq.add_argument("--pr", default="")
    cmq.add_argument("--actor", default="")
    cmq.add_argument("--merge-method", default="rebase", choices=("rebase", "squash", "merge"))
    cmq.add_argument("--watch", action="store_true")
    cmq.add_argument("--daemon", action="store_true")
    cmq.add_argument("--poll-seconds", type=int, default=30)
    cmq.add_argument("--dry-run", action="store_true")
    cmq.set_defaults(func=_cmd_merge_queue)

    cff = csub.add_parser("conflict-fast-fail", help="Stage-1 <3s PR/MR merge conflict preflight")
    cff.add_argument("--target", default="")
    cff.add_argument("--head", default="HEAD")
    cff.add_argument("--force", action="store_true")
    cff.set_defaults(func=_cmd_conflict_fast_fail)

    chr_ = csub.add_parser("health-radar", help="Run conflict & stacked-target health radar pass")
    chr_.add_argument("--forge", choices=("auto", "gitlab", "github"), default="auto")
    chr_.add_argument("--repo-slug", default="")
    chr_.add_argument("--dry-run", action="store_true")
    chr_.set_defaults(func=_cmd_health_radar)

    cov = csub.add_parser("overlap-notify", help="Run bidirectional cross-PR/MR hotspot overlap notifier")
    cov.add_argument("--forge", choices=("auto", "gitlab", "github"), default="auto")
    cov.add_argument("--number", default="")
    cov.add_argument("--review-json", default="")
    cov.add_argument("--dry-run", action="store_true")
    cov.set_defaults(func=_cmd_overlap_notify)

    crr = csub.add_parser("rebase-reuse", help="Tamper-proof patch-id + cross-domain CI job reuse")
    crr.add_argument("--forge", choices=("auto", "gitlab", "github"), default="auto")
    crr.add_argument("--base", default="")
    crr.add_argument("--check", default="")
    crr.add_argument("--plan-file", default="artifacts/ci-rebase-reuse.json")
    crr.add_argument("--output", default="")
    crr.set_defaults(func=_cmd_rebase_reuse)

    cdg = csub.add_parser("diagnose", help="Extract & scrub CI failure logs into Chinese repair comment")
    cdg.add_argument("--forge", choices=("auto", "gitlab", "github"), default="auto")
    cdg.add_argument("--number", default="")
    cdg.add_argument("--run-id", default="")
    cdg.add_argument("--verdict", default="failed")
    cdg.add_argument("--pipeline-url", default="")
    cdg.add_argument("--dry-run", action="store_true")
    cdg.set_defaults(func=_cmd_diagnose)

    cfd = csub.add_parser("fix-dispatch", help="Dispatch ai:fix-review / ai:fix-conflict remediation task")
    cfd.add_argument("--forge", choices=("auto", "gitlab", "github"), default="auto")
    cfd.add_argument("--number", required=True)
    cfd.add_argument("--mode", choices=("auto", "review", "conflict"), default="review")
    cfd.add_argument("--dry-run", action="store_true")
    cfd.set_defaults(func=_cmd_fix_dispatch)

    cdc = csub.add_parser("dep-cache", help="Mirror-aware lockfile-keyed incremental dependency cache")
    cdc.add_argument("kind", choices=("node", "python"))
    cdc.add_argument("--bucket", required=True)
    cdc.add_argument("--project-dir", default=".")
    cdc.add_argument("--legacy-peer-deps", action="store_true")
    cdc.add_argument("--omit-dev", action="store_true")
    cdc.add_argument("--registry", default="")
    cdc.add_argument("--link-mode", choices=("symlink", "hardlink"), default="symlink")
    cdc.add_argument("--requirements", default="")
    cdc.add_argument("--extra", nargs="*", default=[])
    cdc.add_argument("--index-url", default="")
    cdc.add_argument("--cache-dir", default="")
    cdc.set_defaults(func=_cmd_dep_cache)

    caf = csub.add_parser("autofix", help="Generate stage-1 zero-write-token CI autofix patch")
    caf.add_argument("--patch-out", default="artifacts/fix.patch")
    caf.add_argument("--report-out", default="artifacts/autofix.json")
    caf.set_defaults(func=_cmd_autofix)

    cgc = csub.add_parser("entropy-gc", help="Plan next atomic single-debt Entropy GC item")
    cgc.set_defaults(func=_cmd_entropy_gc)

    cns = csub.add_parser("northstar", help="Generate 5 North-Star KPI weekly digest")
    cns.add_argument("--forge", choices=("auto", "gitlab", "github"), default="auto")
    cns.add_argument("--days", type=int, default=7)
    cns.add_argument("--json", action="store_true")
    cns.add_argument("--post-issue", action="store_true")
    cns.set_defaults(func=_cmd_northstar)

    crd = csub.add_parser("radar-daemon", help="Run persistent multi-repo GitHub PR Radar & Multica reconciler")
    crd.add_argument("--repos", default="", help="Comma-separated owner/repo slugs (env: RADAR_REPOS)")
    crd.add_argument("--work-dir", default="", help="Scratch clone & heartbeat dir (env: RADAR_WORK_DIR)")
    crd.add_argument("--poll-seconds", type=int, default=None, help="Polling interval >=15s (env: RADAR_POLL_SECONDS)")
    crd.add_argument("--reconcile-seconds", type=int, default=None, help="Board reconcile interval >=60s (env: RADAR_RECONCILE_SECONDS)")
    crd.add_argument("--scope", default="", help="GitHub App token scope (env: AI_DEVKIT_GITHUB_APP_SCOPE)")
    crd.add_argument("--default-branch", default="", help="Target branch to mirror (env: RADAR_DEFAULT_BRANCH)")
    crd.add_argument("--fallback-pat-file", default="", help="Fallback static PAT path (env: RADAR_FALLBACK_PAT_FILE)")
    crd.add_argument("--multica-token-file", default="", help="Fallback Multica token path (env: RADAR_MULTICA_TOKEN_FILE)")
    crd.add_argument("--no-local-fix-dispatch", action="store_true", help="Disable repo-local review_fix_dispatch.py hook")
    crd.add_argument("--no-dispatch-fixes", action="store_true", help="Disable automatic fix card dispatching")
    crd.add_argument("--no-reconcile", action="store_true", help="Disable Multica board reconciliation")
    crd.add_argument("--once", action="store_true", help="Run a single polling cycle and exit")
    crd.add_argument("--dry-run", action="store_true")
    crd.add_argument("--json", action="store_true")
    crd.set_defaults(func=_cmd_radar_daemon)
