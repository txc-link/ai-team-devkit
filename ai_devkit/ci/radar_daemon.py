"""Persistent multi-repo GitHub PR Radar daemon with App short tokens, ETag caching & Multica reconciliation."""
from __future__ import annotations

import base64
from dataclasses import dataclass
import datetime as dt
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from typing import Any, Callable, Mapping

from ..config import DevKitConfig, load_config
from ..forge.github import GitHubClient
from ..forge.github_app import (
    mint_installation_token,
    parse_iso_epoch,
    resolve_github_app_credentials,
)
from . import github_merge_queue, multica_notify, radar_daemon_l4, review_fix_dispatch

DEFAULT_WORK_DIR = Path("/tmp/radar")
DEFAULT_FALLBACK_PAT_FILE = Path("/run/secrets/agent/gh_token")
DEFAULT_MULTICA_TOKEN_FILE = Path("/run/secrets/agent/multica_pat")
DEFAULT_LOCAL_FIX_SCRIPT = "tools/ci/review_fix_dispatch.py"
DEFAULT_POLL_SECONDS = 60
MIN_POLL_SECONDS = 15
DEFAULT_RECONCILE_SECONDS = 300
MIN_RECONCILE_SECONDS = 60
TOKEN_REFRESH_MARGIN_SECONDS = 600
REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")
_TRUTHY = frozenset({"1", "true", "yes", "on"})


def _is_truthy(raw: str | None, *, default: bool = False) -> bool:
    val = str(raw if raw is not None else "").strip().lower()
    if not val:
        return default
    return val in _TRUTHY


def _parse_clamped_int(raw: str | int | None, *, default: int, minimum: int) -> int:
    if raw is None or str(raw).strip() == "":
        return max(minimum, default)
    return max(minimum, int(raw))


@dataclass(frozen=True)
class RadarDaemonConfig:
    """Runtime settings for the multi-repo GitHub PR Radar daemon."""

    repos: tuple[str, ...]
    work_dir: Path = DEFAULT_WORK_DIR
    poll_seconds: int = DEFAULT_POLL_SECONDS
    reconcile_seconds: int = DEFAULT_RECONCILE_SECONDS
    github_app_scope: str = "radar"
    github_api_url: str = "https://api.github.com"
    github_server_url: str = "https://github.com"
    default_branch: str = "main"
    fallback_pat_file: Path = DEFAULT_FALLBACK_PAT_FILE
    multica_token_file: Path = DEFAULT_MULTICA_TOKEN_FILE
    enable_local_fix_dispatch: bool = True
    local_fix_dispatch_script: str = DEFAULT_LOCAL_FIX_SCRIPT
    dispatch_fixes: bool = True
    reconcile_board: bool = True
    dry_run: bool = False
    enable_review_loop: bool = False
    enable_self_heal: bool = False
    enable_entropy_loop: bool = False
    review_bots_json: str = ""
    self_heal_preauthorized_paths: tuple[str, ...] = ()
    entropy_interval_seconds: int = 3600
    entropy_weekly_quota: int = 2
    entropy_tier1_auto_enqueue: bool = False


def parse_repos(raw: str) -> tuple[str, ...]:
    """Parse, deduplicate, and validate comma-separated `owner/repo` slugs."""
    seen: set[str] = set()
    out: list[str] = []
    for part in str(raw or "").split(","):
        slug = part.strip()
        if not slug:
            continue
        if not REPO_SLUG_RE.match(slug):
            raise ValueError(f"Invalid repository slug '{slug}'; expected 'owner/repo'")
        key = slug.lower()
        if key not in seen:
            seen.add(key)
            out.append(slug)
    return tuple(out)


