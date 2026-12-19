"""Mirror-aware, lockfile-keyed incremental dependency cache for self-hosted CI."""
from __future__ import annotations

import contextlib
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
from typing import Any, Iterator

try:
    import fcntl
except ImportError:  # pragma: no cover - POSIX runners only
    fcntl = None  # type: ignore[assignment]

DEFAULT_NPM_ORIGIN = "https://registry.npmjs.org"


def resolve_cache_root(override: str = "", *, cfg_cache_dir: str = "") -> Path:
    for raw in (override, cfg_cache_dir, os.environ.get("AI_DEVKIT_CI_CACHE_DIR", "")):
        val = str(raw or "").strip()
        if val:
            return Path(val).expanduser().resolve()
    tool_cache = (os.environ.get("RUNNER_TOOL_CACHE") or "").strip()
    if tool_cache:
        return Path(tool_cache).expanduser().resolve() / "ai-devkit-ci-cache"
    return Path.home() / ".cache" / "ai-devkit-ci-cache"


def _sha256_file_no_cr(path: Path) -> str:
    return hashlib.sha256(path.read_bytes().replace(b"\r", b"")).hexdigest() if path.is_file() else ""


def _norm_registry(url: str) -> str:
    val = (url or "").strip().rstrip("/")
    return val if val and val.lower() not in ("undefined", "null") else ""


def effective_npm_registry(override: str = "", *, cfg_registry: str = "") -> str:
    for candidate in (
        override,
        cfg_registry,
        os.environ.get("AI_DEVKIT_NPM_REGISTRY", ""),
        os.environ.get("NPM_CONFIG_REGISTRY", ""),
        os.environ.get("npm_config_registry", ""),
    ):
        norm = _norm_registry(candidate)
        if norm:
            return norm
    try:
        proc = subprocess.run(["npm", "config", "get", "registry"], capture_output=True, text=True, timeout=10)
        if proc.returncode == 0:
            return _norm_registry(proc.stdout)
    except Exception:
        pass
    return ""


def rewrite_lockfile_registry(lock_text: str, registry: str) -> str:
    norm = _norm_registry(registry)
    if not norm or norm == DEFAULT_NPM_ORIGIN:
        return lock_text
    return lock_text.replace(f'"{DEFAULT_NPM_ORIGIN}/', f'"{norm}/')


@contextlib.contextmanager
def _file_lock(lock_path: Path) -> Iterator[None]:
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+", encoding="utf-8") as fh:
        if fcntl is not None:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            if fcntl is not None:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _hardlink_or_copy(src: str, dst: str) -> str:
    try:
        os.link(src, dst)
        return dst
    except OSError:
        return shutil.copy2(src, dst)


def _materialize_node_modules(link_path: Path, target_dir: Path, link_mode: str = "symlink") -> None:
    if link_path.is_symlink() or link_path.is_file():
        link_path.unlink()
    elif link_path.exists():
        shutil.rmtree(link_path)
    if link_mode == "hardlink":
        shutil.copytree(target_dir, link_path, symlinks=True, copy_function=_hardlink_or_copy)
    else:
        link_path.symlink_to(target_dir)


