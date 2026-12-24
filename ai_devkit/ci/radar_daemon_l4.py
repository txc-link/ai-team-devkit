"""Opt-in L4 daemon sub-loops: heterogeneous review_loop, main-red self_heal & Entropy GC."""
from __future__ import annotations

from contextlib import contextmanager
import base64, dataclasses, datetime as dt, json, math, os, re, subprocess, tempfile, time, urllib.parse
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping, Sequence

from ..config import DevKitConfig
from ..gates.two_team_sod import TRAILER_REVIEWED_SHA_RE, TRAILER_REVIEWER_RE, clean_meta_value, extract_commit_author_models, is_placeholder, model_families, sha_matches
from ..orchestration.contracts import TaskSpec
from ..orchestration.dispatcher import OrchestrationAdapter, build_dispatcher
from ..orchestration.entropy_loop import EntropyGcPolicy, plan_entropy_gc_dispatch
from ..orchestration.leases import FileLeaseStore, _prune_expired, normalize_lease_path
from ..orchestration.policy import BotEntry, resolve_families
from ..orchestration.review_loop import PrReviewContext, dispatch_review_loop_step, plan_review_action
from ..orchestration.self_heal import MainRedFailure, triage_main_red
from ..tier_policy import classify_files_tier
from .mq_safety import create_revert_pr, create_revert_pr_github

_MAX_STATE_KEYS = 200
_SHA_RE = re.compile(r"^[0-9a-f]{7,40}$", re.I)
def _repo_slug_dir(repo: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", repo.strip().strip("/").replace("/", "__"))
def _safe_int(val: Any, default: int = 0) -> int:
    if isinstance(val, bool) or val is None: return default
    try: return int(val) if not isinstance(val, float) or math.isfinite(val) else default
    except (ValueError, TypeError, OverflowError): return default
def _safe_float(val: Any, default: float = 0.0) -> float:
    if isinstance(val, bool) or val is None: return default
    try: f = float(val); return f if math.isfinite(f) else default
    except (ValueError, TypeError, OverflowError): return default
def parse_review_bots(raw_json: str, cfg: DevKitConfig | None = None) -> tuple[BotEntry, ...]:
    """Parse `RADAR_REVIEW_BOTS` JSON list or synthesize fallback entries from `review_bot_routing`."""
    text = str(raw_json or "").strip()
    if text:
        try: loaded = json.loads(text)
        except json.JSONDecodeError as exc: raise ValueError(f"Invalid RADAR_REVIEW_BOTS JSON: {exc}") from exc
        if not isinstance(loaded, list): raise ValueError("RADAR_REVIEW_BOTS must be a JSON array")
        out: list[BotEntry] = []
        for idx, item in enumerate(loaded):
            if not isinstance(item, dict): raise ValueError(f"RADAR_REVIEW_BOTS[{idx}] must be an object")
            name, model, role, runtime = str(item.get("name") or "").strip(), str(item.get("model") or "").strip(), str(item.get("role") or "reviewer").strip().lower(), str(item.get("runtime") or "").strip()
            if not (name and model and role): raise ValueError(f"RADAR_REVIEW_BOTS[{idx}] requires non-empty name, model, and role")
            out.append(BotEntry(name=name, model=model, role=role, runtime=runtime))
        return tuple(out)
    if cfg is None: return ()
    entries = [BotEntry(str(agent).strip(), fam, role=r) for key, agent in sorted((getattr(cfg, "review_bot_routing", None) or {}).items()) if (fam := key.split(":", 1)[1].strip() if key.lower().startswith("bot:") else key.strip()) and str(agent).strip() for r in ("reviewer", "fixer")]
    return tuple(entries)
def parse_preauthorized_paths(raw: str) -> tuple[str, ...]:
    """Parse comma-separated preauthorized hotfix paths, rejecting traversal and universal wildcards."""
    out: list[str] = []
    for part in str(raw or "").split(","):
        if not part.strip(): continue
        norm = normalize_lease_path(part)
        parts = [p for p in norm.split("/") if p]
        while parts and parts[-1] in ("*", "**"): parts.pop()
        if not parts or "/".join(parts) == ".": raise ValueError(f"wildcard_preauthorized_path_forbidden:{part.strip()}")
        if norm not in out: out.append(norm)
    return tuple(out)
def _default_state() -> dict[str, Any]:
    return {"review_active": {}, "self_heal_seen": {}, "entropy": {"week": "", "weekly_dispatched": 0, "dispatched_keys": [], "last_run_ts": 0.0}}
def _load_l4_state(path: Path) -> dict[str, Any]:
    try: raw = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    except (OSError, ValueError): return _default_state()
    if not isinstance(raw, dict): return _default_state()
    ra, sh, ent = raw.get("review_active"), raw.get("self_heal_seen"), raw.get("entropy") if isinstance(raw.get("entropy"), dict) else {}
    return {
        "review_active": {str(k): v for k, v in ra.items() if isinstance(v, dict)} if isinstance(ra, dict) else {},
        "self_heal_seen": {str(k): v for k, v in sh.items() if isinstance(v, dict)} if isinstance(sh, dict) else {},
        "entropy": {"week": str(ent.get("week") or ""), "weekly_dispatched": _safe_int(ent.get("weekly_dispatched")), "dispatched_keys": [str(k) for k in (ent.get("dispatched_keys") or []) if str(k)] if isinstance(ent.get("dispatched_keys"), list) else [], "last_run_ts": _safe_float(ent.get("last_run_ts"))},
    }
def _save_l4_state(path: Path, state: dict[str, Any]) -> None:
    for key in ("review_active", "self_heal_seen"):
        bucket = state.get(key)
        if isinstance(bucket, dict) and len(bucket) > _MAX_STATE_KEYS:
            ranked = sorted(bucket.items(), key=lambda kv: _safe_int(kv[1].get("updated_at") if isinstance(kv[1], dict) else 0))
            state[key] = dict(ranked[-_MAX_STATE_KEYS:])
    ent = state.get("entropy")
    if isinstance(ent, dict) and isinstance(ent.get("dispatched_keys"), list) and len(ent["dispatched_keys"]) > _MAX_STATE_KEYS:
        ent["dispatched_keys"] = ent["dispatched_keys"][-_MAX_STATE_KEYS:]
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".l4state.", dir=str(path.parent))
    try:
        if hasattr(os, "fchmod"): os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh: json.dump(state, fh, ensure_ascii=False, sort_keys=True)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp): os.unlink(tmp)