def load_daemon_config(
    env: Mapping[str, str] | None = None,
    *,
    repos: str | None = None,
    work_dir: str | Path | None = None,
    poll_seconds: int | None = None,
    reconcile_seconds: int | None = None,
    github_app_scope: str | None = None,
    github_api_url: str | None = None,
    github_server_url: str | None = None,
    default_branch: str | None = None,
    fallback_pat_file: str | Path | None = None,
    multica_token_file: str | Path | None = None,
    enable_local_fix_dispatch: bool | None = None,
    local_fix_dispatch_script: str | None = None,
    dispatch_fixes: bool = True,
    reconcile_board: bool = True,
    dry_run: bool = False,
    enable_review_loop: bool | None = None,
    enable_self_heal: bool | None = None,
    enable_entropy_loop: bool | None = None,
    review_bots_json: str | None = None,
    self_heal_preauthorized_paths: str | None = None,
    entropy_interval_seconds: int | None = None,
    entropy_weekly_quota: int | None = None,
    entropy_tier1_auto_enqueue: bool | None = None,
) -> RadarDaemonConfig:
    """Build `RadarDaemonConfig` from environment variables with optional CLI overrides."""
    src = env if env is not None else os.environ
    raw_repos = repos if repos is not None else str(src.get("RADAR_REPOS") or "")
    parsed_repos = parse_repos(raw_repos)
    wd = Path(work_dir) if work_dir is not None else Path(str(src.get("RADAR_WORK_DIR") or DEFAULT_WORK_DIR))
    poll = _parse_clamped_int(
        poll_seconds if poll_seconds is not None else src.get("RADAR_POLL_SECONDS"),
        default=DEFAULT_POLL_SECONDS,
        minimum=MIN_POLL_SECONDS,
    )
    reconcile = _parse_clamped_int(
        reconcile_seconds if reconcile_seconds is not None else src.get("RADAR_RECONCILE_SECONDS"),
        default=DEFAULT_RECONCILE_SECONDS,
        minimum=MIN_RECONCILE_SECONDS,
    )
    scope = str(
        github_app_scope
        if github_app_scope is not None
        else (src.get("AI_DEVKIT_GITHUB_APP_SCOPE") or "radar")
    ).strip().lower() or "radar"
    api_url = str(
        github_api_url
        if github_api_url is not None
        else (
            src.get("RADAR_GITHUB_API_URL")
            or src.get("AI_DEVKIT_GITHUB_API_URL")
            or src.get("GITHUB_API_URL")
            or "https://api.github.com"
        )
    ).strip().rstrip("/")
    server_url = str(
        github_server_url
        if github_server_url is not None
        else (src.get("RADAR_GITHUB_SERVER_URL") or src.get("GITHUB_SERVER_URL") or "https://github.com")
    ).strip().rstrip("/")
    branch = str(
        default_branch if default_branch is not None else (src.get("RADAR_DEFAULT_BRANCH") or "main")
    ).strip() or "main"
    pat_file = (
        Path(fallback_pat_file)
        if fallback_pat_file is not None
        else Path(str(src.get("RADAR_FALLBACK_PAT_FILE") or DEFAULT_FALLBACK_PAT_FILE))
    )
    mc_file = (
        Path(multica_token_file)
        if multica_token_file is not None
        else Path(str(src.get("RADAR_MULTICA_TOKEN_FILE") or DEFAULT_MULTICA_TOKEN_FILE))
    )
    local_enabled = (
        enable_local_fix_dispatch
        if enable_local_fix_dispatch is not None
        else _is_truthy(src.get("RADAR_ENABLE_LOCAL_FIX_DISPATCH"), default=True)
    )
    local_script = str(
        local_fix_dispatch_script
        if local_fix_dispatch_script is not None
        else (src.get("RADAR_LOCAL_FIX_DISPATCH_SCRIPT") or DEFAULT_LOCAL_FIX_SCRIPT)
    ).strip() or DEFAULT_LOCAL_FIX_SCRIPT
    rev_bots = review_bots_json if review_bots_json is not None else str(src.get("RADAR_REVIEW_BOTS") or "")
    if rev_bots.strip():
        radar_daemon_l4.parse_review_bots(rev_bots)
    preauth = radar_daemon_l4.parse_preauthorized_paths(
        self_heal_preauthorized_paths if self_heal_preauthorized_paths is not None else str(src.get("RADAR_SELF_HEAL_PREAUTHORIZED_PATHS") or "")
    )
    return RadarDaemonConfig(
        repos=parsed_repos,
        work_dir=wd,
        poll_seconds=poll,
        reconcile_seconds=reconcile,
        github_app_scope=scope,
        github_api_url=api_url,
        github_server_url=server_url,
        default_branch=branch,
        fallback_pat_file=pat_file,
        multica_token_file=mc_file,
        enable_local_fix_dispatch=local_enabled,
        local_fix_dispatch_script=local_script,
        dispatch_fixes=dispatch_fixes,
        reconcile_board=reconcile_board,
        dry_run=dry_run,
        enable_review_loop=enable_review_loop if enable_review_loop is not None else _is_truthy(src.get("RADAR_ENABLE_REVIEW_LOOP")),
        enable_self_heal=enable_self_heal if enable_self_heal is not None else _is_truthy(src.get("RADAR_ENABLE_SELF_HEAL")),
        enable_entropy_loop=enable_entropy_loop if enable_entropy_loop is not None else _is_truthy(src.get("RADAR_ENABLE_ENTROPY_LOOP")),
        review_bots_json=rev_bots,
        self_heal_preauthorized_paths=preauth,
        entropy_interval_seconds=_parse_clamped_int(entropy_interval_seconds if entropy_interval_seconds is not None else src.get("RADAR_ENTROPY_INTERVAL_SECONDS"), default=3600, minimum=300),
        entropy_weekly_quota=_parse_clamped_int(entropy_weekly_quota if entropy_weekly_quota is not None else src.get("RADAR_ENTROPY_WEEKLY_QUOTA"), default=2, minimum=0),
        entropy_tier1_auto_enqueue=entropy_tier1_auto_enqueue if entropy_tier1_auto_enqueue is not None else _is_truthy(src.get("RADAR_ENTROPY_TIER1_AUTO_ENQUEUE")),
    )


