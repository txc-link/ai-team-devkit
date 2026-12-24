"""Isolated out-of-repo Holdout Scenarios checkout & runner (stdlib-only, fail-closed)."""
from __future__ import annotations

import argparse
import base64
from dataclasses import asdict, dataclass
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
from typing import Any, Mapping, Sequence
import urllib.parse

_SLUG_RE = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")
_SCRUB_ENV = frozenset({"PYTHONPATH", "PYTHONSTARTUP", "PYTHONHOME", "PYTEST_PLUGINS", "PYTEST_ADDOPTS"})
_VALID_RUNNERS = frozenset({"python", "unittest", "custom"})
_MANAGED_SENTINEL = ".git/devkit-holdout-managed"


@dataclass(frozen=True)
class HoldoutConfig:
    enabled: bool = False
    repo: str = ""
    ref: str = "main"
    mount_path: str = ".holdout"
    runner: str = "python"
    timeout_seconds: int = 180
    command: tuple[str, ...] = ()


@dataclass(frozen=True)
class HoldoutResult:
    ok: bool
    status: str
    repo: str
    ref: str
    mount_path: str
    returncode: int
    duration_s: float
    stdout_excerpt: str = ""
    stderr_excerpt: str = ""
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _scrub(text: str, token: str) -> str:
    out = str(text or "")
    if token:
        out = out.replace(token, "[REDACTED]")
        b64 = base64.b64encode(f"x-access-token:{token}".encode("utf-8")).decode("ascii")
        out = out.replace(b64, "[REDACTED]")
    return out