@contextmanager
def _open_gc_lease_store(work_dir: Path, repo: str, *, dry_run: bool, now_ts: int) -> Iterator[FileLeaseStore]:
    path = work_dir / f"leases-{_repo_slug_dir(repo)}.json"
    if not dry_run: yield FileLeaseStore(path); return
    with tempfile.TemporaryDirectory(prefix="radar-l4-gc-") as tmp:
        snap = FileLeaseStore(Path(tmp) / "leases.json")
        try: raw = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
        except (OSError, ValueError): raw = {}
        for lease in _prune_expired(raw if isinstance(raw, dict) else {}, now_ts).values(): snap.acquire(lease, now=now_ts)
        yield snap
def _review_matches_sha(rv: Mapping[str, Any], head_sha: str) -> bool:
    cid = str(rv.get("commit_id") or "").strip()
    if cid and sha_matches(head_sha, cid): return True
    return any(not is_placeholder(m.group(1)) and sha_matches(head_sha, m.group(1)) for m in TRAILER_REVIEWED_SHA_RE.finditer(str(rv.get("body") or "")))
def _resolve_default_branch_sha(cfg: DevKitConfig, client: Any, raw_sha: str) -> str:
    if _SHA_RE.match(raw_sha.strip()): return raw_sha.strip()
    if (cfg.repo_root / ".git").exists():
        proc = subprocess.run(["git", "-C", str(cfg.repo_root), "rev-parse", "HEAD"], capture_output=True, text=True)
        if proc.returncode == 0 and _SHA_RE.match(proc.stdout.strip()): return proc.stdout.strip()
    if hasattr(client, "req") and getattr(client, "repo", ""):
        try:
            if getattr(client, "forge", "") == "gitlab" and hasattr(client, "_p"):
                data = client.req("GET", client._p(f"repository/commits/{urllib.parse.quote(cfg.default_branch, safe='')}"))
                cid = str((data or {}).get("id") or "") if isinstance(data, Mapping) else ""
                if _SHA_RE.match(cid): return cid.strip()
            else:
                data = client.req("GET", f"repos/{client.repo}/commits/{cfg.default_branch}")
                if isinstance(data, Mapping) and _SHA_RE.match(str(data.get("sha") or "")): return str(data["sha"]).strip()
        except Exception: pass
    return ""