def repo_dir_name(repo: str) -> str:
    """Return a collision-safe filesystem directory slug for `owner/repo`."""
    return re.sub(r"[^A-Za-z0-9._-]+", "_", repo.strip().strip("/").replace("/", "__"))


def read_secret_file(path: Path) -> str:
    """Read and strip a secret from disk, returning empty string if absent."""
    if path.is_file():
        return path.read_text(encoding="utf-8").strip()
    return ""


def read_fallback_pat(
    fallback_pat_file: Path = DEFAULT_FALLBACK_PAT_FILE,
    env: Mapping[str, str] | None = None,
) -> str:
    """Read fallback static PAT from secret file first, then standard env vars."""
    file_tok = read_secret_file(fallback_pat_file)
    if file_tok:
        return file_tok
    src = env if env is not None else os.environ
    for name in ("AI_DEVKIT_GITHUB_TOKEN", "GITHUB_TOKEN", "GH_TOKEN"):
        val = str(src.get(name) or "").strip()
        if val:
            return val
    return ""


def build_effective_env(
    base_env: Mapping[str, str] | None,
    *,
    multica_token_file: Path = DEFAULT_MULTICA_TOKEN_FILE,
    repo: str = "",
    token: str = "",
) -> dict[str, str]:
    """Copy env and inject repo context, token, and fallback Multica token file without clobbering prefixes."""
    eff = dict(base_env if base_env is not None else os.environ)
    if not str(eff.get("AI_DEVKIT_MULTICA_TOKEN") or "").strip():
        file_mc_tok = read_secret_file(multica_token_file)
        if file_mc_tok:
            eff["AI_DEVKIT_MULTICA_TOKEN"] = file_mc_tok
    if repo:
        eff["GITHUB_REPOSITORY"] = repo
        eff["AI_DEVKIT_GITHUB_REPO"] = repo
    if token:
        eff["GH_TOKEN"] = token
        eff["GITHUB_TOKEN"] = token
    return eff


