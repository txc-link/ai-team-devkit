"""CI subcommand registration and handlers (`ai-devkit ci ...`)."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
from typing import Callable

from ..forge.github import GitHubClient
from . import autofix, conflict_fast_fail, entropy_gc, github_merge_queue, health_radar, merge_queue, mr_review, multica_notify, northstar, overlap_notifier


def register_ci_subcommands(
    sub: argparse._SubParsersAction[argparse.ArgumentParser],
    load_cfg_fn: Callable[[argparse.Namespace], object],
) -> None:
    def _cmd_mr_review(args: argparse.Namespace) -> int:
        cfg = load_cfg_fn(args)
        mr_iid = args.mr_iid
        if mr_iid is None and os.environ.get("CI_MERGE_REQUEST_IID", "").isdigit():
            mr_iid = int(os.environ["CI_MERGE_REQUEST_IID"])
        cockpit, meta = mr_review.run_mr_review(
            cfg,  # type: ignore[arg-type]
            base_ref=args.base_ref,
            mr_iid=mr_iid,
            post_comment=args.post,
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
        mr_iid = args.mr_iid or (
            int(os.environ["CI_MERGE_REQUEST_IID"]) if os.environ.get("CI_MERGE_REQUEST_IID", "").isdigit() else None
        )
        title = args.mr_title or os.environ.get("CI_MERGE_REQUEST_TITLE", "")
        is_draft = args.draft or title.lower().startswith(("draft:", "wip:"))
        src_branch = args.source_branch or os.environ.get("CI_MERGE_REQUEST_SOURCE_BRANCH_NAME") or os.environ.get("CI_COMMIT_BRANCH", "")
        tgt_branch = args.target_branch or os.environ.get("CI_MERGE_REQUEST_TARGET_BRANCH_NAME") or cfg.default_branch  # type: ignore[attr-defined]
        is_default = args.default_merge or (not mr_iid and src_branch == cfg.default_branch)  # type: ignore[attr-defined]
        res = multica_notify.sync_ci_event_to_multica(
            cfg,  # type: ignore[arg-type]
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

    def _cmd_merge_queue(args: argparse.Namespace) -> int:
        cfg = load_cfg_fn(args)
        forge = cfg.detect_forge(explicit="" if args.forge == "auto" else args.forge)  # type: ignore[attr-defined]
        if forge == "github":
            api_url, repo, tok = cfg.resolve_github_auth()  # type: ignore[attr-defined]
            if args.repo_slug:
                repo = args.repo_slug
            gh = GitHubClient(repo, tok, api_url=api_url)
            if args.slash_command:
                out = github_merge_queue.handle_slash_command(
                    gh, args.pr, args.slash_command, args.actor, dry_run=args.dry_run
                )
            else:
                out = {}
                if not args.radar_only:
                    out["queue"] = github_merge_queue.process_github_queue(
                        cfg,  # type: ignore[arg-type]
                        gh,
                        label=args.label,
                        accept_upvotes=not args.no_upvotes,
                        auto_tier1=args.auto_tier1,
                        dry_run=args.dry_run,
                        merge_method=args.merge_method,
                    )
                if not args.queue_only:
                    out["radar"] = github_merge_queue.run_github_health_radar(cfg, gh, dry_run=args.dry_run)  # type: ignore[arg-type]
            print(json.dumps(out, indent=2, ensure_ascii=False))
            return 0

        if args.watch or args.daemon:
            merge_queue.watch_merge_queue(
                cfg,  # type: ignore[arg-type]
                poll_seconds=args.poll_seconds,
                auto_tier1=args.auto_tier1,
                accept_upvotes=not args.no_upvotes,
                dry_run=args.dry_run,
            )
            return 0
        res = merge_queue.process_gitlab_queue(
            cfg,  # type: ignore[arg-type]
            label=args.label,
            auto_tier1=args.auto_tier1,
            accept_upvotes=not args.no_upvotes,
            dry_run=args.dry_run,
        )
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0

    def _cmd_conflict_fast_fail(args: argparse.Namespace) -> int:
        cfg = load_cfg_fn(args)
        rc, msg, _ = conflict_fast_fail.run_conflict_fast_fail(
            cfg.repo_root,  # type: ignore[attr-defined]
            target=args.target,
            head=args.head,
            force=args.force,
        )
        print(msg, file=sys.stderr if rc != 0 else sys.stdout)
        return rc

    def _cmd_health_radar(args: argparse.Namespace) -> int:
        cfg = load_cfg_fn(args)
        forge = cfg.detect_forge(explicit="" if args.forge == "auto" else args.forge)  # type: ignore[attr-defined]
        if forge == "github":
            api_url, repo, tok = cfg.resolve_github_auth()  # type: ignore[attr-defined]
            gh = GitHubClient(args.repo_slug or repo, tok, api_url=api_url)
            res = github_merge_queue.run_github_health_radar(cfg, gh, dry_run=args.dry_run)  # type: ignore[arg-type]
        else:
            api, proj, tok = cfg.resolve_gitlab_auth()  # type: ignore[attr-defined]
            client = merge_queue.GitLabMergeQueueClient(api, tok)
            res = health_radar.run_health_radar_tick(
                cfg,  # type: ignore[arg-type]
                client,
                proj,
                state=health_radar.RadarState(),
                fetch_files_fn=merge_queue._fetch_mr_changes_cached,
                dry_run=args.dry_run,
            )
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0

    def _cmd_overlap_notify(args: argparse.Namespace) -> int:
        cfg = load_cfg_fn(args)
        res = overlap_notifier.run_overlap_notify(
            cfg,  # type: ignore[arg-type]
            forge=args.forge,
            number=args.number,
            review_json=args.review_json,
            dry_run=args.dry_run,
        )
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0

    def _cmd_autofix(args: argparse.Namespace) -> int:
        cfg = load_cfg_fn(args)
        return autofix.generate_patch(cfg, patch_out=Path(args.patch_out), report_out=Path(args.report_out))  # type: ignore[arg-type]

    def _cmd_entropy_gc(args: argparse.Namespace) -> int:
        cfg = load_cfg_fn(args)
        print(json.dumps(entropy_gc.plan_next_gc_item(cfg), indent=2, ensure_ascii=False))  # type: ignore[arg-type]
        return 0

    def _cmd_northstar(args: argparse.Namespace) -> int:
        cfg = load_cfg_fn(args)
        digest = northstar.build_weekly_digest(cfg, days=args.days)  # type: ignore[arg-type]
        if args.json:
            print(json.dumps(digest, indent=2, ensure_ascii=False))
        else:
            print(northstar.render_weekly_markdown(digest))
        return 0

    p_ci = sub.add_parser("ci", help="Dual-forge CI & continuous engineering automation subcommands")
    csub = p_ci.add_subparsers(dest="ci_cmd", required=True)

    cmr = csub.add_parser("mr-review", help="Run heterogeneous cross-model P1-only PR/MR review cockpit")
    cmr.add_argument("--base-ref", default="")
    cmr.add_argument("--mr-iid", type=int, default=None)
    cmr.add_argument("--post", action="store_true")
    cmr.add_argument("--out", default="")
    cmr.add_argument("--json-meta", action="store_true")
    cmr.set_defaults(func=_cmd_mr_review)

    cmn = csub.add_parser("multica-notify", help="Sync CI/MR status to Multica board")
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
    cmn.set_defaults(func=_cmd_multica_notify)

    cmq = csub.add_parser("merge-queue", help="Run tiered serial Merge Queue worker (GitLab + GitHub)")
    cmq.add_argument("--forge", choices=("auto", "gitlab", "github"), default="auto")
    cmq.add_argument("--repo-slug", default="", help="GitHub owner/repo override")
    cmq.add_argument("--label", default="mq:ready")
    cmq.add_argument("--accept-upvotes", action="store_true", help="Allow human 👍 / approvals (default on)")
    cmq.add_argument("--no-upvotes", action="store_true")
    cmq.add_argument("--auto-tier1", action="store_true")
    cmq.add_argument("--radar-only", action="store_true")
    cmq.add_argument("--queue-only", action="store_true")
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

    caf = csub.add_parser("autofix", help="Generate stage-1 zero-write-token CI autofix patch")
    caf.add_argument("--patch-out", default="artifacts/fix.patch")
    caf.add_argument("--report-out", default="artifacts/autofix.json")
    caf.set_defaults(func=_cmd_autofix)

    cgc = csub.add_parser("entropy-gc", help="Plan next atomic single-debt Entropy GC item")
    cgc.set_defaults(func=_cmd_entropy_gc)

    cns = csub.add_parser("northstar", help="Generate 5 North-Star KPI weekly digest")
    cns.add_argument("--days", type=int, default=7)
    cns.add_argument("--json", action="store_true")
    cns.set_defaults(func=_cmd_northstar)
