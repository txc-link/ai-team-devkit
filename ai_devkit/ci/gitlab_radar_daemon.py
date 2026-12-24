"""Persistent multi-repo GitLab MR Radar, serial merge-queue & L4 loop daemon (stdlib-only)."""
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
import threading
import time
from typing import Any, Callable, Mapping
import urllib.parse

from ..config import DevKitConfig, load_config
from ..forge.gitlab_client import GitLabClient
from . import gitlab_webhook, health_radar, merge_queue, multica_notify, radar_daemon, radar_daemon_l4

DEFAULT_GITLAB_TOKEN_FILE = Path("/run/secrets/agent/gitlab_token")
DEFAULT_WEBHOOK_SIGNING_TOKEN_FILE = Path("/run/secrets/agent/gitlab_webhook_signing_token")
_GL_SEG_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def parse_gitlab_repos(raw: str) -> tuple[str, ...]:
    """Parse and validate comma-separated GitLab numeric project IDs or nested group/repo slugs."""
    seen: set[str] = set()
    out: list[str] = []
    for part in str(raw or "").split(","):
        item = part.strip().strip("/")
        if not item:
            continue
        if any(not s or s in (".", "..") or not _GL_SEG_RE.match(s) for s in item.split("/")):
            raise ValueError(f"Invalid GitLab project identifier '{part.strip()}'")
        key = item.lower()
        if key not in seen:
            seen.add(key)
            out.append(item)
    return tuple(out)


def derive_gitlab_server_url(api_url: str) -> str:
    """Derive base GitLab server URL from API v4 URL, validating http/https scheme."""
    raw = str(api_url or "").strip().rstrip("/")
    if not raw:
        return ""
    parsed = urllib.parse.urlparse(raw)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"Invalid GitLab URL '{raw}'; expected http(s)://...")
    return re.sub(r"/api/v4/?$", "", raw).rstrip("/")


def read_gitlab_token(token_file: Path = DEFAULT_GITLAB_TOKEN_FILE, env: Mapping[str, str] | None = None) -> str:
    """Read GitLab API token from secret file first, then standard env vars."""
    file_tok = radar_daemon.read_secret_file(token_file)
    if file_tok:
        return file_tok
    src = env if env is not None else os.environ
    for key in ("AI_DEVKIT_GITLAB_TOKEN", "GITLAB_TOKEN"):
        val = str(src.get(key) or "").strip()
        if val:
            return val
    return ""


def read_webhook_signing_token(
    token_file: Path = DEFAULT_WEBHOOK_SIGNING_TOKEN_FILE, env: Mapping[str, str] | None = None
) -> str:
    """Read GitLab Standard Webhooks `signing_token` (`whsec_*`) from secret file first, then env."""
    file_tok = radar_daemon.read_secret_file(token_file)
    if file_tok:
        return file_tok
    src = env if env is not None else os.environ
    for key in ("RADAR_WEBHOOK_SIGNING_TOKEN", "AI_DEVKIT_GITLAB_WEBHOOK_SIGNING_TOKEN", "GITLAB_WEBHOOK_SIGNING_TOKEN"):
        val = str(src.get(key) or "").strip()
        if val:
            return val
    return ""


@dataclass(frozen=True)
class GitLabRadarDaemonConfig:
    """Runtime settings for the multi-repo GitLab MR Radar + L4 daemon."""

    repos: tuple[str, ...]
    gitlab_api_url: str
    gitlab_server_url: str = ""
    work_dir: Path = radar_daemon.DEFAULT_WORK_DIR
    poll_seconds: int = radar_daemon.DEFAULT_POLL_SECONDS
    reconcile_seconds: int = radar_daemon.DEFAULT_RECONCILE_SECONDS
    default_branch: str = "main"
    gitlab_token_file: Path = DEFAULT_GITLAB_TOKEN_FILE
    multica_token_file: Path = radar_daemon.DEFAULT_MULTICA_TOKEN_FILE
    dispatch_fixes: bool = True
    reconcile_board: bool = True
    run_merge_queue: bool = True
    auto_tier1: bool = False
    auto_tier2_two_team: bool = False
    dry_run: bool = False
    enable_review_loop: bool = False
    enable_self_heal: bool = False
    enable_entropy_loop: bool = False
    review_bots_json: str = ""
    self_heal_preauthorized_paths: tuple[str, ...] = ()
    entropy_interval_seconds: int = 3600
    entropy_weekly_quota: int = 2
    entropy_tier1_auto_enqueue: bool = False
    webhook_listen: str = ""
    webhook_path: str = gitlab_webhook.DEFAULT_WEBHOOK_PATH
    webhook_signing_token_file: Path = DEFAULT_WEBHOOK_SIGNING_TOKEN_FILE
    webhook_max_skew_seconds: int = gitlab_webhook.DEFAULT_WEBHOOK_MAX_SKEW_SECONDS