def make_token_provider(
    repo: str,
    *,
    scope: str = "radar",
    api_url: str = "https://api.github.com",
    fallback_pat_file: Path = DEFAULT_FALLBACK_PAT_FILE,
    env: Mapping[str, str] | None = None,
    cache: dict[str, tuple[str, float]] | None = None,
    now_fn: Callable[[], float] = time.time,
    refresh_margin_seconds: int = TOKEN_REFRESH_MARGIN_SECONDS,
) -> Callable[[], str]:
    """Build a cached GitHub App installation token provider with PAT fallback."""
    mem = cache if cache is not None else {}

    def _provide() -> str:
        src = env if env is not None else os.environ
        if _is_truthy(src.get("AI_DEVKIT_DISABLE_GITHUB_APP"), default=False):
            return read_fallback_pat(fallback_pat_file, src)
        now = float(now_fn())
        cached = mem.get(repo)
        if cached and cached[1] - now > refresh_margin_seconds:
            return cached[0]
        aid, iid, pem, env_scope = resolve_github_app_credentials("AI_DEVKIT", src)
        if aid and iid and pem:
            try:
                res = mint_installation_token(
                    aid,
                    iid,
                    pem,
                    api_url=api_url,
                    scope=scope or env_scope,
                    repositories=[repo],
                )
                tok = str(res["token"])
                exp = parse_iso_epoch(str(res.get("expires_at") or "")) or (now + 3600.0)
                mem[repo] = (tok, exp)
                return tok
            except Exception as exc:
                pat = read_fallback_pat(fallback_pat_file, src)
                if pat:
                    print(
                        f"[radar] WARN: App token mint failed for {repo} ({type(exc).__name__}); using fallback PAT",
                        file=sys.stderr,
                        flush=True,
                    )
                    return pat
                raise
        return read_fallback_pat(fallback_pat_file, src)

    return _provide