def _as_bool(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    return str(val or "").strip().lower() in ("1", "true", "yes", "on")


def parse_holdout_config(raw: Mapping[str, Any] | None) -> HoldoutConfig:
    """Parse `acceptance.holdout` config mapping; defaults safely to disabled."""
    data = raw if isinstance(raw, Mapping) else {}
    raw_cmd = data.get("command") or ()
    cmd = tuple(str(x) for x in raw_cmd if str(x).strip()) if isinstance(raw_cmd, (list, tuple)) else ()
    return HoldoutConfig(
        enabled=_as_bool(data.get("enabled", False)),
        repo=str(data.get("repo") or "").strip(),
        ref=str(data.get("ref") or "main").strip(),
        mount_path=str(data.get("mount_path") or ".holdout").strip(),
        runner=str(data.get("runner") or "python").strip().lower(),
        timeout_seconds=int(data.get("timeout_seconds") or 180),
        command=cmd,
    )


def validate_holdout_config(cfg: HoldoutConfig, *, allow_local_repo: bool = False) -> list[str]:
    """Fail-closed validation of holdout mount path, ref, remote URL/slug, and runner."""
    errors: list[str] = []
    mp = cfg.mount_path.replace("\\", "/").strip()
    if not mp or mp == "." or mp.startswith("/") or re.match(r"^[A-Za-z]:", mp) or ".." in mp.split("/"):
        errors.append("invalid_mount_path")
    ref = cfg.ref.strip()
    if not ref or ref.startswith("-") or any(ch.isspace() for ch in ref) or ".." in ref:
        errors.append("invalid_ref")
    repo = cfg.repo.strip()
    if not repo or any(ch.isspace() for ch in repo):
        errors.append("invalid_repo")
    elif allow_local_repo and Path(repo).is_dir():
        pass
    elif repo.startswith("https://"):
        parsed = urllib.parse.urlparse(repo)
        if not parsed.netloc or "@" in parsed.netloc:
            errors.append("repo_url_must_not_embed_credentials")
    elif not _SLUG_RE.match(repo):
        errors.append("invalid_repo_slug")
    if cfg.runner not in _VALID_RUNNERS:
        errors.append("invalid_runner")
    elif cfg.runner == "custom" and not cfg.command:
        errors.append("custom_command_required")
    return errors


def _resolve_mount_dir(repo_root: Path, mount_path: str) -> Path:
    root_res = repo_root.resolve()
    mount_dir = (root_res / mount_path).resolve()
    if mount_dir == root_res:
        raise ValueError("mount_path_equals_repo_root")
    mount_dir.relative_to(root_res)
    return mount_dir


def _remote_url(repo: str, git_host: str, allow_local_repo: bool) -> str:
    if allow_local_repo and Path(repo).is_dir():
        return str(Path(repo).resolve())
    if repo.startswith("https://"):
        return repo
    return f"{git_host.rstrip('/')}/{repo.strip('/')}.git"


def checkout_holdout_repo(
    repo_root: Path,
    cfg: HoldoutConfig,
    *,
    token: str = "",
    git_host: str = "https://github.com",
    allow_local_repo: bool = False,
) -> tuple[bool, Path, str]:
    """Shallow-checkout read-only holdout repository into an isolated subdirectory."""
    errors = validate_holdout_config(cfg, allow_local_repo=allow_local_repo)
    if errors:
        return False, repo_root / ".holdout", ",".join(errors)
    if (repo_root.resolve() / cfg.mount_path).is_symlink():
        return False, repo_root / cfg.mount_path, "mount_path_is_symlink"
    try:
        mount_dir = _resolve_mount_dir(repo_root, cfg.mount_path)
    except ValueError:
        return False, repo_root / ".holdout", "mount_path_escapes_repo_root"
    if mount_dir.exists():
        is_empty_dir = mount_dir.is_dir() and not any(mount_dir.iterdir())
        if not ((mount_dir / _MANAGED_SENTINEL).is_file() or is_empty_dir):
            return False, mount_dir, "mount_path_not_empty_or_unmanaged"
        shutil.rmtree(mount_dir)
    mount_dir.mkdir(parents=True, exist_ok=True)
    remote = _remote_url(cfg.repo, git_host, allow_local_repo)
    auth_args: list[str] = []
    if token and remote.startswith("https://"):
        b64 = base64.b64encode(f"x-access-token:{token}".encode("utf-8")).decode("ascii")
        auth_args = ["-c", f"http.extraheader=AUTHORIZATION: basic {b64}"]
    steps = (
        ["git", "-C", str(mount_dir), "init", "-q"],
        ["git", "-C", str(mount_dir), *auth_args, "fetch", "--depth", "1", remote, cfg.ref],
        ["git", "-C", str(mount_dir), "checkout", "--detach", "-q", "FETCH_HEAD"],
    )
    for idx, cmd in enumerate(steps):
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        if proc.returncode != 0:
            err = _scrub((proc.stderr or proc.stdout).strip()[:400], token)
            return False, mount_dir, f"checkout_failed:{err}"
        if idx == 0:
            (mount_dir / _MANAGED_SENTINEL).write_text("1\n", encoding="utf-8")
    return True, mount_dir, ""


def build_isolated_command(mount_dir: Path, cfg: HoldoutConfig) -> list[str]:
    """Build isolated runner invocation blocking target repo conftest/plugins."""
    if cfg.runner == "python":
        return [sys.executable, "-I", "-m", "pytest", str(mount_dir), f"--rootdir={mount_dir}", "-o", "addopts=", "-p", "no:cacheprovider", "-q"]
    if cfg.runner == "unittest":
        return [sys.executable, "-I", "-m", "unittest", "discover", "-s", str(mount_dir), "-t", str(mount_dir), "-q"]
    return list(cfg.command)


def run_holdout_acceptance(
    repo_root: Path,
    cfg: HoldoutConfig,
    *,
    token: str = "",
    git_host: str = "https://github.com",
    allow_local_repo: bool = False,
    skip_checkout: bool = False,
    extra_env: Mapping[str, str] | None = None,
) -> HoldoutResult:
    """Execute read-only out-of-repo Holdout acceptance suite with fail-closed semantics."""
    if not cfg.enabled:
        return HoldoutResult(True, "disabled", cfg.repo, cfg.ref, cfg.mount_path, 0, 0.0)
    errors = validate_holdout_config(cfg, allow_local_repo=allow_local_repo)
    if errors:
        return HoldoutResult(False, "invalid_config", cfg.repo, cfg.ref, cfg.mount_path, 2, 0.0, error=",".join(errors))
    if skip_checkout:
        try:
            mount_dir = _resolve_mount_dir(repo_root, cfg.mount_path)
        except ValueError:
            return HoldoutResult(False, "invalid_config", cfg.repo, cfg.ref, cfg.mount_path, 2, 0.0, error="mount_path_escapes_repo_root")
        if not mount_dir.is_dir():
            return HoldoutResult(False, "missing_holdout_dir", cfg.repo, cfg.ref, cfg.mount_path, 2, 0.0, error="holdout_dir_missing")
    else:
        ok, mount_dir, err = checkout_holdout_repo(repo_root, cfg, token=token, git_host=git_host, allow_local_repo=allow_local_repo)
        if not ok:
            return HoldoutResult(False, "checkout_failed", cfg.repo, cfg.ref, cfg.mount_path, 2, 0.0, error=err)

    clean_env = {k: v for k, v in os.environ.items() if k not in _SCRUB_ENV}
    if extra_env:
        clean_env.update(extra_env)
    clean_env["PYTHONDONTWRITEBYTECODE"] = "1"
    clean_env["HOLDOUT_TARGET_ROOT"] = str(repo_root.resolve())
    timeout_s = max(5, min(600, int(cfg.timeout_seconds)))
    t0 = time.monotonic()
    try:
        proc = subprocess.run(build_isolated_command(mount_dir, cfg), cwd=str(mount_dir), env=clean_env, capture_output=True, text=True, timeout=timeout_s)
        dur = round(time.monotonic() - t0, 3)
        ok = proc.returncode == 0
        return HoldoutResult(ok, "passed" if ok else "failed", cfg.repo, cfg.ref, cfg.mount_path, proc.returncode, dur, _scrub(proc.stdout[-800:], token), _scrub(proc.stderr[-800:], token))
    except subprocess.TimeoutExpired:
        return HoldoutResult(False, "timeout", cfg.repo, cfg.ref, cfg.mount_path, 124, round(time.monotonic() - t0, 3), error="holdout_timeout")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run isolated out-of-repo Holdout acceptance suite.")
    parser.add_argument("--repo-root", default=".")
    parser.add_argument("--config-json", default="{}")
    parser.add_argument("--token-env", default="HOLDOUT_READ_TOKEN")
    parser.add_argument("--git-host", default="https://github.com")
    parser.add_argument("--allow-local-repo", action="store_true")
    parser.add_argument("--skip-checkout", action="store_true")
    args = parser.parse_args(argv)
    cfg = parse_holdout_config(json.loads(args.config_json))
    token = os.environ.get(args.token_env, "") if args.token_env else ""
    res = run_holdout_acceptance(Path(args.repo_root), cfg, token=token, git_host=args.git_host, allow_local_repo=args.allow_local_repo, skip_checkout=args.skip_checkout)
    print(json.dumps(res.to_dict(), ensure_ascii=False))
    return 0 if res.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