def run_review_loop_tick(
    cfg: DevKitConfig, client: Any, *, repo: str, daemon_cfg: Any, state: dict[str, Any],
    adapter: OrchestrationAdapter, open_prs: Sequence[Mapping[str, Any]] | None = None, now_ts: float = 0.0,
) -> list[dict[str, Any]]:
    """Run one cross-vendor review-loop pass without ever writing PR verdicts directly."""
    ts = int(now_ts or time.time())
    bots = parse_review_bots(daemon_cfg.review_bots_json, cfg)
    bot_models = {b.name.strip().lower(): b.model for b in bots}
    trusted = {str(a).strip().lower() for a in (getattr(cfg, "trusted_review_actors", ()) or ()) if str(a).strip()}
    overrides = cfg.review_author_family_overrides
    prs = list(open_prs) if open_prs is not None else client.list_pull_requests(state="open", max_pages=3)
    active_map = state.setdefault("review_active", {})
    outcomes: list[dict[str, Any]] = []
    for raw in prs:
        if raw.get("draft") or str(raw.get("title") or "").strip().lower().startswith(("draft:", "wip:", "[draft]", "[wip]")): continue
        num = int(raw["number"])
        head = raw.get("head") if isinstance(raw.get("head"), Mapping) else {}
        head_sha, head_br = str(head.get("sha") or ""), str(head.get("ref") or "")
        labels = tuple(str((lb.get("name") if isinstance(lb, Mapping) else lb) or "") for lb in (raw.get("labels") or ()))
        author_login = str(((raw.get("user") or {}).get("login")) or "").strip().lower()
        ci_green = str((client.get_commit_check_status(head_sha) if head_sha else {}).get("status") or "").lower() == "success"
        unresolved = sum(1 for th in ((client.list_review_threads(num) if hasattr(client, "list_review_threads") else ()) or ()) if isinstance(th, Mapping) and not th.get("isResolved"))
        files = [str(f) for f in (client.list_pr_files(num) or ())]
        tier = classify_files_tier(files, cfg) if files else "Tier-2"
        commits = client.list_pr_commits(num) if hasattr(client, "list_pr_commits") else []
        authors = extract_commit_author_models([str(((c.get("commit") or {}).get("message")) or c.get("message") or "") for c in (commits or ()) if isinstance(c, Mapping) and len(c.get("parents") or ()) <= 1])
        fam_sets = {frozenset(model_families(a)) for a in authors if model_families(a)}
        author_model, author_fams = (sorted(authors)[0], set(next(iter(fam_sets)))) if len(fam_sets) == 1 else ("", set())
        latest_revs: dict[str, Mapping[str, Any]] = {}
        for rv in (client.list_pr_reviews(num) if hasattr(client, "list_pr_reviews") else ()) or ():
            if not isinstance(rv, Mapping) or str(rv.get("state") or "").upper() not in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED"): continue
            login = str(((rv.get("user") or {}).get("login")) or "").strip().lower()
            if not login or login == author_login or not _review_matches_sha(rv, head_sha): continue
            if login not in latest_revs or str(rv.get("submitted_at") or "") >= str(latest_revs[login].get("submitted_at") or ""): latest_revs[login] = rv
        cr_revs = [r for r in latest_revs.values() if str(r.get("state") or "").upper() == "CHANGES_REQUESTED"]
        def _valid_approver(rv: Mapping[str, Any]) -> bool:
            u = rv.get("user") if isinstance(rv.get("user"), Mapping) else {}
            lg = str(u.get("login") or "").strip().lower()
            if lg in trusted: return True
            m = TRAILER_REVIEWER_RE.search(str(rv.get("body") or ""))
            body_rev = clean_meta_value(m.group(1)) if m else ""
            if body_rev and not is_placeholder(body_rev):
                rf = resolve_families(body_rev, overrides)
                return bool(rf and author_fams and rf.isdisjoint(author_fams))
            if str(u.get("type") or "").lower() != "bot" and not lg.endswith("[bot]"): return True
            mapped = bot_models.get(lg)
            rf = resolve_families(mapped, overrides) if mapped else set()
            return bool(rf and author_fams and rf.isdisjoint(author_fams))
        if unresolved == 0 and not cr_revs and any(str(r.get("state") or "").upper() == "APPROVED" and _valid_approver(r) for r in latest_revs.values()):
            outcomes.append({"pr": num, "action": "noop", "reason": "already_approved"}); continue
        cr_rev = max(cr_revs, key=lambda r: str(r.get("submitted_at") or "")) if cr_revs else None
        verdict, cur_reviewer = ("MINOR_REVISION", "") if cr_rev is not None else ("", "")
        if cr_rev is not None:
            m = TRAILER_REVIEWER_RE.search(str(cr_rev.get("body") or ""))
            val = clean_meta_value(m.group(1)) if m else ""
            cur_reviewer = val if (val and not is_placeholder(val)) else str(((cr_rev.get("user") or {}).get("login")) or "")
        prev = active_map.get(str(num)) if isinstance(active_map.get(str(num)), dict) else {}
        prev_sha, prev_kind = str(prev.get("sha") or ""), str(prev.get("kind") or "review")
        prev_rev_r, prev_fix_r = _safe_int(prev.get("review_rounds")), _safe_int(prev.get("fix_rounds"))
        eff_active_sha = "" if ((bool(verdict) or unresolved > 0) and prev_kind == "review" and prev_sha and sha_matches(head_sha, prev_sha)) else prev_sha
        ctx = PrReviewContext(repo, num, head_sha, head_br, author_model, tier=tier, is_draft=False, ci_green=ci_green, unresolved_threads=unresolved, labels=labels, review_rounds=prev_rev_r, fix_rounds=prev_fix_r, current_reviewer=cur_reviewer, verdict=verdict)
        plan = plan_review_action(ctx, bots=bots, active_review_sha=eff_active_sha, max_repair_rounds=cfg.max_repair_rounds, author_overrides=overrides)
        idemp_key = f"review_loop:{repo}:{num}:{head_sha[:12]}:{plan['action']}"
        if daemon_cfg.dry_run or plan["action"] not in ("dispatch_review", "dispatch_fix"):
            outcomes.append({"pr": num, "idempotency_key": idemp_key, "dry_run": bool(daemon_cfg.dry_run), **plan}); continue
        res = dispatch_review_loop_step(adapter, ctx, bots=bots, active_review_sha=eff_active_sha, max_repair_rounds=cfg.max_repair_rounds, author_overrides=overrides)
        disp = res.get("result")
        if disp is not None and getattr(disp, "ok", False):
            kind_tag = "fix" if plan["action"] == "dispatch_fix" else "review"
            active_map[str(num)] = {"sha": head_sha[:12], "kind": kind_tag, "review_rounds": prev_rev_r + int(kind_tag == "review"), "fix_rounds": prev_fix_r + int(kind_tag == "fix"), "updated_at": ts, "idempotency_key": idemp_key}
        outcomes.append({"pr": num, "idempotency_key": idemp_key, **{k: (dataclasses.asdict(v) if dataclasses.is_dataclass(v) else v) for k, v in res.items()}})
    return outcomes

