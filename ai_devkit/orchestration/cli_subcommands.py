"""CLI subcommand handlers for L4 orchestration, diff-mutation, and holdout acceptance."""
from __future__ import annotations

import argparse, dataclasses, json, os, re, shlex, subprocess, sys, tempfile, time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator
import urllib.error, urllib.parse, urllib.request

from ..acceptance import holdout_runner
from ..ci import diff_mutation
from .contracts import EventEnvelope
from .entropy_loop import EntropyGcPolicy, plan_entropy_gc_dispatch, verify_gc_enqueue_eligibility
from .leases import DEFAULT_LEASE_REF, FileLeaseStore, GitRefLeaseStore, LeaseStore, PathLease, _prune_expired
from .planner import SpecCard, plan_dag_dispatch, release_merged_leases, validate_spec_dag
from .self_heal import MainRedFailure, build_signed_event_request, triage_main_red

_LEASE_ARGS = (("--lease-store", {"choices": ("git", "file"), "default": "git"}), ("--lease-file", {"default": ".agent-state/leases.json"}), ("--lease-ref", {"default": DEFAULT_LEASE_REF}))
_FMT_ARG = (("--format", {"choices": ("json", "agent"), "default": "json"}),)
_REVERIFY_CMDS = {
    "diff_mutation": "ci diff-mutation", "holdout_run": "ci holdout-run",
    "orchestration_plan_dag": "orchestration plan-dag --spec-file <spec.json>", "orchestration_leases": "orchestration leases list",
    "orchestration_self_heal": "orchestration self-heal", "orchestration_entropy_gc": "orchestration entropy-gc",
    "orchestration_emit_event": "orchestration emit-event --kind <kind>",
}

def _emit(payload: dict[str, Any], fmt: str, rule_id: str, *, summary: str = "", repair_hint: str = "", fix_pattern: str = "") -> None:
    if fmt != "agent":
        print(json.dumps(payload, indent=2, ensure_ascii=False)); return
    if payload.get("ok"):
        print(f"[ai-devkit {rule_id}] PASS: {summary or payload.get('action') or payload.get('status') or 'ok'}"); return
    if repair_hint:
        print(repair_hint); return
    why = payload.get("error") or payload.get("errors") or payload.get("conflicts") or payload.get("action") or payload.get("status") or "command failed"
    rcmd = f"python3 -m ai_devkit {_REVERIFY_CMDS.get(rule_id, 'gates')} --format agent"
    print(f"[AGENT_REPAIR]\nrule_id: {rule_id}\nwhy: {why}\nexact_fix_pattern: {fix_pattern or 'Inspect JSON output and fix the reported contract/policy error.'}\nreverify_cmd: {rcmd}")

def _fail(err: str, fmt: str, rule_id: str, code: int = 2) -> int:
    _emit({"ok": False, "error": err}, fmt, rule_id); return code

def _split_csv(values: list[str] | None) -> list[str]:
    return [s for raw in (values or ()) for part in str(raw).split(",") if (s := part.strip())]

def _str_list(val: Any, field: str) -> tuple[list[str], str]:
    return ([], "") if val is None else ((list(val), "") if (isinstance(val, list) and all(isinstance(x, str) for x in val)) else ([], f"{field}_must_be_string_list"))

def _mount(parent: Any, specs: tuple[tuple[str, str, Callable[[argparse.Namespace], int], tuple[tuple[str, dict[str, Any]], ...]], ...]) -> None:
    for name, help_text, fn, arg_specs in specs:
        p = parent.add_parser(name, help=help_text)
        for flags, kw in arg_specs: p.add_argument(*flags.split(","), **kw)
        p.set_defaults(func=fn)


@contextmanager
def _open_lease_store(cfg: Any, kind: str, lease_file: str, lease_ref: str, *, dry_run: bool = False) -> Iterator[LeaseStore]:
    p = Path(lease_file)
    path = p if p.is_absolute() else (cfg.repo_root / p)
    if not dry_run:
        yield FileLeaseStore(path) if kind == "file" else GitRefLeaseStore(cfg.repo_root, ref_name=lease_ref)
        return
    with tempfile.TemporaryDirectory(prefix="ai-devkit-lease-dry-") as tmp:
        snap = FileLeaseStore(Path(tmp) / "leases.json")
        now_ts = int(time.time())
        if kind == "file":
            try: raw = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
            except (OSError, json.JSONDecodeError): raw = {}
            active = list(_prune_expired(raw if isinstance(raw, dict) else {}, now_ts).values())
        else:
            active = GitRefLeaseStore(cfg.repo_root, ref_name=lease_ref).list_active(now=now_ts)
        for lease in active: snap.acquire(lease, now=now_ts)
        yield snap