def ensure_node_deps(
    *,
    project_dir: Path,
    bucket: str,
    legacy_peer_deps: bool = False,
    omit_dev: bool = False,
    prebaked_dir: Path | None = None,
    registry: str = "",
    cache_dir: str = "",
    link_mode: str = "symlink",
) -> dict[str, Any]:
    if link_mode not in ("symlink", "hardlink"):
        raise ValueError(f"Unsupported link_mode: {link_mode}")
    t0 = time.monotonic()
    proj = project_dir.resolve()
    lock_src = proj / "package-lock.json"
    pkg_src = proj / "package.json"
    if not lock_src.is_file() or not pkg_src.is_file():
        raise FileNotFoundError(f"Missing package.json or package-lock.json in {proj}")
    cur_sha = _sha256_file_no_cr(lock_src)
    nm_link = proj / "node_modules"

    if prebaked_dir is not None:
        pb_nm = prebaked_dir / "node_modules"
        pb_sha = _sha256_file_no_cr(prebaked_dir / "package-lock.json")
        if pb_sha and pb_sha == cur_sha and pb_nm.is_dir():
            _materialize_node_modules(nm_link, pb_nm, link_mode)
            return {"mode": "prebaked_hit", "bucket": bucket, "sha256": cur_sha, "target": str(pb_nm)}

    cache_root = resolve_cache_root(cache_dir)
    bucket_dir = cache_root / "node" / bucket
    bucket_nm = bucket_dir / "node_modules"
    bucket_sha_file = bucket_dir / "package-lock.sha256"
    npm_cache_dir = cache_root / "npm-cache"
    eff_reg = effective_npm_registry(registry)
    lock_raw = lock_src.read_text(encoding="utf-8")
    rewritten_lock = rewrite_lockfile_registry(lock_raw, eff_reg)
    used_mirror = rewritten_lock != lock_raw

    with _file_lock(cache_root / "locks" / f"node-{bucket}.lock"):
        cached_sha = bucket_sha_file.read_text(encoding="utf-8").strip() if bucket_sha_file.is_file() else ""
        if cached_sha == cur_sha and bucket_nm.is_dir():
            _materialize_node_modules(nm_link, bucket_nm, link_mode)
            return {"mode": "cache_hit", "bucket": bucket, "sha256": cur_sha, "target": str(bucket_nm)}

        bucket_dir.mkdir(parents=True, exist_ok=True)
        npm_cache_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(pkg_src, bucket_dir / "package.json")
        (bucket_dir / "package-lock.json").write_text(rewritten_lock, encoding="utf-8")
        if not bucket_nm.is_dir() and prebaked_dir is not None and (prebaked_dir / "node_modules").is_dir():
            shutil.copytree(prebaked_dir / "node_modules", bucket_nm, symlinks=True)

        env = os.environ.copy()
        env["npm_config_cache"] = str(npm_cache_dir)
        env["npm_config_prefer_offline"] = "true"
        if eff_reg:
            env["npm_config_registry"] = eff_reg
        flags = ["--prefer-offline", "--no-audit", "--no-fund"]
        if legacy_peer_deps:
            flags.append("--legacy-peer-deps")
        if omit_dev:
            flags.append("--omit=dev")

        has_existing = bucket_nm.is_dir()
        mode = "incremental_install" if has_existing else "cold_ci"
        proc = subprocess.run(["npm", "install" if has_existing else "ci", *flags], cwd=str(bucket_dir), env=env)
        if proc.returncode != 0 and has_existing:
            mode = "fallback_ci"
            proc = subprocess.run(["npm", "ci", *flags], cwd=str(bucket_dir), env=env)
        if proc.returncode != 0 and used_mirror:
            mode = "mirror_fallback_ci"
            (bucket_dir / "package-lock.json").write_text(lock_raw, encoding="utf-8")
            fb_env = env.copy()
            fb_env.pop("NPM_CONFIG_REGISTRY", None)
            fb_env["npm_config_registry"] = DEFAULT_NPM_ORIGIN
            proc = subprocess.run(["npm", "ci", *flags], cwd=str(bucket_dir), env=fb_env)
        if proc.returncode != 0:
            raise RuntimeError(f"npm install failed for node:{bucket} (exit={proc.returncode})")
        bucket_sha_file.write_text(cur_sha + "\n", encoding="utf-8")

    _materialize_node_modules(nm_link, bucket_nm, link_mode)
    elapsed = round(time.monotonic() - t0, 2)
    return {"mode": mode, "bucket": bucket, "sha256": cur_sha, "target": str(bucket_nm), "elapsed_s": elapsed}


def ensure_python_venv(
    *,
    bucket: str,
    requirements: Path | None = None,
    extras: list[str] | None = None,
    index_url: str = "",
    cache_dir: str = "",
) -> dict[str, Any]:
    t0 = time.monotonic()
    req_bytes = requirements.read_bytes().replace(b"\r", b"") if (requirements and requirements.is_file()) else b""
    sorted_extras = sorted(e.strip() for e in (extras or []) if e.strip())
    spec_raw = f"{sys.version_info.major}.{sys.version_info.minor}\n".encode("utf-8") + req_bytes + b"\n" + "\n".join(sorted_extras).encode("utf-8")
    spec_sha = hashlib.sha256(spec_raw).hexdigest()

    cache_root = resolve_cache_root(cache_dir)
    venv_dir = cache_root / "venv" / bucket
    bin_dir = venv_dir / ("Scripts" if os.name == "nt" else "bin")
    venv_py = bin_dir / ("python.exe" if os.name == "nt" else "python")
    stamp_file = venv_dir / ".spec.sha256"
    pip_cache = cache_root / "pip-cache"
    eff_index = _norm_registry(index_url or os.environ.get("AI_DEVKIT_PIP_INDEX_URL", ""))

    mode = "venv_hit"
    with _file_lock(cache_root / "locks" / f"venv-{bucket}.lock"):
        cached_sha = stamp_file.read_text(encoding="utf-8").strip() if stamp_file.is_file() else ""
        if cached_sha != spec_sha or not venv_py.is_file():
            mode = "venv_update" if venv_py.is_file() else "venv_create"
            pip_cache.mkdir(parents=True, exist_ok=True)
            if not venv_py.is_file():
                subprocess.run([sys.executable, "-m", "venv", str(venv_dir)], check=True)
            cmd = [str(venv_py), "-m", "pip", "install", "--cache-dir", str(pip_cache)]
            if eff_index:
                cmd.extend(["-i", eff_index])
            if requirements is not None:
                cmd.extend(["-r", str(requirements)])
            cmd.extend(sorted_extras)
            proc = subprocess.run(cmd)
            if proc.returncode != 0:
                raise RuntimeError(f"pip install failed for python:{bucket} (exit={proc.returncode})")
            stamp_file.write_text(spec_sha + "\n", encoding="utf-8")

    gh_path = os.environ.get("GITHUB_PATH", "")
    if gh_path:
        with Path(gh_path).open("a", encoding="utf-8") as fh:
            fh.write(f"{bin_dir}\n")
    gh_env = os.environ.get("GITHUB_ENV", "")
    if gh_env:
        with Path(gh_env).open("a", encoding="utf-8") as fh:
            fh.write(f"VIRTUAL_ENV={venv_dir}\n")
    return {"mode": mode, "bucket": bucket, "sha256": spec_sha, "venv_dir": str(venv_dir), "elapsed_s": round(time.monotonic() - t0, 2)}