def run_self_heal_tick(
    cfg: DevKitConfig, client: Any, *, repo: str, daemon_cfg: Any, state: dict[str, Any],
    adapter: OrchestrationAdapter, base_env: Mapping[str, str] | None = None, now_ts: float = 0.0,
) -> dict[str, Any]:
    """Run main-branch red CI triage with single status fetch, real SHA & fail-closed Tier-3."""
    ts = int(now_ts or time.time())
    pipe = client.get_commit_check_status(cfg.default_branch) or {}
    st = str(pipe.get("status") or "").strip().lower()
    if st not in ("failed", "canceled"): return {"main_red": False, "action": "noop"}
    failed_jobs = [j for j in (pipe.get("failed_jobs") or ()) if isinstance(j, Mapping)]
    red_detail = "; ".join(p for p in (f"status={st}", ("jobs=" + ", ".join(str(j.get("name") or "") for j in failed_jobs[:3])) if failed_jobs else "", str(pipe.get("web_url") or "")) if p)
    head_sha = _resolve_default_branch_sha(cfg, client, str(pipe.get("sha") or ""))
    closed = client.list_pull_requests(state="closed", max_pages=1, sort="updated", direction="desc") or []
    merged_prs = [m for m in closed if isinstance(m, Mapping) and m.get("merged_at") and str(((m.get("base") or {}).get("ref")) or "") == cfg.default_branch]
    culprit = next((m for m in merged_prs if head_sha and sha_matches(head_sha, str(m.get("merge_commit_sha") or ""))), None)
    commit_sha = str(culprit["merge_commit_sha"]) if culprit else head_sha
    orig_pr = int(culprit["number"]) if (culprit and culprit.get("number")) else None
    changed_paths = tuple(str(f) for f in (client.list_pr_files(orig_pr) or ())) if orig_pr else ()
    tier = classify_files_tier(list(changed_paths), cfg) if (culprit and changed_paths) else "Tier-3"
    job_name = str(failed_jobs[0].get("name") or "ci") if failed_jobs else "ci"
    trace = f"{red_detail}\n" + "\n".join(f"{j.get('name', '')}: {j.get('conclusion', '')}" for j in failed_jobs)
    seen_map = state.setdefault("self_heal_seen", {})
    seen = seen_map.get(commit_sha) if isinstance(seen_map.get(commit_sha), dict) else {}
    rerun_cnt, hotfix_rnd = _safe_int(seen.get("rerun_count")), _safe_int(seen.get("hotfix_round"))
    triage = triage_main_red(cfg, MainRedFailure(commit_sha, job_name, trace, changed_paths, tier=tier, rerun_count=rerun_cnt, hotfix_round=hotfix_rnd, run_url=str(pipe.get("web_url") or "")), preauthorized_paths=daemon_cfg.self_heal_preauthorized_paths, max_hotfix_rounds=cfg.max_repair_rounds, env=base_env)
    idemp_key = f"self_heal:{repo}:{commit_sha[:12]}:{triage.action}:{rerun_cnt}:{hotfix_rnd}"
    if seen.get("idempotency_key") == idemp_key: return {"main_red": True, "action": "dedup", "triage": triage.action, "idempotency_key": idemp_key}
    if daemon_cfg.dry_run: return {"main_red": True, "dry_run": True, "triage": dataclasses.asdict(triage), "idempotency_key": idemp_key}
    if triage.action == "open_draft_revert":
        is_gitlab = getattr(client, "forge", "github") == "gitlab"
        raw_tok = getattr(client, "token", "")
        if is_gitlab:
            tok = raw_tok.strip() if isinstance(raw_tok, str) and raw_tok.strip() else str((base_env or {}).get("AI_DEVKIT_GITLAB_TOKEN") or (base_env or {}).get("GITLAB_TOKEN") or "").strip()
            git_env = {k: v for k, v in (base_env if base_env is not None else os.environ).items() if k not in ("GITLAB_TOKEN", "AI_DEVKIT_GITLAB_TOKEN", "CI_JOB_TOKEN")} | {"GIT_TERMINAL_PROMPT": "0"}
            api_base = str(getattr(daemon_cfg, "gitlab_api_url", "") or getattr(client, "api_url", "") or "").rstrip("/")
            srv = str(getattr(daemon_cfg, "gitlab_server_url", "") or re.sub(r"/api/v4/?$", "", api_base)).rstrip("/")
            if tok and srv:
                b64 = base64.b64encode(f"oauth2:{tok}".encode("ascii")).decode("ascii")
                git_env.update({"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": f"http.{srv}/.extraheader", "GIT_CONFIG_VALUE_0": f"AUTHORIZATION: basic {b64}"})
        else:
            tok = raw_tok.strip() if isinstance(raw_tok, str) and raw_tok.strip() else str((base_env or {}).get("GITHUB_TOKEN") or (base_env or {}).get("GH_TOKEN") or "").strip()
            git_env = {k: v for k, v in (base_env if base_env is not None else os.environ).items() if k not in ("GH_TOKEN", "GITHUB_TOKEN")} | {"GIT_TERMINAL_PROMPT": "0"}
            if tok:
                srv, b64 = str(getattr(daemon_cfg, "github_server_url", "") or "https://github.com").rstrip("/"), base64.b64encode(f"x-access-token:{tok}".encode("ascii")).decode("ascii")
                git_env.update({"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": f"http.{srv}/.extraheader", "GIT_CONFIG_VALUE_0": f"AUTHORIZATION: basic {b64}"})
        rev_fn = create_revert_pr if is_gitlab else create_revert_pr_github
        rev = rev_fn(cfg, client, merge_commit_sha=commit_sha, original_pr_number=orig_pr, reason=red_detail, draft=True, add_revert_label=True, dry_run=False, git_env=git_env)
        if rev.get("ok"): seen_map[commit_sha] = {"idempotency_key": idemp_key, "rerun_count": rerun_cnt, "hotfix_round": hotfix_rnd, "action": triage.action, "updated_at": ts}
        return {"main_red": True, "ok": bool(rev.get("ok")), "triage": triage.action, "idempotency_key": idemp_key, "revert_pr": rev}
    if triage.action == "escalate_human":
        if getattr(adapter, "backend_name", "") == "multica":
            disp = adapter.submit(TaskSpec(task_id=idemp_key, kind="self_heal_escalate_human", repo=repo, ref=cfg.default_branch, title=f"[Human Required] {cfg.default_branch} CI red ({commit_sha[:8] or 'unknown'})", description=f"reason={triage.reason} detail={triage.detail}\n{red_detail}", agent="", priority="urgent"))
            ok, out_extra = disp.ok, {"dispatch": dataclasses.asdict(disp)}
        elif hasattr(client, "create_or_find_issue"):
            ok, out_extra = True, {"issue": client.create_or_find_issue(title=f"[Human Required] {cfg.default_branch} CI red ({commit_sha[:8] or 'unknown'})", body=f"<!-- {idemp_key} -->\nreason={triage.reason} detail={triage.detail}\n{red_detail}", labels=["tier:3"], dedup_marker=f"<!-- {idemp_key} -->")}
        else: ok, out_extra = True, {"action": "escalated_log_only"}
        if ok: seen_map[commit_sha] = {"idempotency_key": idemp_key, "rerun_count": rerun_cnt, "hotfix_round": hotfix_rnd, "action": triage.action, "updated_at": ts}
        return {"main_red": True, "ok": ok, "triage": triage.action, "idempotency_key": idemp_key, **out_extra}
    disp = adapter.submit(TaskSpec(task_id=idemp_key, kind=f"self_heal_{triage.action}", repo=repo, ref=cfg.default_branch, title=f"[Self-Heal:{triage.action}] {cfg.default_branch} ({commit_sha[:8]})", description=f"reason={triage.reason} detail={triage.detail}\n{red_detail}", priority="urgent"))
    if disp.ok: seen_map[commit_sha] = {"idempotency_key": idemp_key, "rerun_count": rerun_cnt + int(triage.action == "rerun_once"), "hotfix_round": hotfix_rnd + int(triage.action == "dispatch_hotfix"), "action": triage.action, "updated_at": ts}
    return {"main_red": True, "ok": disp.ok, "triage": triage.action, "idempotency_key": idemp_key, "dispatch": dataclasses.asdict(disp)}