def build_git_env(
    token: str,
    *,
    github_server_url: str = "https://github.com",
    base_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Build non-interactive Git subprocess env using ephemeral HTTP extraheader auth."""
    env = dict(base_env if base_env is not None else os.environ)
    env.pop("GH_TOKEN", None)
    env.pop("GITHUB_TOKEN", None)
    if token:
        srv = github_server_url.rstrip("/")
        basic = base64.b64encode(f"x-access-token:{token}".encode("ascii")).decode("ascii")
        env["GIT_CONFIG_COUNT"] = "1"
        env["GIT_CONFIG_KEY_0"] = f"http.{srv}/.extraheader"
        env["GIT_CONFIG_VALUE_0"] = f"AUTHORIZATION: basic {basic}"
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def sync_repo(
    repo: str,
    repo_dir: Path,
    token: str,
    *,
    default_branch: str = "main",
    github_server_url: str = "https://github.com",
    base_env: Mapping[str, str] | None = None,
    run_fn: Callable[..., Any] = subprocess.run,
) -> bool:
    """Shallow-clone or reset `repo_dir` to `origin/<default_branch>`."""
    env = build_git_env(token, github_server_url=github_server_url, base_env=base_env)
    url = f"{github_server_url.rstrip('/')}/{repo}.git"
    if not (repo_dir / ".git").is_dir():
        proc = run_fn(
            ["git", "clone", "--depth", "1", "--branch", default_branch, url, str(repo_dir)],
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        if proc.returncode != 0:
            err = str(proc.stderr or proc.stdout or "").strip()[:200]
            print(f"[radar] WARN: clone {repo} failed: {err}", file=sys.stderr, flush=True)
            return False
        return True
    steps = (
        (["git", "-C", str(repo_dir), "remote", "set-url", "origin", url], 15, "set-url"),
        (["git", "-C", str(repo_dir), "fetch", "--depth", "1", "origin", default_branch, "--quiet"], 60, "fetch"),
        (["git", "-C", str(repo_dir), "reset", "--hard", f"origin/{default_branch}", "--quiet"], 30, "reset"),
    )
    for cmd, timeout_s, label in steps:
        proc = run_fn(cmd, env=env, capture_output=True, text=True, timeout=timeout_s)
        if proc.returncode != 0:
            err = str(proc.stderr or proc.stdout or "").strip()[:200]
            print(f"[radar] WARN: {label} {repo} failed: {err}", file=sys.stderr, flush=True)
            return False
    return True


def resolve_local_fix_script(repo_dir: Path, script_rel: str) -> Path | None:
    """Resolve a repo-local fix dispatcher script while rejecting path traversal."""
    root = repo_dir.resolve()
    rel = str(script_rel or "").strip()
    if not rel:
        return None
    candidate = (root / rel).resolve()
    if not candidate.is_relative_to(root) or not candidate.is_file():
        return None
    return candidate


def build_fix_dispatcher(
    cfg: DevKitConfig,
    *,
    repo: str,
    repo_dir: Path,
    token_provider: Callable[[], str],
    daemon_cfg: RadarDaemonConfig,
    base_env: Mapping[str, str] | None = None,
    run_fn: Callable[..., Any] = subprocess.run,
) -> Callable[[int, str], dict[str, Any]]:
    """Create a generic fix dispatcher preferring repo-local script when present and enabled."""

    def _dispatch(num: int, mode: str) -> dict[str, Any]:
        script = (
            resolve_local_fix_script(repo_dir, daemon_cfg.local_fix_dispatch_script)
            if daemon_cfg.enable_local_fix_dispatch
            else None
        )
        if script is not None:
            rel_script = str(script.relative_to(repo_dir.resolve()))
            if daemon_cfg.dry_run:
                return {
                    "ok": True,
                    "dry_run": True,
                    "dispatcher": "repo_local",
                    "script": rel_script,
                    "pr": num,
                    "mode": mode,
                }
            tok = token_provider()
            child_env = build_effective_env(
                base_env,
                multica_token_file=daemon_cfg.multica_token_file,
                repo=repo,
                token=tok,
            )
            proc = run_fn(
                [
                    sys.executable,
                    str(script),
                    "--forge",
                    "github",
                    "--repo",
                    repo,
                    "--pr",
                    str(num),
                    "--mode",
                    mode,
                ],
                cwd=str(repo_dir),
                env=child_env,
                capture_output=True,
                text=True,
                timeout=45,
            )
            return {
                "ok": proc.returncode == 0,
                "dispatcher": "repo_local",
                "rc": proc.returncode,
                "out": str(proc.stdout or proc.stderr or "").strip()[:200],
            }
        dispatch_env = build_effective_env(
            base_env,
            multica_token_file=daemon_cfg.multica_token_file,
            repo=repo,
            token=token_provider(),
        )
        return review_fix_dispatch.dispatch_fix_task(
            cfg,
            forge="github",
            number=num,
            mode=mode,
            dry_run=daemon_cfg.dry_run,
            env=dispatch_env,
        )

    return _dispatch


def write_heartbeat(work_dir: Path, *, now_fn: Callable[[], float] = time.time) -> Path:
    """Atomically write epoch timestamp heartbeat file for container liveness checks."""
    work_dir.mkdir(parents=True, exist_ok=True)
    hb = work_dir / "heartbeat"
    tmp = work_dir / f".heartbeat.{os.getpid()}.tmp"
    tmp.write_text(str(int(now_fn())), encoding="utf-8")
    os.replace(tmp, hb)
    return hb


def run_radar_cycle(
    daemon_cfg: RadarDaemonConfig,
    *,
    clients: Mapping[str, GitHubClient],
    providers: Mapping[str, Callable[[], str]],
    do_reconcile: bool = False,
    base_env: Mapping[str, str] | None = None,
    sync_repo_fn: Callable[..., bool] = sync_repo,
    load_config_fn: Callable[[Path], DevKitConfig] = load_config,
    radar_fn: Callable[..., dict[str, Any]] = github_merge_queue.run_github_health_radar,
    reconcile_fn: Callable[..., dict[str, Any]] = multica_notify.reconcile_multica_board,
    l4_runner_fn: Callable[..., dict[str, Any]] = radar_daemon_l4.run_repo_l4_loops,
    run_fn: Callable[..., Any] = subprocess.run,
    now_fn: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Execute one isolated scan (+ optional board reconcile) pass across all configured repos."""
    daemon_cfg.work_dir.mkdir(parents=True, exist_ok=True)
    ts = dt.datetime.fromtimestamp(float(now_fn()), tz=dt.timezone.utc).strftime("%H:%M:%SZ")
    results: dict[str, dict[str, Any]] = {}
    errors: dict[str, str] = {}
    for repo in daemon_cfg.repos:
        repo_dir = daemon_cfg.work_dir / repo_dir_name(repo)
        provider = providers[repo]
        client = clients[repo]
        try:
            tok = provider()
            synced = sync_repo_fn(
                repo,
                repo_dir,
                tok,
                default_branch=daemon_cfg.default_branch,
                github_server_url=daemon_cfg.github_server_url,
                base_env=base_env,
                run_fn=run_fn,
            )
            if not synced:
                errors[repo] = "sync_failed"
                continue
            cfg = load_config_fn(repo_dir)
            client.token = tok
            dispatcher = build_fix_dispatcher(
                cfg,
                repo=repo,
                repo_dir=repo_dir,
                token_provider=provider,
                daemon_cfg=daemon_cfg,
                base_env=base_env,
                run_fn=run_fn,
            )
            radar_res = radar_fn(
                cfg,
                client,
                dry_run=daemon_cfg.dry_run,
                use_etag=True,
                dispatch_fixes=daemon_cfg.dispatch_fixes,
                fix_dispatcher_fn=dispatcher,
            )
            entry: dict[str, Any] = {"radar": radar_res}
            rl = getattr(client, "last_rate_limit", None) or {}
            print(
                f"[radar {ts}] {repo} rl={rl.get('remaining', '?')} => "
                + json.dumps(radar_res, ensure_ascii=False),
                flush=True,
            )
            if do_reconcile and daemon_cfg.reconcile_board:
                rec_env = build_effective_env(
                    base_env,
                    multica_token_file=daemon_cfg.multica_token_file,
                    repo=repo,
                    token=tok,
                )
                rec = reconcile_fn(
                    cfg,
                    client,
                    repo_slug=repo,
                    dry_run=daemon_cfg.dry_run,
                    env=rec_env,
                )
                entry["reconcile"] = rec
                updated_cnt = len(rec.get("updated") or []) if isinstance(rec.get("updated"), list) else int(rec.get("updated") or 0)
                print(
                    f"[radar-reconcile] {repo} checked={rec.get('checked', 0)} updated={updated_cnt}",
                    flush=True,
                )
            if daemon_cfg.enable_review_loop or daemon_cfg.enable_self_heal or daemon_cfg.enable_entropy_loop:
                l4_env = build_effective_env(base_env, multica_token_file=daemon_cfg.multica_token_file, repo=repo, token=tok)
                try:
                    l4_res = l4_runner_fn(cfg, client, repo=repo, daemon_cfg=daemon_cfg, base_env=l4_env, now_fn=now_fn)
                except Exception as exc:
                    l4_res = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
                    print(f"[radar-l4] WARN: {repo} failed ({l4_res['error']})", file=sys.stderr, flush=True)
                entry["l4"] = l4_res
                print(f"[radar-l4] {repo} => " + json.dumps(l4_res, ensure_ascii=False), flush=True)
            results[repo] = entry
        except Exception as exc:
            errors[repo] = f"{type(exc).__name__}: {exc}"
            print(
                f"[radar] WARN: {repo} cycle failed ({type(exc).__name__}: {exc})",
                file=sys.stderr,
                flush=True,
            )
    hb = write_heartbeat(daemon_cfg.work_dir, now_fn=now_fn)
    return {"timestamp": ts, "reconciled": bool(do_reconcile and daemon_cfg.reconcile_board), "repos": results, "errors": errors, "heartbeat": str(hb)}


def run_daemon(
    daemon_cfg: RadarDaemonConfig,
    *,
    once: bool = False,
    max_cycles: int = 0,
    env: Mapping[str, str] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    now_fn: Callable[[], float] = time.time,
    emit_json: bool = False,
    sync_repo_fn: Callable[..., bool] = sync_repo,
    load_config_fn: Callable[[Path], DevKitConfig] = load_config,
    radar_fn: Callable[..., dict[str, Any]] = github_merge_queue.run_github_health_radar,
    reconcile_fn: Callable[..., dict[str, Any]] = multica_notify.reconcile_multica_board,
    l4_runner_fn: Callable[..., dict[str, Any]] = radar_daemon_l4.run_repo_l4_loops,
    run_fn: Callable[..., Any] = subprocess.run,
) -> list[dict[str, Any]]:
    """Run the persistent multi-repo PR Radar loop (or `--once` for tests/troubleshooting)."""
    daemon_cfg.work_dir.mkdir(parents=True, exist_ok=True)
    token_cache: dict[str, tuple[str, float]] = {}
    providers: dict[str, Callable[[], str]] = {}
    clients: dict[str, GitHubClient] = {}
    for repo in daemon_cfg.repos:
        prov = make_token_provider(
            repo,
            scope=daemon_cfg.github_app_scope,
            api_url=daemon_cfg.github_api_url,
            fallback_pat_file=daemon_cfg.fallback_pat_file,
            env=env,
            cache=token_cache,
            now_fn=now_fn,
        )
        providers[repo] = prov
        try:
            init_tok = prov()
        except Exception:
            init_tok = ""
        clients[repo] = GitHubClient(
            repo,
            token=init_tok,
            api_url=daemon_cfg.github_api_url,
            token_provider=prov,
            etag_cache_path=daemon_cfg.work_dir / f"etag-{repo_dir_name(repo)}.json",
        )

    cycles: list[dict[str, Any]] = []
    last_reconcile = 0.0
    limit = 1 if once else max(0, int(max_cycles))
    try:
        while True:
            cur_now = float(now_fn())
            do_reconcile = daemon_cfg.reconcile_board and (
                last_reconcile == 0.0 or (cur_now - last_reconcile) >= daemon_cfg.reconcile_seconds
            )
            if do_reconcile:
                last_reconcile = cur_now
            summary = run_radar_cycle(
                daemon_cfg,
                clients=clients,
                providers=providers,
                do_reconcile=do_reconcile,
                base_env=env,
                sync_repo_fn=sync_repo_fn,
                load_config_fn=load_config_fn,
                radar_fn=radar_fn,
                reconcile_fn=reconcile_fn,
                l4_runner_fn=l4_runner_fn,
                run_fn=run_fn,
                now_fn=now_fn,
            )
            cycles.append(summary)
            if emit_json:
                print(json.dumps(summary, indent=2, ensure_ascii=False), flush=True)
            if limit and len(cycles) >= limit:
                break
            sleep_fn(daemon_cfg.poll_seconds)
    except KeyboardInterrupt:
        print("[radar] stopped by signal", file=sys.stderr, flush=True)
    return cycles