def load_gitlab_daemon_config(
    env: Mapping[str, str] | None = None,
    *,
    repos: str | None = None,
    api_url: str | None = None,
    work_dir: str | Path | None = None,
    poll_seconds: int | None = None,
    reconcile_seconds: int | None = None,
    default_branch: str | None = None,
    gitlab_token_file: str | Path | None = None,
    multica_token_file: str | Path | None = None,
    dispatch_fixes: bool = True,
    reconcile_board: bool = True,
    run_merge_queue: bool = True,
    auto_tier1: bool | None = None,
    auto_tier2_two_team: bool | None = None,
    dry_run: bool = False,
    webhook_listen: str | None = None,
    webhook_path: str | None = None,
    webhook_signing_token_file: str | Path | None = None,
    webhook_max_skew_seconds: int | None = None,
) -> GitLabRadarDaemonConfig:
    """Build `GitLabRadarDaemonConfig` from CLI args + env defaults (fail-closed on bad URL/L4/webhook config)."""
    src = env if env is not None else os.environ
    raw_api = (api_url or src.get("AI_DEVKIT_GITLAB_API_URL") or src.get("GITLAB_API_URL") or src.get("CI_API_V4_URL") or "").strip().rstrip("/")
    if not raw_api:
        raise ValueError("GitLab API URL is required (--api-url or AI_DEVKIT_GITLAB_API_URL / GITLAB_API_URL)")
    server_url = derive_gitlab_server_url(raw_api)
    raw_bots = str(src.get("RADAR_REVIEW_BOTS") or "").strip()
    if raw_bots:
        radar_daemon_l4.parse_review_bots(raw_bots)
    preauth = radar_daemon_l4.parse_preauthorized_paths(src.get("RADAR_SELF_HEAL_PREAUTHORIZED_PATHS") or "")
    eff_wh_listen = str(webhook_listen if webhook_listen is not None else src.get("RADAR_WEBHOOK_LISTEN", "")).strip()
    if eff_wh_listen:
        gitlab_webhook.parse_listen_address(eff_wh_listen)
    eff_wh_path = str(webhook_path or src.get("RADAR_WEBHOOK_PATH") or gitlab_webhook.DEFAULT_WEBHOOK_PATH).strip()
    eff_wh_skew = radar_daemon._parse_clamped_int(webhook_max_skew_seconds if webhook_max_skew_seconds is not None else src.get("RADAR_WEBHOOK_MAX_SKEW_SECONDS"), default=gitlab_webhook.DEFAULT_WEBHOOK_MAX_SKEW_SECONDS, minimum=30)
    default_poll = gitlab_webhook.DEFAULT_WEBHOOK_FALLBACK_POLL_SECONDS if eff_wh_listen else radar_daemon.DEFAULT_POLL_SECONDS
    return GitLabRadarDaemonConfig(
        repos=parse_gitlab_repos(repos if repos is not None else src.get("RADAR_REPOS", "")),
        gitlab_api_url=raw_api,
        gitlab_server_url=server_url,
        work_dir=Path(work_dir or src.get("RADAR_WORK_DIR") or radar_daemon.DEFAULT_WORK_DIR),
        poll_seconds=radar_daemon._parse_clamped_int(poll_seconds if poll_seconds is not None else src.get("RADAR_POLL_SECONDS"), default=default_poll, minimum=radar_daemon.MIN_POLL_SECONDS),
        reconcile_seconds=radar_daemon._parse_clamped_int(reconcile_seconds if reconcile_seconds is not None else src.get("RADAR_RECONCILE_SECONDS"), default=radar_daemon.DEFAULT_RECONCILE_SECONDS, minimum=radar_daemon.MIN_RECONCILE_SECONDS),
        default_branch=(default_branch or src.get("RADAR_DEFAULT_BRANCH") or "main").strip() or "main",
        gitlab_token_file=Path(gitlab_token_file or src.get("RADAR_GITLAB_TOKEN_FILE") or DEFAULT_GITLAB_TOKEN_FILE),
        multica_token_file=Path(multica_token_file or src.get("RADAR_MULTICA_TOKEN_FILE") or radar_daemon.DEFAULT_MULTICA_TOKEN_FILE),
        dispatch_fixes=dispatch_fixes,
        reconcile_board=reconcile_board,
        run_merge_queue=bool(run_merge_queue) and not radar_daemon._is_truthy(src.get("RADAR_ONLY"), default=False),
        auto_tier1=bool(auto_tier1) if auto_tier1 is not None else radar_daemon._is_truthy(src.get("RADAR_AUTO_TIER1"), default=False),
        auto_tier2_two_team=bool(auto_tier2_two_team) if auto_tier2_two_team is not None else radar_daemon._is_truthy(src.get("RADAR_AUTO_TIER2_TWO_TEAM"), default=False),
        dry_run=dry_run,
        enable_review_loop=radar_daemon._is_truthy(src.get("RADAR_ENABLE_REVIEW_LOOP"), default=False),
        enable_self_heal=radar_daemon._is_truthy(src.get("RADAR_ENABLE_SELF_HEAL"), default=False),
        enable_entropy_loop=radar_daemon._is_truthy(src.get("RADAR_ENABLE_ENTROPY_LOOP"), default=False),
        review_bots_json=raw_bots,
        self_heal_preauthorized_paths=preauth,
        entropy_interval_seconds=radar_daemon._parse_clamped_int(src.get("RADAR_ENTROPY_INTERVAL_SECONDS"), default=3600, minimum=60),
        entropy_weekly_quota=radar_daemon._parse_clamped_int(src.get("RADAR_ENTROPY_WEEKLY_QUOTA"), default=2, minimum=0),
        entropy_tier1_auto_enqueue=radar_daemon._is_truthy(src.get("RADAR_ENTROPY_TIER1_AUTO_ENQUEUE"), default=False),
        webhook_listen=eff_wh_listen,
        webhook_path=eff_wh_path,
        webhook_signing_token_file=Path(webhook_signing_token_file or src.get("RADAR_WEBHOOK_SIGNING_TOKEN_FILE") or DEFAULT_WEBHOOK_SIGNING_TOKEN_FILE),
        webhook_max_skew_seconds=eff_wh_skew,
    )