def run_entropy_loop_tick(
    cfg: DevKitConfig, client: Any, *, repo: str, daemon_cfg: Any, state: dict[str, Any],
    adapter: OrchestrationAdapter, open_prs: Sequence[Mapping[str, Any]] | None = None, base_env: Mapping[str, str] | None = None, now_ts: float = 0.0,
) -> dict[str, Any]:
    """Run periodic lease-guarded Entropy GC planning with weekly quota and idempotency."""
    ts = float(now_ts or time.time())
    ent = state.setdefault("entropy", {"week": "", "weekly_dispatched": 0, "dispatched_keys": [], "last_run_ts": 0.0})
    last_ts = _safe_float(ent.get("last_run_ts"))
    if last_ts > 0 and (ts - last_ts) < daemon_cfg.entropy_interval_seconds:
        return {"ok": True, "action": "throttled", "next_in_seconds": int(daemon_cfg.entropy_interval_seconds - (ts - last_ts))}
    week = dt.datetime.fromtimestamp(ts, tz=dt.timezone.utc).strftime("%G-W%V")
    if ent.get("week") != week: ent["week"], ent["weekly_dispatched"], ent["dispatched_keys"] = week, 0, []
    prs = list(open_prs) if open_prs is not None else client.list_pull_requests(state="open", max_pages=3)
    active_paths = [str(f) for raw in prs for f in (client.list_pr_files(int(raw["number"])) or ())]
    policy = EntropyGcPolicy(daemon_cfg.entropy_tier1_auto_enqueue, daemon_cfg.entropy_weekly_quota, cfg.max_gc_diff_lines)
    with _open_gc_lease_store(daemon_cfg.work_dir, repo, dry_run=daemon_cfg.dry_run, now_ts=int(ts)) as store:
        plan = plan_entropy_gc_dispatch(cfg, store, policy=policy, weekly_dispatched=_safe_int(ent.get("weekly_dispatched")), active_pr_paths=active_paths, env=base_env, now=int(ts))
        if plan.get("action") != "dispatch":
            if not daemon_cfg.dry_run: ent["last_run_ts"] = ts
            return dict(plan)
        task: TaskSpec = plan["task"]
        idemp_key = f"entropy_gc:{repo}:{week}:{task.task_id}"
        if idemp_key in (ent.get("dispatched_keys") or []):
            if not daemon_cfg.dry_run: store.release(task.task_id); ent["last_run_ts"] = ts
            return {"ok": True, "action": "dedup", "idempotency_key": idemp_key}
        if daemon_cfg.dry_run: return {"ok": True, "action": "dry_run", "idempotency_key": idemp_key, "task": task.to_dict(), "auto_enqueue_tier1": bool(plan["auto_enqueue_tier1"])}
        disp = adapter.submit(task)
        if not disp.ok: store.release(task.task_id); return {"ok": False, "action": "dispatch_failed", "idempotency_key": idemp_key, "dispatch": dataclasses.asdict(disp)}
        ent["weekly_dispatched"] = _safe_int(ent.get("weekly_dispatched")) + 1
        ent.setdefault("dispatched_keys", []).append(idemp_key); ent["last_run_ts"] = ts
        return {"ok": True, "action": "dispatched", "idempotency_key": idemp_key, "task": task.to_dict(), "auto_enqueue_tier1": bool(plan["auto_enqueue_tier1"]), "dispatch": dataclasses.asdict(disp)}