def _validate_diff_paths(repo_root: Path, diff_text: str) -> str:
    root_res = repo_root.resolve()
    for line in str(diff_text or "").splitlines():
        if not line.startswith("+++ ") or (target := line[4:].strip()) == "/dev/null": continue
        raw = (target[2:] if target.startswith("b/") else target).replace("\\", "/")
        if not raw or raw.startswith("/") or re.match(r"^[A-Za-z]:", raw) or ".." in raw.split("/") or not (root_res / raw).resolve().is_relative_to(root_res):
            return f"unsafe_diff_path:{raw}"
    return ""

def _read_git_diff(repo_root: Path, base_ref: str, default_branch: str) -> tuple[bool, str, str]:
    for ref in ([base_ref] if base_ref else [f"origin/{default_branch}", "HEAD~1", "HEAD"]):
        if not ref: continue
        if subprocess.run(["git", "-C", str(repo_root), "cat-file", "-e", f"{ref}^{{commit}}"], capture_output=True).returncode != 0:
            if base_ref: return False, "", f"base ref not found: {base_ref}"
            continue
        proc = subprocess.run(["git", "-C", str(repo_root), "diff", "-U0", "HEAD" if ref == "HEAD" else f"{ref}...HEAD"], capture_output=True, text=True)
        if proc.returncode == 0: return True, proc.stdout, ""
    return False, "", "unable to compute git diff"

def _load_json_dict(raw: str, err_prefix: str) -> tuple[dict[str, Any] | None, str]:
    try: data = json.loads(raw or "{}")
    except json.JSONDecodeError as exc: return None, f"{err_prefix}: {exc}"
    return (data, "") if isinstance(data, dict) else (None, f"{err_prefix}_must_be_object")