def build_gitlab_git_env(token: str, *, gitlab_server_url: str, base_env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Build non-interactive Git subprocess env using ephemeral oauth2 HTTP extraheader auth."""
    env = {k: v for k, v in (base_env if base_env is not None else os.environ).items() if k not in ("GITLAB_TOKEN", "AI_DEVKIT_GITLAB_TOKEN", "CI_JOB_TOKEN")}
    if token and gitlab_server_url:
        srv = gitlab_server_url.rstrip("/")
        b64 = base64.b64encode(f"oauth2:{token}".encode("ascii")).decode("ascii")
        env.update({"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": f"http.{srv}/.extraheader", "GIT_CONFIG_VALUE_0": f"AUTHORIZATION: basic {b64}"})
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def sync_gitlab_repo(
    project_path: str, repo_dir: Path, token: str, *, gitlab_server_url: str, default_branch: str = "main",
    base_env: Mapping[str, str] | None = None, run_fn: Callable[..., Any] = subprocess.run,
) -> bool:
    """Clone or fast-forward local GitLab mirror clone for config & L4 repo operations."""
    if not (project_path and gitlab_server_url):
        return False
    url = f"{gitlab_server_url.rstrip('/')}/{project_path.strip('/')}.git"
    git_env = build_gitlab_git_env(token, gitlab_server_url=gitlab_server_url, base_env=base_env)
    if (repo_dir / ".git").is_dir():
        r = run_fn(["git", "-C", str(repo_dir), "fetch", "--depth=50", "origin", default_branch], env=git_env, capture_output=True, text=True, timeout=60)
        return r.returncode == 0 and run_fn(["git", "-C", str(repo_dir), "checkout", "-B", default_branch, "FETCH_HEAD"], env=git_env, capture_output=True, text=True, timeout=30).returncode == 0
    repo_dir.parent.mkdir(parents=True, exist_ok=True)
    return run_fn(["git", "clone", "--depth=50", "--branch", default_branch, url, str(repo_dir)], env=git_env, capture_output=True, text=True, timeout=120).returncode == 0


def _build_gitlab_effective_env(base_env: Mapping[str, str] | None, *, daemon_cfg: GitLabRadarDaemonConfig, project_id: str, token: str) -> dict[str, str]:
    eff = dict(base_env if base_env is not None else os.environ)
    if not str(eff.get("AI_DEVKIT_MULTICA_TOKEN") or "").strip():
        mc_tok = radar_daemon.read_secret_file(daemon_cfg.multica_token_file)
        if mc_tok:
            eff["AI_DEVKIT_MULTICA_TOKEN"] = mc_tok
    eff.update({"AI_DEVKIT_FORGE": "gitlab", "AI_DEVKIT_GITLAB_API_URL": daemon_cfg.gitlab_api_url, "GITLAB_API_URL": daemon_cfg.gitlab_api_url, "AI_DEVKIT_GITLAB_PROJECT_ID": project_id, "GITLAB_PROJECT_ID": project_id})
    if token:
        eff.update({"AI_DEVKIT_GITLAB_TOKEN": token, "GITLAB_TOKEN": token})
    return eff


def run_gitlab_radar_cycle(
    daemon_cfg: GitLabRadarDaemonConfig,
    *,
    clients: Mapping[str, GitLabClient] | None = None,
    do_reconcile: bool = False,
    base_env: Mapping[str, str] | None = None,
    sync_repo_fn: Callable[..., bool] = sync_gitlab_repo,
    load_config_fn: Callable[[Path], DevKitConfig] = load_config,
    queue_fn: Callable[..., dict[str, Any]] = merge_queue.process_gitlab_queue,
    reconcile_fn: Callable[..., dict[str, Any]] = multica_notify.reconcile_multica_board,
    radar_tick_fn: Callable[..., dict[str, Any]] | None = health_radar.run_health_radar_tick,
    radar_states: dict[str, health_radar.RadarState] | None = None,
    l4_runner_fn: Callable[..., dict[str, Any]] = radar_daemon_l4.run_repo_l4_loops,
    run_fn: Callable[..., Any] = subprocess.run,
    now_fn: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Execute one isolated multi-repo GitLab MR radar + queue + L4 cycle and update heartbeat."""
    ts = dt.datetime.fromtimestamp(float(now_fn()), tz=dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    results: dict[str, Any] = {}
    errors: dict[str, str] = {}
    tok = read_gitlab_token(daemon_cfg.gitlab_token_file, base_env)

    for repo in daemon_cfg.repos:
        try:
            client = (clients or {}).get(repo)
            if client is None:
                if not tok:
                    raise RuntimeError("GitLab token missing (set RADAR_GITLAB_TOKEN_FILE or GITLAB_TOKEN)")
                client = GitLabClient(repo, tok, api_url=daemon_cfg.gitlab_api_url)
            clone_path = repo
            if "/" not in repo:
                meta = client.req("GET", client._p(""))
                if isinstance(meta, Mapping) and str(meta.get("path_with_namespace") or "").strip():
                    clone_path = str(meta["path_with_namespace"]).strip()
            repo_dir = daemon_cfg.work_dir / "repos" / radar_daemon.repo_dir_name(repo)
            synced = bool(sync_repo_fn(clone_path, repo_dir, client.token or tok, gitlab_server_url=daemon_cfg.gitlab_server_url, default_branch=daemon_cfg.default_branch, base_env=base_env, run_fn=run_fn))
            cfg = load_config_fn(repo_dir) if synced and repo_dir.is_dir() else DevKitConfig(repo_root=repo_dir, forge_provider="gitlab", project_slug=clone_path, gitlab_api_url=daemon_cfg.gitlab_api_url, gitlab_project_id=repo, default_branch=daemon_cfg.default_branch)
            eff_env = _build_gitlab_effective_env(base_env, daemon_cfg=daemon_cfg, project_id=client.encoded_project_id, token=client.token or tok)
            q_res = queue_fn(
                cfg, api_url=daemon_cfg.gitlab_api_url, project_id=client.encoded_project_id,
                auto_tier1=daemon_cfg.auto_tier1, auto_tier2_two_team=daemon_cfg.auto_tier2_two_team,
                radar_only=not daemon_cfg.run_merge_queue, dispatch_fixes=daemon_cfg.dispatch_fixes,
                dry_run=daemon_cfg.dry_run, client=client, env=eff_env,
            )
            entry: dict[str, Any] = {"synced": synced, "queue": q_res}
            if radar_tick_fn is not None:
                st_map = radar_states if radar_states is not None else {}
                st = st_map.setdefault(repo, health_radar.RadarState())
                entry["radar"] = radar_tick_fn(
                    cfg, client, client.encoded_project_id, state=st,
                    fetch_files_fn=merge_queue._fetch_mr_changes_cached,
                    reconcile_seconds=daemon_cfg.reconcile_seconds,
                    dry_run=daemon_cfg.dry_run, env=eff_env,
                )
            if do_reconcile and daemon_cfg.reconcile_board:
                entry["reconcile"] = reconcile_fn(cfg, client, repo_slug=clone_path, dry_run=daemon_cfg.dry_run, env=eff_env)
            if daemon_cfg.enable_review_loop or daemon_cfg.enable_self_heal or daemon_cfg.enable_entropy_loop:
                entry["l4"] = l4_runner_fn(cfg, client, repo=clone_path, daemon_cfg=daemon_cfg, base_env=eff_env, now_fn=now_fn)
            results[repo] = entry
        except Exception as exc:
            errors[repo] = f"{type(exc).__name__}: {exc}"
            print(f"[gitlab-radar] WARN: {repo} cycle failed ({errors[repo]})", file=sys.stderr, flush=True)

    hb = radar_daemon.write_heartbeat(daemon_cfg.work_dir, now_fn=now_fn)
    return {"forge": "gitlab", "timestamp": ts, "reconciled": bool(do_reconcile and daemon_cfg.reconcile_board), "repos": results, "errors": errors, "heartbeat": str(hb)}


def run_gitlab_daemon(
    daemon_cfg: GitLabRadarDaemonConfig,
    *,
    once: bool = False,
    max_cycles: int = 0,
    env: Mapping[str, str] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    now_fn: Callable[[], float] = time.time,
    emit_json: bool = False,
    on_webhook_ready: Callable[[tuple[str, int]], None] | None = None,
    **cycle_kwargs: Any,
) -> list[dict[str, Any]]:
    """Run persistent multi-repo GitLab MR Radar loop (with optional Standard Webhooks HMAC wakeup)."""
    daemon_cfg.work_dir.mkdir(parents=True, exist_ok=True)
    cycles: list[dict[str, Any]] = []
    last_reconcile = 0.0
    limit = 1 if once else max(0, int(max_cycles))
    radar_states: dict[str, health_radar.RadarState] = {}
    cycle_kwargs.setdefault("radar_states", radar_states)

    wh_server: gitlab_webhook.GitLabWebhookServer | None = None
    wakeup_ev = threading.Event()
    if daemon_cfg.webhook_listen and not once:
        signing_tok = read_webhook_signing_token(daemon_cfg.webhook_signing_token_file, env)
        if not signing_tok:
            raise ValueError("RADAR_WEBHOOK_LISTEN enabled without signing_token (set RADAR_WEBHOOK_SIGNING_TOKEN_FILE or RADAR_WEBHOOK_SIGNING_TOKEN)")
        wh_server = gitlab_webhook.GitLabWebhookServer(
            daemon_cfg.webhook_listen, signing_tok, path=daemon_cfg.webhook_path,
            watched_repos=daemon_cfg.repos, wakeup_event=wakeup_ev, max_skew_seconds=daemon_cfg.webhook_max_skew_seconds,
        )
        wh_server.start()
        if on_webhook_ready is not None:
            on_webhook_ready(wh_server.bound_address)

    next_trigger = "startup"
    pending_events: list[dict[str, Any]] = []
    try:
        while True:
            cur_now = float(now_fn())
            do_reconcile = daemon_cfg.reconcile_board and (last_reconcile == 0.0 or (cur_now - last_reconcile) >= daemon_cfg.reconcile_seconds)
            if do_reconcile:
                last_reconcile = cur_now
            summary = run_gitlab_radar_cycle(daemon_cfg, do_reconcile=do_reconcile, base_env=env, now_fn=now_fn, **cycle_kwargs)
            if wh_server is not None:
                summary["trigger"] = next_trigger
                if pending_events:
                    summary["webhook_events"] = pending_events
            cycles.append(summary)
            if emit_json:
                print(json.dumps(summary, indent=2, ensure_ascii=False), flush=True)
            if limit and len(cycles) >= limit:
                break
            if wh_server is not None:
                woke = wakeup_ev.wait(timeout=daemon_cfg.poll_seconds)
                wakeup_ev.clear()
                pending_events = wh_server.drain_events()
                next_trigger = "webhook" if (woke or pending_events) else "poll"
            else:
                sleep_fn(daemon_cfg.poll_seconds)
    except KeyboardInterrupt:
        print("[gitlab-radar] stopped by signal", file=sys.stderr, flush=True)
    finally:
        if wh_server is not None:
            wh_server.stop()
    return cycles