def run_repo_l4_loops(
    cfg: DevKitConfig, client: Any, *, repo: str, daemon_cfg: Any, base_env: Mapping[str, str] | None = None,
    adapter_factory: Callable[[DevKitConfig, Mapping[str, str]], OrchestrationAdapter] | None = None, now_fn: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Execute each enabled L4 sub-loop in isolation and persist state in a finally block."""
    state_path = daemon_cfg.work_dir / f"l4-state-{_repo_slug_dir(repo)}.json"
    state = _load_l4_state(state_path)
    eff_env, out = dict(base_env or {}), {}
    adapter = adapter_factory(cfg, eff_env) if adapter_factory else build_dispatcher(cfg, env=eff_env)
    ts = float(now_fn())
    try:
        try: open_prs = client.list_pull_requests(state="open", max_pages=3) if (daemon_cfg.enable_review_loop or daemon_cfg.enable_entropy_loop) else None
        except Exception as exc: open_prs = None; pr_err = f"{type(exc).__name__}: {exc}"
        else: pr_err = ""
        for flag, name, fn in (
            (daemon_cfg.enable_review_loop, "review_loop", lambda: (_ for _ in ()).throw(RuntimeError(pr_err)) if pr_err else run_review_loop_tick(cfg, client, repo=repo, daemon_cfg=daemon_cfg, state=state, adapter=adapter, open_prs=open_prs, now_ts=ts)),
            (daemon_cfg.enable_self_heal, "self_heal", lambda: run_self_heal_tick(cfg, client, repo=repo, daemon_cfg=daemon_cfg, state=state, adapter=adapter, base_env=eff_env, now_ts=ts)),
            (daemon_cfg.enable_entropy_loop, "entropy_loop", lambda: (_ for _ in ()).throw(RuntimeError(pr_err)) if pr_err else run_entropy_loop_tick(cfg, client, repo=repo, daemon_cfg=daemon_cfg, state=state, adapter=adapter, open_prs=open_prs, base_env=eff_env, now_ts=ts)),
        ):
            if not flag: continue
            try: out[name] = fn()
            except Exception as exc: out[name] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    finally:
        if not daemon_cfg.dry_run: _save_l4_state(state_path, state)
    return out