def register_ci_l4_subcommands(csub: argparse._SubParsersAction[argparse.ArgumentParser], load_cfg_fn: Callable[[argparse.Namespace], Any]) -> None:
    def _cmd_diff_mutation(args: argparse.Namespace) -> int:
        cfg = load_cfg_fn(args)
        if args.diff_file:
            dp = Path(args.diff_file)
            if not dp.is_file(): return _fail(f"diff file not found: {dp}", args.format, "diff_mutation")
            try: diff_text = dp.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc: return _fail(f"invalid_diff_file: {exc}", args.format, "diff_mutation")
        else:
            ok, diff_text, err = _read_git_diff(cfg.repo_root, args.base_ref, cfg.default_branch)
            if not ok: return _fail(err, args.format, "diff_mutation")
        if unsafe := _validate_diff_paths(cfg.repo_root, diff_text): return _fail(unsafe, args.format, "diff_mutation")
        changed = diff_mutation.parse_diff_changed_lines(diff_text)
        mutants = diff_mutation.discover_diff_mutants(cfg.repo_root, changed, max_mutants=args.max_mutants)
        if args.dry_run:
            _emit({"ok": True, "dry_run": True, "changed_files": sorted(changed), "total_mutants": len(mutants), "mutants": [{"mutant_id": m.mutant_id, "rel_path": m.rel_path, "func_name": m.func_name, "lineno": m.lineno, "operator": m.operator} for m in mutants]}, args.format, "diff_mutation", summary=f"dry-run {len(mutants)} mutant(s) across {len(changed)} file(s)")
            return 0
        raw_cmd = args.test_cmd or cfg.ci_test_command
        try: cmd = shlex.split(raw_cmd) if raw_cmd else [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-q"]
        except ValueError as exc: return _fail(f"invalid_test_cmd: {exc}", args.format, "diff_mutation")
        rep = diff_mutation.run_diff_mutation_check(cfg.repo_root, mutants, cmd, min_kill_rate_pct=args.min_kill_rate, total_timeout_seconds=args.timeout, per_mutant_timeout_seconds=args.per_mutant_timeout)
        _emit(dataclasses.asdict(rep), args.format, "diff_mutation", summary=f"kill_rate={rep.kill_rate_pct}% ({rep.killed}/{rep.total_mutants} killed)", repair_hint=rep.repair_hint)
        return 0 if rep.ok else 1

    def _cmd_holdout_run(args: argparse.Namespace) -> int:
        cfg = load_cfg_fn(args)
        merged: dict[str, Any] = dict(getattr(cfg, "acceptance_holdout", None) or {})
        if args.config_json:
            override, err = _load_json_dict(args.config_json, "invalid_config_json")
            if err or override is None: return _fail(err, args.format, "holdout_run")
            merged.update(override)
        for key, val in (("repo", args.holdout_repo), ("ref", args.ref), ("mount_path", args.mount_path), ("runner", args.runner)):
            if val: merged[key] = val
        if args.timeout > 0: merged["timeout_seconds"] = args.timeout
        if args.enable: merged["enabled"] = True
        try: hcfg = holdout_runner.parse_holdout_config(merged)
        except (ValueError, TypeError) as exc: return _fail(f"invalid_holdout_config: {exc}", args.format, "holdout_run")
        res = holdout_runner.run_holdout_acceptance(cfg.repo_root, hcfg, token=(os.environ.get(args.token_env, "") if args.token_env else ""), git_host=args.git_host, allow_local_repo=args.allow_local_repo, skip_checkout=args.skip_checkout)
        _emit(res.to_dict(), args.format, "holdout_run", summary=f"status={res.status} repo={res.repo or 'none'} duration={res.duration_s}s", fix_pattern="Fix the failing out-of-repo holdout contract check or holdout configuration.")
        return 0 if res.ok else 1

    _mount(csub, (
        ("diff-mutation", "Run lightweight diff-scoped AST mutation check (<=12 mutants)", _cmd_diff_mutation, (
            ("--base-ref,--base", {"dest": "base_ref", "default": ""}), ("--diff-file", {"default": ""}), ("--test-cmd", {"default": ""}),
            ("--max-mutants", {"type": int, "default": diff_mutation.HARD_MAX_MUTANTS}), ("--min-kill-rate", {"type": float, "default": 60.0}),
            ("--timeout", {"type": float, "default": diff_mutation.HARD_MAX_TIMEOUT_SECONDS}), ("--per-mutant-timeout", {"type": float, "default": 20.0}), ("--dry-run", {"action": "store_true"}), *_FMT_ARG,
        )),
        ("holdout-run", "Run isolated out-of-repo Holdout Scenarios acceptance suite", _cmd_holdout_run, (
            ("--config-json", {"default": ""}), ("--holdout-repo,--repo-url", {"dest": "holdout_repo", "default": ""}), ("--ref", {"default": ""}),
            ("--mount-path", {"default": ""}), ("--runner", {"choices": ("", "python", "unittest", "custom"), "default": ""}), ("--timeout", {"type": int, "default": 0}),
            ("--enable", {"action": "store_true"}), ("--token-env", {"default": "HOLDOUT_READ_TOKEN"}), ("--git-host", {"default": "https://github.com"}),
            ("--allow-local-repo", {"action": "store_true"}), ("--skip-checkout", {"action": "store_true"}), *_FMT_ARG,
        )),
    ))


def register_orchestration_subcommands(sub: argparse._SubParsersAction[argparse.ArgumentParser], load_cfg_fn: Callable[[argparse.Namespace], Any]) -> None:
    def _cmd_plan_dag(args: argparse.Namespace) -> int:
        cfg = load_cfg_fn(args)
        try:
            raw = json.loads(Path(args.spec_file).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            return _fail(f"invalid_spec_file: {exc}", args.format, "orchestration_plan_dag")
        if isinstance(raw, list):
            raw_cards, meta = raw, {}
        elif isinstance(raw, dict) and isinstance(raw.get("cards"), list):
            raw_cards, meta = raw["cards"], raw
        else:
            return _fail("spec_file_must_be_list_or_cards_object", args.format, "orchestration_plan_dag")
        if not isinstance(meta.get("spec_approved", False), bool): return _fail("spec_approved_must_be_boolean", args.format, "orchestration_plan_dag")
        cards: list[SpecCard] = []
        for idx, it in enumerate(raw_cards):
            if not isinstance(it, dict): return _fail(f"card_{idx}_must_be_object", args.format, "orchestration_plan_dag")
            ap, e1 = _str_list(it.get("allowed_paths"), f"card_{idx}.allowed_paths")
            dp, e2 = _str_list(it.get("depends_on"), f"card_{idx}.depends_on")
            if e1 or e2: return _fail(e1 or e2, args.format, "orchestration_plan_dag")
            cards.append(SpecCard(str(it.get("work_item") or "").strip(), str(it.get("title") or "").strip(), tuple(ap), tuple(dp), str(it.get("spec_id") or ""), str(it.get("skill_fingerprint") or ""), str(it.get("tier") or "Tier-2"), str(it.get("status") or "blocked"), str(it.get("description") or "")))
        if args.validate_only:
            errs = validate_spec_dag(cards)
            _emit({"ok": not errs, "errors": errs, "cards": len(cards)}, args.format, "orchestration_plan_dag", summary=f"validated {len(cards)} card(s)")
            return 0 if not errs else 1
        meta_done, e1 = _str_list(meta.get("completed_items"), "completed_items")
        meta_wip, e2 = _str_list(meta.get("active_wip_paths"), "active_wip_paths")
        meta_pr, e3 = _str_list(meta.get("active_pr_paths"), "active_pr_paths")
        if e1 or e2 or e3: return _fail(e1 or e2 or e3, args.format, "orchestration_plan_dag")
        try:
            with _open_lease_store(cfg, args.lease_store, args.lease_file, args.lease_ref, dry_run=args.dry_run) as store:
                res = plan_dag_dispatch(cards, store, completed_items=[*meta_done, *_split_csv(args.completed)], active_wip_paths=[*meta_wip, *_split_csv(args.active_wip_path)], active_pr_paths=[*meta_pr, *_split_csv(args.active_pr_path)], spec_approved=(bool(args.spec_approved) or meta.get("spec_approved") is True), owner=args.owner, lease_ttl_seconds=args.ttl)
        except (ValueError, RuntimeError, OSError) as exc:
            return _fail(str(exc), args.format, "orchestration_plan_dag")
        if args.dry_run:
            res["dry_run"] = True
        _emit(res, args.format, "orchestration_plan_dag", summary=f"dispatch={len(res.get('dispatch') or ())} blocked={len(res.get('blocked') or ())} deferred={len(res.get('deferred') or ())}")
        return 0 if res.get("ok") else 1

    def _cmd_leases(args: argparse.Namespace) -> int:
        cfg = load_cfg_fn(args)
        try:
            with _open_lease_store(cfg, args.lease_store, args.lease_file, args.lease_ref) as store:
                if args.action == "list":
                    active = [item.to_dict() for item in store.list_active()]
                    _emit({"ok": True, "action": "list", "leases": active, "count": len(active)}, args.format, "orchestration_leases", summary=f"active={len(active)}")
                    return 0
                items = _split_csv(args.work_item)
                if args.action == "acquire":
                    paths = tuple(_split_csv(args.path))
                    if len(items) != 1 or not paths:
                        return _fail("acquire_requires_one_work_item_and_path", args.format, "orchestration_leases")
                    now_ts = int(time.time())
                    ok, conflicts = store.acquire(PathLease(items[0], paths, owner=args.owner, created_at=now_ts, expires_at=(now_ts + max(1, args.ttl) if args.ttl > 0 else 0)), now=now_ts)
                    _emit({"ok": ok, "action": "acquire", "work_item": items[0], "paths": list(paths), "conflicts": conflicts}, args.format, "orchestration_leases", summary=f"acquired {items[0]} ({len(paths)} path(s))")
                    return 0 if ok else 1
                if not items:
                    return _fail("release_requires_work_item", args.format, "orchestration_leases")
                released = release_merged_leases(store, items)
                _emit({"ok": True, "action": "release", "requested": items, "released": released}, args.format, "orchestration_leases", summary=f"released={len(released)}/{len(items)}")
                return 0
        except (ValueError, RuntimeError, OSError) as exc:
            return _fail(str(exc), args.format, "orchestration_leases")

    def _cmd_self_heal(args: argparse.Namespace) -> int:
        cfg = load_cfg_fn(args)
        try:
            trace = Path(args.trace_file).read_text(encoding="utf-8", errors="replace") if args.trace_file else args.trace
            act = triage_main_red(cfg, MainRedFailure(args.commit_sha, args.job_name, trace, tuple(_split_csv(args.changed_path)), args.tier, args.rerun_count, args.hotfix_round, args.run_url), preauthorized_paths=tuple(_split_csv(args.preauthorized_path)), max_hotfix_rounds=args.max_hotfix_rounds)
        except (OSError, ValueError) as exc:
            return _fail(str(exc), args.format, "orchestration_self_heal")
        _emit({"ok": True, **dataclasses.asdict(act), "labels": list(act.labels)}, args.format, "orchestration_self_heal", summary=f"action={act.action} reason={act.reason} freeze={act.freeze_non_hotfix}")
        return 0

    def _cmd_entropy_gc(args: argparse.Namespace) -> int:
        cfg = load_cfg_fn(args)
        policy = EntropyGcPolicy(args.enable_tier1_auto_enqueue, args.weekly_quota, args.max_diff_lines, args.agent)
        if args.verify_enqueue:
            res = verify_gc_enqueue_eligibility(cfg, base_ref=args.base, policy=policy)
            _emit(res, args.format, "orchestration_entropy_gc", summary=f"allow_tier1_enqueue={res['allow_tier1_enqueue']}")
            return 0 if res["ok"] else 1
        try:
            with _open_lease_store(cfg, args.lease_store, args.lease_file, args.lease_ref, dry_run=args.dry_run) as store:
                res = plan_entropy_gc_dispatch(cfg, store, policy=policy, weekly_dispatched=args.weekly_dispatched, active_pr_paths=tuple(_split_csv(args.active_pr_path)), active_wip_paths=tuple(_split_csv(args.active_wip_path)), lease_ttl_seconds=args.ttl)
        except (ValueError, RuntimeError, OSError) as exc:
            return _fail(str(exc), args.format, "orchestration_entropy_gc")
        if "task" in res and hasattr(res["task"], "to_dict"):
            res["task"] = res["task"].to_dict()
        if args.dry_run:
            res["dry_run"] = True
        _emit(res, args.format, "orchestration_entropy_gc", summary=f"action={res.get('action')}")
        return 0 if res.get("ok") else 1

    def _cmd_emit_event(args: argparse.Namespace) -> int:
        cfg = load_cfg_fn(args)
        if args.webhook_url:
            parsed = urllib.parse.urlparse(args.webhook_url)
            if parsed.scheme not in ("http", "https") or not parsed.netloc:
                return _fail("webhook_url_must_be_http_or_https", args.format, "orchestration_emit_event")
        try:
            raw_payload = Path(args.payload_file).read_text(encoding="utf-8") if args.payload_file else args.payload_json
        except (OSError, UnicodeDecodeError) as exc:
            return _fail(f"invalid_payload_file: {exc}", args.format, "orchestration_emit_event")
        data, err = _load_json_dict(raw_payload, "invalid_payload_json")
        if err or data is None:
            return _fail(err, args.format, "orchestration_emit_event")
        repo = args.repo or os.environ.get("GITHUB_REPOSITORY", "") or cfg.github_repo
        secret = os.environ.get(args.secret_env, "") if args.secret_env else ""
        ev = EventEnvelope(args.kind, repo, args.head_sha or os.environ.get("GITHUB_SHA", ""), args.run_url, data)
        headers, body = build_signed_event_request(ev, secret=secret)
        try:
            if args.output_body:
                out_b = Path(args.output_body); out_b.parent.mkdir(parents=True, exist_ok=True); out_b.write_bytes(body)
            if args.output_headers:
                out_h = Path(args.output_headers); out_h.parent.mkdir(parents=True, exist_ok=True)
                fd = os.open(out_h, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                if hasattr(os, "fchmod"): os.fchmod(fd, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as fh: fh.write("".join(f"{k}: {v}\n" for k, v in headers.items()))
        except OSError as exc:
            return _fail(f"output_write_error: {exc}", args.format, "orchestration_emit_event")
        res: dict[str, Any] = {"ok": True, "schema": ev.schema, "kind": ev.kind, "repo": repo, "signed": bool(secret), "timestamp": headers["X-DevKit-Timestamp"], "headers": headers, "event": ev.to_dict()}
        if args.webhook_url and not args.dry_run:
            try:
                with urllib.request.urlopen(urllib.request.Request(args.webhook_url, data=body, method="POST", headers=headers), timeout=15) as resp: res["http_status"] = int(resp.status)
            except urllib.error.HTTPError as exc: return _fail(f"webhook_http_{exc.code}", args.format, "orchestration_emit_event", code=1)
            except Exception as exc: return _fail(f"webhook_error:{type(exc).__name__}", args.format, "orchestration_emit_event", code=1)
        if args.dry_run: res["dry_run"] = True
        _emit(res, args.format, "orchestration_emit_event", summary=f"kind={ev.kind} signed={bool(secret)}")
        return 0

    osub = sub.add_parser("orchestration", help="L4 Spec-DAG planner, path leases, self-heal triage & event emitter").add_subparsers(dest="orch_cmd", required=True)
    _mount(osub, (
        ("plan-dag", "Validate Spec-First DAG and plan lease-aware dispatch", _cmd_plan_dag, (
            ("--spec-file", {"required": True}), ("--spec-approved", {"action": "store_true"}), ("--completed", {"action": "append", "default": []}),
            ("--active-wip-path", {"action": "append", "default": []}), ("--active-pr-path", {"action": "append", "default": []}), ("--owner", {"default": "dispatcher"}),
            ("--ttl", {"type": int, "default": 3600}), ("--validate-only", {"action": "store_true"}), ("--dry-run", {"action": "store_true"}), *_LEASE_ARGS, *_FMT_ARG,
        )),
        ("leases", "Inspect, acquire, or release path-level dispatch leases", _cmd_leases, (
            ("action", {"choices": ("list", "acquire", "release")}), ("--work-item", {"action": "append", "default": []}),
            ("--path", {"action": "append", "default": []}), ("--owner", {"default": "cli"}), ("--ttl", {"type": int, "default": 3600}), *_LEASE_ARGS, *_FMT_ARG,
        )),
        ("self-heal", "Classify a main-branch CI failure into bounded triage action", _cmd_self_heal, (
            ("--commit-sha", {"default": ""}), ("--job-name", {"default": "ci"}), ("--trace", {"default": ""}), ("--trace-file", {"default": ""}),
            ("--changed-path", {"action": "append", "default": []}), ("--preauthorized-path", {"action": "append", "default": []}), ("--tier", {"choices": ("Tier-1", "Tier-2", "Tier-3"), "default": "Tier-2"}),
            ("--rerun-count", {"type": int, "default": 0}), ("--hotfix-round", {"type": int, "default": 0}), ("--max-hotfix-rounds", {"type": int, "default": 2}), ("--run-url", {"default": ""}), *_FMT_ARG,
        )),
        ("entropy-gc", "Plan next lease-guarded Entropy GC task or verify Tier-1 enqueue", _cmd_entropy_gc, (
            ("--verify-enqueue", {"action": "store_true"}), ("--base", {"default": "origin/main"}), ("--weekly-quota", {"type": int, "default": 2}),
            ("--weekly-dispatched", {"type": int, "default": 0}), ("--max-diff-lines", {"type": int, "default": 200}), ("--agent", {"default": "entropy-gc-bot"}),
            ("--enable-tier1-auto-enqueue", {"action": "store_true"}), ("--active-pr-path", {"action": "append", "default": []}), ("--active-wip-path", {"action": "append", "default": []}),
            ("--ttl", {"type": int, "default": 3600}), ("--dry-run", {"action": "store_true"}), *_LEASE_ARGS, *_FMT_ARG,
        )),
        ("emit-event", "Emit HMAC-SHA256 signed devkit.event/v1 envelope", _cmd_emit_event, (
            ("--kind", {"required": True}), ("--repo", {"default": ""}), ("--head-sha", {"default": ""}), ("--run-url", {"default": ""}),
            ("--payload-json", {"default": "{}"}), ("--payload-file", {"default": ""}), ("--secret-env", {"default": "MULTICA_TRIAGE_WEBHOOK_SECRET"}),
            ("--output-body", {"default": ""}), ("--output-headers", {"default": ""}), ("--webhook-url", {"default": ""}), ("--dry-run", {"action": "store_true"}), *_FMT_ARG,
        )),
    ))
