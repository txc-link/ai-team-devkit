"""CI subcommand registration and handlers (`ai-devkit ci ...`)."""
from __future__ import annotations

import argparse
import dataclasses
import json
import os
from pathlib import Path
import sys
from typing import Any, Callable

from ..forge.env import append_github_step_summary, resolve_change_context
from ..forge.github import GitHubClient
from ..orchestration.cli_subcommands import register_ci_l4_subcommands
from . import (
    autofix,
    conflict_fast_fail,
    dep_cache,
    entropy_gc,
    failure_diagnoser,
    frontend_smoke_qa,
    github_merge_queue,
    gitlab_radar_daemon,
    health_radar,
    merge_queue,
    mr_review,
    multica_notify,
    northstar,
    overlap_notifier,
    parallel_pytest,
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
            cfg,
            base_ref=args.base_ref,
            mr_iid=mr_iid,
            post_comment=(args.post and not args.dry_run),
            forge=args.forge,
            no_inline=args.no_inline,
            artifact_path=args.output,
            write_artifact=bool(args.output or not args.dry_run),
        )
        if args.out:
            out_path = Path(args.out)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(cockpit, encoding="utf-8")
        print(cockpit)
        if args.json_meta:
            print(json.dumps(meta, indent=2, ensure_ascii=False), file=sys.stderr)
        if args.fail_on_p1 and int(meta.get("p1_count") or 0) > 0:
            return 2
        return 0

    def _cmd_multica_notify(args: argparse.Namespace) -> int:
        cfg = load_cfg_fn(args)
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
            forge=args.forge,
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
            work_item_override=args.work_item,
            mode=args.mode,
            auto_mirror=not args.no_auto_mirror,
            dry_run=args.dry_run,
        )
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0

    def _cmd_merge_queue(args: argparse.Namespace) -> int:
        cfg = load_cfg_fn(args)
        forge = cfg.detect_forge(explicit="" if args.forge == "auto" else args.forge)
        disable_dispatch = args.no_dispatch_fixes or (
            os.environ.get("AI_DEVKIT_EXTERNAL_RADAR_DISPATCH", "").strip() == "1"
        )
        auto_t2 = True if args.auto_tier2_two_team else None
        if forge == "github":
            api_url, repo, tok = cfg.resolve_github_auth()
            gh = GitHubClient(args.repo_slug or repo, tok, api_url=args.api_url or api_url)
            if args.slash_command:
                out = github_merge_queue.handle_slash_command(gh, args.pr, args.slash_command, args.actor, dry_run=args.dry_run)
            else:
                out: dict[str, Any] = {}
                if not args.radar_only:
                    out["queue"] = github_merge_queue.process_github_queue(
                        cfg, gh, label=args.label, accept_upvotes=not args.no_upvotes,
                        auto_tier1=args.auto_tier1, auto_tier2_two_team=auto_t2,
                        dry_run=args.dry_run, merge_method=args.merge_method,
                    )
                if not args.queue_only:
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
        gl_dispatch = (
            None
            if disable_dispatch
            else (
                lambda iid, mode: review_fix_dispatch.dispatch_fix_task(
                    cfg, forge="gitlab", number=iid, mode=mode, api_url=args.api_url, project_id=args.project_id
                )
            )
        )
        if args.watch or args.daemon:
            merge_queue.watch_merge_queue(
                cfg,
                label=args.label,
                api_url=args.api_url,
                project_id=args.project_id,
                poll_seconds=args.poll_seconds,
                auto_tier1=args.auto_tier1,
                auto_tier2_two_team=auto_t2,
                accept_upvotes=not args.no_upvotes,
                radar_only=args.radar_only,
                queue_only=args.queue_only,
                fix_dispatcher_fn=gl_dispatch,
                dry_run=args.dry_run,
            )
            return 0
        if args.radar_only or args.queue_only:
            out = {}
            if not args.radar_only:
                out["queue"] = merge_queue.process_gitlab_queue(
                    cfg, label=args.label, auto_tier1=args.auto_tier1, auto_tier2_two_team=auto_t2,
                    accept_upvotes=not args.no_upvotes,
                    api_url=args.api_url, project_id=args.project_id, dry_run=args.dry_run,
                )
            if not args.queue_only:
                api, proj, tok = merge_queue._resolve_mq_gitlab_auth(cfg, api_url=args.api_url, project_id=args.project_id)
                client = merge_queue.GitLabMergeQueueClient(api, tok)
                out["radar"] = health_radar.run_health_radar_tick(
                    cfg, client, proj, state=health_radar.RadarState(),
                    fetch_files_fn=merge_queue._fetch_mr_changes_cached, fix_dispatcher_fn=gl_dispatch, dry_run=args.dry_run,
                )
            print(json.dumps(out, indent=2, ensure_ascii=False))
            return 0
        res = merge_queue.process_gitlab_queue(
            cfg, label=args.label, auto_tier1=args.auto_tier1, auto_tier2_two_team=auto_t2,
            accept_upvotes=not args.no_upvotes,
            api_url=args.api_url, project_id=args.project_id, dry_run=args.dry_run,
        )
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
        disable_dispatch = args.no_dispatch_fixes or (
            os.environ.get("AI_DEVKIT_EXTERNAL_RADAR_DISPATCH", "").strip() == "1"
        )
        if forge == "github":
            api_url, repo, tok = cfg.resolve_github_auth()
            gh = GitHubClient(args.repo_slug or repo, tok, api_url=args.api_url or api_url)
            res = github_merge_queue.run_github_health_radar(
                cfg,
                gh,
                dry_run=args.dry_run,
                dispatch_fixes=not disable_dispatch,
                fix_dispatcher_fn=None
                if disable_dispatch
                else (lambda num, mode: review_fix_dispatch.dispatch_fix_task(cfg, forge="github", number=num, mode=mode)),
            )
        else:
            api, proj, tok = merge_queue._resolve_mq_gitlab_auth(cfg, api_url=args.api_url, project_id=args.project_id)
            client = merge_queue.GitLabMergeQueueClient(api, tok)
            gl_dispatch = (
                None
                if disable_dispatch
                else (
                    lambda iid, mode: review_fix_dispatch.dispatch_fix_task(
                        cfg, forge="gitlab", number=iid, mode=mode, api_url=args.api_url, project_id=args.project_id
                    )
                )
            )
            res = health_radar.run_health_radar_tick(
                cfg, client, proj, state=health_radar.RadarState(),
                fetch_files_fn=merge_queue._fetch_mr_changes_cached, fix_dispatcher_fn=gl_dispatch, dry_run=args.dry_run,
            )
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0

    def _cmd_overlap_notify(args: argparse.Namespace) -> int:
        cfg = load_cfg_fn(args)
        cfg_run = dataclasses.replace(
            cfg,
            github_repo=args.repo_slug or cfg.github_repo,
            gitlab_api_url=args.api_url or cfg.gitlab_api_url,
            gitlab_project_id=args.project_id or cfg.gitlab_project_id,
        )
        print(json.dumps(overlap_notifier.run_overlap_notify(cfg_run, forge=args.forge, number=args.number, review_json=args.review_json, dry_run=args.dry_run), indent=2, ensure_ascii=False))
        return 0

    def _cmd_rebase_reuse(args: argparse.Namespace) -> int:
        cfg = load_cfg_fn(args)
        if args.check:
            ok, msg = rebase_reuse.check_job_reusable(cfg.repo_root, Path(args.plan_file), args.check, Path(args.output) if args.output else None)
            print(f"[rebase-reuse] {msg}")
            return 0 if ok else 1
        if args.emit_verdict:
            if not args.output:
                print("[rebase-reuse] ERROR: --output is required with --emit-verdict", file=sys.stderr)
                return 2
            res = rebase_reuse.emit_job_verdict(
                cfg.repo_root,
                Path(args.plan_file),
                args.emit_verdict,
                Path(args.output),
                base_ref=args.base,
                project_id=args.project_id or args.repo_slug,
                mr_iid=args.mr,
            )
            print(json.dumps(res, indent=2, ensure_ascii=False))
            return 0
        ctx = resolve_change_context(repo_root=cfg.repo_root, explicit_forge="" if args.forge == "auto" else args.forge, env_prefix=cfg.env_prefix)
        gh_client = None
        if ctx["forge"] == "github":
            api, repo, tok = cfg.resolve_github_auth()
            eff_repo = args.repo_slug or repo
            if eff_repo and tok:
                gh_client = GitHubClient(eff_repo, tok, api_url=args.api_url or api)
            eff_proj = args.repo_slug or ctx["repo"] or repo
        else:
            eff_proj = args.project_id or cfg.resolve_gitlab_auth()[1]
        plan = rebase_reuse.plan_rebase_reuse(
            cfg,
            base_ref=args.base or ctx["base_sha"],
            forge=ctx["forge"],
            github_client=gh_client,
            project_id=eff_proj,
            mr_iid=args.mr or ctx["number"],
            source_branch=ctx["source_branch"],
            labels=ctx["labels"],
            is_draft=bool(ctx["draft"]),
            api_url=args.api_url,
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
            cfg,
            forge=args.forge,
            number=args.number,
            run_id=args.run_id,
            verdict=args.verdict,
            pipeline_url=args.pipeline_url,
            repo_slug=args.repo_slug,
            project_id=args.project_id,
            api_url=args.api_url,
            only_if_exists_on_pass=not args.always_post,
            dry_run=args.dry_run,
        )
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0

    def _cmd_fix_dispatch(args: argparse.Namespace) -> int:
        cfg = load_cfg_fn(args)
        num = str(args.number or os.environ.get("CI_MERGE_REQUEST_IID") or os.environ.get("GITHUB_PR_NUMBER") or "").strip().lstrip("#!")
        if not num:
            print("[fix-dispatch] ERROR: --number / --mr / --pr is required", file=sys.stderr)
            return 2
        res = review_fix_dispatch.dispatch_fix_task(
            cfg,
            forge=args.forge,
            number=num,
            mode=args.mode,
            agent_override=args.agent,
            api_url=args.api_url,
            project_id=args.project_id,
            repo_slug=args.repo_slug,
            dry_run=args.dry_run,
        )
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
        cfg = load_cfg_fn(args)
        if args.verify_shrink:
            ok, payload = entropy_gc.verify_strict_shrink(cfg, base_ref=args.base)
            text = json.dumps(payload, indent=2, ensure_ascii=False)
            if args.output:
                out_p = Path(args.output)
                out_p.parent.mkdir(parents=True, exist_ok=True)
                out_p.write_text(text + "\n", encoding="utf-8")
            print(text)
            return 0 if ok else 1
        payload = entropy_gc.plan_next_gc_item(cfg)
        text = json.dumps(payload, indent=2, ensure_ascii=False)
        if args.output:
            out_p = Path(args.output)
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_text(text + "\n", encoding="utf-8")
        print(text)
        return 0

    def _cmd_northstar(args: argparse.Namespace) -> int:
        cfg = load_cfg_fn(args)
        digest = northstar.build_weekly_digest(
            cfg,
            days=args.days,
            forge=args.forge,
            offline=args.offline,
            api_url=args.api_url,
            project_id=args.project_id,
            repo_slug=args.repo_slug,
            langfuse_url=args.langfuse_url,
        )
        md = northstar.render_weekly_markdown(digest)
        if args.output_json:
            pj = Path(args.output_json)
            pj.parent.mkdir(parents=True, exist_ok=True)
            pj.write_text(json.dumps(digest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        if args.output_md:
            pm = Path(args.output_md)
            pm.parent.mkdir(parents=True, exist_ok=True)
            pm.write_text(md, encoding="utf-8")
        if digest.get("forge") == "github":
            append_github_step_summary(md)
            if args.post_issue and not args.offline:
                digest["posted_issue"] = northstar.post_northstar_github_issue(cfg, digest)
                if (digest.get("auto_merge_escape") or {}).get("downgrade_recommended"):
                    digest["risk_advisory_issue"] = northstar.post_risk_advisory_github_issue(cfg, digest)
        elif digest.get("forge") == "gitlab" and args.post_issue and not args.offline:
            digest["posted_issue"] = northstar.post_northstar_gitlab_issue(
                cfg, digest, api_url=args.api_url, project_id=args.project_id
            )
            if (digest.get("auto_merge_escape") or {}).get("downgrade_recommended"):
                digest["risk_advisory_issue"] = northstar.post_risk_advisory_gitlab_issue(
                    cfg, digest, api_url=args.api_url, project_id=args.project_id
                )
        print(json.dumps(digest, indent=2, ensure_ascii=False) if args.json else md)
        return 0

    def _cmd_radar_daemon(args: argparse.Namespace) -> int:
        eff_forge = (args.forge or os.environ.get("AI_DEVKIT_RADAR_FORGE") or os.environ.get("RADAR_FORGE") or "github").strip().lower()
        try:
            if eff_forge == "gitlab":
                gcfg = gitlab_radar_daemon.load_gitlab_daemon_config(
                    repos=args.repos if args.repos != "" else None,
                    api_url=args.api_url or None,
                    work_dir=args.work_dir or None,
                    poll_seconds=args.poll_seconds,
                    reconcile_seconds=args.reconcile_seconds,
                    default_branch=args.default_branch or None,
                    gitlab_token_file=args.gitlab_token_file or None,
                    multica_token_file=args.multica_token_file or None,
                    dispatch_fixes=not args.no_dispatch_fixes,
                    reconcile_board=not args.no_reconcile,
                    run_merge_queue=not args.radar_only,
                    auto_tier1=True if args.auto_tier1 else None,
                    auto_tier2_two_team=True if args.auto_tier2_two_team else None,
                    dry_run=args.dry_run,
                    webhook_listen=args.webhook_listen or None,
                    webhook_signing_token_file=args.webhook_signing_token_file or None,
                )
                if not gcfg.repos:
                    print("[radar-daemon] ERROR: RADAR_REPOS or --repos is required", file=sys.stderr)
                    return 2
                gitlab_radar_daemon.run_gitlab_daemon(gcfg, once=args.once, emit_json=args.json)
                return 0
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

    def _cmd_parallel_pytest(args: argparse.Namespace) -> int:
        cfg = load_cfg_fn(args)
        targets = list(args.targets) if args.targets else ["tests"]
        extra_args = list(args.pytest_arg or [])
        if args.pytest_args:
            import shlex

            extra_args.extend(shlex.split(args.pytest_args))
        extra_args.extend(list(getattr(args, "passthrough_args", []) or []))
        patterns = [*cfg.ci_pytest_db_patterns, *(args.db_pattern or [])]
        pg_keys = [*cfg.ci_pytest_pg_env_keys, *(args.pg_env_key or [])]
        return parallel_pytest.run_parallel_pytest(
            targets,
            workers=args.workers,
            extra_args=extra_args,
            shard_timeout=args.shard_timeout,
            db_prefix=args.db_prefix,
            db_patterns=patterns,
            pg_env_keys=pg_keys,
            env_prefix=cfg.env_prefix,
            disable_pg_shards=args.disable_pg_shards,
            require_pg_shards=args.require_pg_shards,
        )

    def _cmd_frontend_smoke_qa(args: argparse.Namespace) -> int:
        cfg = load_cfg_fn(args)
        routes = [r.strip() for r in args.routes.split(",") if r.strip()] if args.routes else None
        allow_statuses = [int(x.strip()) for x in args.allow_status.split(",") if x.strip().isdigit()]
        return frontend_smoke_qa.run_frontend_smoke_qa(
            cfg,
            forge=args.forge,
            frontend_dir=args.frontend_dir,
            routes=routes,
            base_url=args.base_url,
            start_cmd=args.start_cmd or None,
            health_url=args.health_url,
            port=args.port,
            output_dir=args.output_dir,
            allow_statuses=allow_statuses,
            ready_timeout=args.ready_timeout,
            qa_marker=args.marker,
            prebaked_node_modules=args.prebaked_node_modules,
            require_build=args.require_build,
            post_comment=not args.no_post,
            dry_run=args.dry_run,
            api_url=args.api_url,
            project_id=args.project_id,
            repo_slug=args.repo_slug,
            mr_number=args.number,
        )

    p_ci = sub.add_parser("ci", help="Dual-forge CI & continuous engineering automation subcommands")
    csub = p_ci.add_subparsers(dest="ci_cmd", required=True)

    cmr = csub.add_parser("mr-review", help="Run two-stage heterogeneous P1-only PR/MR review cockpit")
    cmr.add_argument("--forge", choices=("auto", "gitlab", "github"), default="auto")
    cmr.add_argument("--base-ref", "--base", dest="base_ref", default="")
    cmr.add_argument("--mr-iid", type=int, default=None)
    cmr.add_argument("--pr", type=int, default=None)
    cmr.add_argument("--post", action="store_true")
    cmr.add_argument("--dry-run", action="store_true")
    cmr.add_argument("--no-inline", action="store_true")
    cmr.add_argument("--fail-on-p1", action="store_true")
    cmr.add_argument("--out", default="")
    cmr.add_argument("--output", default="", help="JSON review artifact output path")
    cmr.add_argument("--json-meta", action="store_true")
    cmr.set_defaults(func=_cmd_mr_review)

    cmn = csub.add_parser("multica-notify", help="Sync CI/MR/PR status to Multica board")
    cmn.add_argument("--forge", choices=("auto", "gitlab", "github"), default="auto")
    cmn.add_argument("--mr-iid", type=int, default=None)
    cmn.add_argument("--pr", type=int, default=None)
    cmn.add_argument("--work-item", default="")
    cmn.add_argument("--mr-title", default="")
    cmn.add_argument("--mr-url", default="")
    cmn.add_argument("--source-branch", default="")
    cmn.add_argument("--target-branch", default="")
    cmn.add_argument("--commit-message", default="")
    cmn.add_argument("--pipeline-url", default="")
    cmn.add_argument("--pipeline-status", "--status", dest="pipeline_status", default="auto")
    cmn.add_argument("--mode", choices=("description", "comment"), default="description")
    cmn.add_argument("--no-auto-mirror", action="store_true")
    cmn.add_argument("--draft", action="store_true")
    cmn.add_argument("--default-merge", action="store_true")
    cmn.add_argument("--dry-run", action="store_true")
    cmn.set_defaults(func=_cmd_multica_notify)

    cmq = csub.add_parser("merge-queue", help="Run tiered serial Merge Queue worker (GitLab + GitHub)")
    cmq.add_argument("--forge", choices=("auto", "gitlab", "github"), default="auto")
    cmq.add_argument("--repo-slug", "--repo", dest="repo_slug", default="")
    cmq.add_argument("--api-url", default="")
    cmq.add_argument("--project-id", default="")
    cmq.add_argument("--label", default="mq:ready")
    cmq.add_argument("--accept-upvotes", action="store_true")
    cmq.add_argument("--no-upvotes", action="store_true")
    cmq.add_argument("--auto-tier1", action="store_true")
    cmq.add_argument("--auto-tier2-two-team", action="store_true")
    cmq.add_argument("--radar-only", action="store_true")
    cmq.add_argument("--queue-only", action="store_true")
    cmq.add_argument("--no-dispatch-fixes", action="store_true")
    cmq.add_argument("--slash-command", default="")
    cmq.add_argument("--pr", default="")
    cmq.add_argument("--actor", default="")
    cmq.add_argument("--merge-method", default="rebase", choices=("rebase", "squash", "merge"))
    cmq.add_argument("--watch", action="store_true")
    cmq.add_argument("--daemon", action="store_true")
    cmq.add_argument("--poll-seconds", "--interval", dest="poll_seconds", type=int, default=30)
    cmq.add_argument("--dry-run", action="store_true")
    cmq.set_defaults(func=_cmd_merge_queue)

    cff = csub.add_parser("conflict-fast-fail", help="Stage-1 <3s PR/MR merge conflict preflight")
    cff.add_argument("--target", default="")
    cff.add_argument("--head", default="HEAD")
    cff.add_argument("--force", action="store_true")
    cff.set_defaults(func=_cmd_conflict_fast_fail)

    chr_ = csub.add_parser("health-radar", help="Run conflict & stacked-target health radar pass")
    chr_.add_argument("--forge", choices=("auto", "gitlab", "github"), default="auto")
    chr_.add_argument("--repo-slug", "--repo", dest="repo_slug", default="")
    chr_.add_argument("--api-url", default="")
    chr_.add_argument("--project-id", default="")
    chr_.add_argument("--no-dispatch-fixes", action="store_true")
    chr_.add_argument("--dry-run", action="store_true")
    chr_.set_defaults(func=_cmd_health_radar)

    cov = csub.add_parser("overlap-notify", help="Run bidirectional cross-PR/MR hotspot overlap notifier")
    cov.add_argument("--forge", choices=("auto", "gitlab", "github"), default="auto")
    cov.add_argument("--number", "--mr", "--pr", dest="number", default="")
    cov.add_argument("--repo-slug", "--repo", dest="repo_slug", default="")
    cov.add_argument("--api-url", default="")
    cov.add_argument("--project-id", default="")
    cov.add_argument("--review-json", default="")
    cov.add_argument("--dry-run", action="store_true")
    cov.set_defaults(func=_cmd_overlap_notify)

    crr = csub.add_parser("rebase-reuse", help="Tamper-proof patch-id + cross-domain CI job reuse")
    crr.add_argument("--forge", choices=("auto", "gitlab", "github"), default="auto")
    crr.add_argument("--base", default="")
    crr.add_argument("--plan", action="store_true")
    crr.add_argument("--check", default="")
    crr.add_argument("--emit-verdict", default="")
    crr.add_argument("--repo-slug", "--repo", dest="repo_slug", default="")
    crr.add_argument("--api-url", default="")
    crr.add_argument("--project-id", default="")
    crr.add_argument("--mr", "--pr", dest="mr", default="")
    crr.add_argument("--plan-file", default="artifacts/ci-rebase-reuse.json")
    crr.add_argument("--output", default="")
    crr.set_defaults(func=_cmd_rebase_reuse)

    cdg = csub.add_parser("diagnose", help="Extract & scrub CI failure logs into Chinese repair comment")
    cdg.add_argument("--forge", choices=("auto", "gitlab", "github"), default="auto")
    cdg.add_argument("--number", "--mr", "--pr", dest="number", default="")
    cdg.add_argument("--repo-slug", "--repo", dest="repo_slug", default="")
    cdg.add_argument("--api-url", default="")
    cdg.add_argument("--project-id", default="")
    cdg.add_argument("--run-id", default="")
    cdg.add_argument("--verdict", default="auto")
    cdg.add_argument("--pipeline-url", default="")
    cdg.add_argument("--always-post", action="store_true")
    cdg.add_argument("--dry-run", action="store_true")
    cdg.set_defaults(func=_cmd_diagnose)

    cfd = csub.add_parser("fix-dispatch", help="Dispatch ai:fix-review / ai:fix-conflict remediation task")
    cfd.add_argument("--forge", choices=("auto", "gitlab", "github"), default="auto")
    cfd.add_argument("--number", "--mr", "--pr", dest="number", default="")
    cfd.add_argument("--repo-slug", "--repo", dest="repo_slug", default="")
    cfd.add_argument("--api-url", default="")
    cfd.add_argument("--project-id", default="")
    cfd.add_argument("--agent", default="")
    cfd.add_argument("--mode", choices=("auto", "review", "conflict"), default="auto")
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

    cgc = csub.add_parser("entropy-gc", help="Plan next atomic single-debt Entropy GC item or verify shrink")
    cgc.add_argument("--plan", action="store_true")
    cgc.add_argument("--verify-shrink", action="store_true")
    cgc.add_argument("--base", default="origin/main")
    cgc.add_argument("--output", default="")
    cgc.set_defaults(func=_cmd_entropy_gc)

    cns = csub.add_parser("northstar", help="Generate 5 North-Star KPI weekly digest")
    cns.add_argument("--forge", choices=("auto", "gitlab", "github"), default="auto")
    cns.add_argument("--days", type=int, default=7)
    cns.add_argument("--offline", action="store_true")
    cns.add_argument("--repo-slug", "--repo", dest="repo_slug", default="")
    cns.add_argument("--api-url", default="")
    cns.add_argument("--project-id", default="")
    cns.add_argument("--langfuse-url", default="")
    cns.add_argument("--output-json", default="")
    cns.add_argument("--output-md", default="")
    cns.add_argument("--json", action="store_true")
    cns.add_argument("--post-issue", "--publish-github-issue", dest="post_issue", action="store_true")
    cns.set_defaults(func=_cmd_northstar)

    crd = csub.add_parser("radar-daemon", help="Run persistent multi-repo GitHub/GitLab PR/MR Radar & Multica reconciler")
    crd.add_argument("--forge", choices=("", "github", "gitlab"), default="", help="Forge backend (env: AI_DEVKIT_RADAR_FORGE; default: github)")
    crd.add_argument("--api-url", default="", help="GitLab API v4 base URL (env: AI_DEVKIT_GITLAB_API_URL)")
    crd.add_argument("--gitlab-token-file", default="", help="GitLab token file path (env: RADAR_GITLAB_TOKEN_FILE)")
    crd.add_argument("--repos", default="", help="Comma-separated owner/repo slugs or GitLab project IDs (env: RADAR_REPOS)")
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
    crd.add_argument("--radar-only", action="store_true", help="GitLab: run health radar without merging queued MRs")
    crd.add_argument("--auto-tier1", action="store_true", help="GitLab: auto-merge eligible Tier-1 MRs")
    crd.add_argument("--auto-tier2-two-team", action="store_true", help="GitLab: auto-merge Tier-2 MRs with verified SoD")
    crd.add_argument("--webhook-listen", default="", help="GitLab: optional Standard Webhooks HMAC listener host:port (env: RADAR_WEBHOOK_LISTEN)")
    crd.add_argument("--webhook-signing-token-file", default="", help="GitLab: signing_token secret file (env: RADAR_WEBHOOK_SIGNING_TOKEN_FILE)")
    crd.add_argument("--once", action="store_true", help="Run a single polling cycle and exit")
    crd.add_argument("--dry-run", action="store_true")
    crd.add_argument("--json", action="store_true")
    crd.set_defaults(func=_cmd_radar_daemon)

    cpp = csub.add_parser("parallel-pytest", help="Run pytest files in PG-isolated or DB-serial parallel shards")
    cpp.add_argument("targets", nargs="*", default=[], help="Test directories or files (default: tests)")
    cpp.add_argument("--workers", type=int, default=None)
    cpp.add_argument("--shard-timeout", type=int, default=None)
    cpp.add_argument("--db-prefix", default="devkit_ps")
    cpp.add_argument("--db-pattern", action="append", default=[])
    cpp.add_argument("--pg-env-key", action="append", default=[])
    cpp.add_argument("--disable-pg-shards", action="store_true")
    cpp.add_argument("--require-pg-shards", action="store_true")
    cpp.add_argument("--pytest-arg", action="append", default=[])
    cpp.add_argument("--pytest-args", default="")
    cpp.set_defaults(func=_cmd_parallel_pytest)

    def _cmd_multica_reconcile(args: argparse.Namespace) -> int:
        cfg = load_cfg_fn(args)
        api_url, repo, tok = cfg.resolve_github_auth()
        gh = GitHubClient(args.repo_slug or repo, tok, api_url=args.api_url or api_url)
        res = multica_notify.reconcile_multica_board(
            cfg, gh, repo_slug=args.repo_slug or repo, dry_run=args.dry_run
        )
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0 if res.get("ok") or res.get("skipped") else 1

    def _cmd_submit_bot_review(args: argparse.Namespace) -> int:
        cfg = load_cfg_fn(args)
        res = mr_review.submit_independent_bot_review(
            cfg,
            pr_number=args.pr,
            artifact_path=args.artifact,
            forge=args.forge,
            repo_slug=args.repo_slug,
            project_id=args.project_id,
            api_url=args.api_url,
            reviewer=args.reviewer,
            head_sha=args.head_sha,
            patch_id=args.patch_id,
            approve_mr=args.approve_mr,
            dry_run=args.dry_run,
        )
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0 if (res.get("submitted") or res.get("dry_run")) else 1

    cqa = csub.add_parser("frontend-smoke-qa", aliases=["web-smoke-qa"], help="Run headless Chromium Playwright smoke QA and post PR/MR report")
    cqa.add_argument("--forge", choices=("auto", "gitlab", "github"), default="auto")
    cqa.add_argument("--frontend-dir", default="")
    cqa.add_argument("--routes", default="")
    cqa.add_argument("--base-url", default="")
    cqa.add_argument("--start-cmd", default="", help="Generic server start command (supports {port}, skips .next/BUILD_ID)")
    cqa.add_argument("--health-url", default="", help="Readiness probe URL (supports {port})")
    cqa.add_argument("--port", type=int, default=3011)
    cqa.add_argument("--output-dir", default="artifacts/qa-screenshots")
    cqa.add_argument("--allow-status", default="")
    cqa.add_argument("--ready-timeout", type=int, default=35)
    cqa.add_argument("--marker", default="")
    cqa.add_argument("--prebaked-node-modules", default="")
    cqa.add_argument("--require-build", action="store_true")
    cqa.add_argument("--no-post", action="store_true")
    cqa.add_argument("--dry-run", action="store_true")
    cqa.add_argument("--api-url", default="")
    cqa.add_argument("--project-id", default="")
    cqa.add_argument("--repo-slug", "--repo", dest="repo_slug", default="")
    cqa.add_argument("--mr", "--pr", dest="number", default="")
    cqa.set_defaults(func=_cmd_frontend_smoke_qa)

    csbr = csub.add_parser("submit-bot-review", help="Submit independent Reviewer Bot APPROVED review with optional HMAC attestation")
    csbr.add_argument("--forge", choices=("auto", "github", "gitlab"), default="auto")
    csbr.add_argument("--pr", "--mr", dest="pr", required=True)
    csbr.add_argument("--artifact", default="")
    csbr.add_argument("--repo-slug", "--repo", dest="repo_slug", default="")
    csbr.add_argument("--project-id", default="")
    csbr.add_argument("--api-url", default="")
    csbr.add_argument("--reviewer", default="")
    csbr.add_argument("--head-sha", default="")
    csbr.add_argument("--patch-id", default="")
    csbr.add_argument("--approve-mr", action="store_true")
    csbr.add_argument("--dry-run", action="store_true")
    csbr.set_defaults(func=_cmd_submit_bot_review)

    cmrc = csub.add_parser("multica-reconcile", help="Reconcile stale Multica board cards against live GitHub PR state")
    cmrc.add_argument("--repo-slug", "--repo", dest="repo_slug", default="")
    cmrc.add_argument("--api-url", default="")
    cmrc.add_argument("--dry-run", action="store_true")
    cmrc.add_argument("--json", action="store_true")
    cmrc.set_defaults(func=_cmd_multica_reconcile)
    register_ci_l4_subcommands(csub, load_cfg_fn)
