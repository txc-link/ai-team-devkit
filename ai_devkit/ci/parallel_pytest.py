#!/usr/bin/env python3
"""Zero-dependency DB-safe parallel pytest runner for multi-core CI runners.

Splits discovered pytest files across parallel Python subprocess shards:
  - When PostgreSQL (configurable PG env keys) and `psycopg` are available,
    clones the already-migrated template database into an isolated per-shard
    PG database (`CREATE DATABASE ... TEMPLATE ...`) so ALL shards execute
    concurrently with zero cross-worker table contention, and drops shard DBs
    on exit (and on partial provisioning failure).
  - When PG cloning is unavailable (e.g. offline local runs), automatically
    groups DB-stateful test files into a single serial `shard-db` while
    LPT-balancing pure-unit test files across parallel shards.
  - Fail-closed: any shard returning a non-zero exit code (or raising) prints
    its full captured output and fails the entire run.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
from typing import Mapping
import urllib.parse
import uuid

DEFAULT_DB_STATEFUL_PATTERNS = (
    "DATABASE_URL",
    "TEST_PG_URL",
    "psycopg",
    "alembic",
    "create_engine",
    "sqlalchemy",
)
DEFAULT_PG_ENV_KEYS = (
    "DATABASE_URL",
    "TEST_PG_URL",
    "AI_DEVKIT_DATABASE_URL",
    "AI_DEVKIT_TEST_PG_URL",
)
_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")
_TRUTHY_VALUES = frozenset({"1", "true", "yes"})


def build_db_stateful_regex(extra_patterns: tuple[str, ...] | list[str] = ()) -> re.Pattern[str]:
    tokens: list[str] = []
    seen: set[str] = set()
    for raw in (*DEFAULT_DB_STATEFUL_PATTERNS, *extra_patterns):
        tok = str(raw).strip()
        if tok and tok not in seen:
            seen.add(tok)
            tokens.append(re.escape(tok))
    return re.compile(r"\b(?:" + "|".join(tokens) + r")\b")


def resolve_pg_env_keys(env_prefix: str = "", extra_keys: tuple[str, ...] | list[str] = ()) -> tuple[str, ...]:
    keys: list[str] = []
    p = env_prefix.upper().strip("_")
    candidates: list[str] = list(extra_keys)
    if p and p != "AI_DEVKIT":
        candidates.extend((f"{p}_DATABASE_URL", f"{p}_TEST_PG_URL"))
    candidates.extend(DEFAULT_PG_ENV_KEYS)
    for k in candidates:
        name = str(k).strip()
        if name and name not in keys:
            keys.append(name)
    return tuple(keys)


def _lookup_prefixed_env(suffix: str, env_prefix: str, env: Mapping[str, str]) -> str:
    p = env_prefix.upper().strip("_")
    names = ["AI_DEVKIT_" + suffix]
    if p and p != "AI_DEVKIT":
        names.append(f"{p}_{suffix}")
    for name in names:
        val = str(env.get(name) or "").strip()
        if val:
            return val
    return ""


def _resolve_workers(workers: int | None, env_prefix: str, env: Mapping[str, str]) -> int:
    if workers is not None:
        return max(1, int(workers))
    raw = _lookup_prefixed_env("PYTEST_WORKERS", env_prefix, env)
    if raw:
        try:
            return max(1, int(raw))
        except ValueError:
            pass
    return min(8, max(2, (os.cpu_count() or 4) // 2))


def _resolve_shard_timeout(shard_timeout: int | None, env_prefix: str, env: Mapping[str, str]) -> int:
    if shard_timeout is not None:
        return max(30, int(shard_timeout))
    raw = _lookup_prefixed_env("PYTEST_SHARD_TIMEOUT", env_prefix, env)
    if raw:
        try:
            return max(30, int(raw))
        except ValueError:
            pass
    return 600


def discover_test_files(targets: list[str]) -> list[Path]:
    seen: set[Path] = set()
    files: list[Path] = []
    for raw in targets:
        p = Path(raw)
        if p.is_file():
            rp = p.resolve()
            if rp not in seen:
                seen.add(rp)
                files.append(p)
        elif p.is_dir():
            for child in sorted(p.rglob("*.py")):
                name = child.name
                if not (name.startswith("test_") or name.endswith("_test.py")):
                    continue
                rp = child.resolve()
                if rp not in seen:
                    seen.add(rp)
                    files.append(child)
    return files


def is_db_stateful_test(path: Path, pattern_re: re.Pattern[str] | None = None) -> bool:
    rx = pattern_re if pattern_re is not None else build_db_stateful_regex()
    try:
        text = path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return True  # fail-closed: isolate unreadable files in serial DB shard
    return bool(rx.search(text))


def rewrite_pg_url_db(url: str, new_db: str) -> str:
    parsed = urllib.parse.urlsplit(url)
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, f"/{new_db}", parsed.query, parsed.fragment))


def _is_pg_url(url: str) -> bool:
    return url.startswith(("postgresql", "postgres://"))


def _normalize_psycopg_dsn(url: str) -> str:
    for pfx in ("postgresql+psycopg://", "postgresql+psycopg2://", "postgres://"):
        if url.startswith(pfx):
            return "postgresql://" + url[len(pfx) :]
    return url


def _detect_pg_template(
    pg_env_keys: tuple[str, ...],
    env: Mapping[str, str],
    *,
    disable_pg_shards: bool = False,
) -> tuple[str, str] | None:
    if disable_pg_shards:
        return None
    for key in pg_env_keys:
        raw = str(env.get(key) or "").strip()
        if _is_pg_url(raw):
            parsed = urllib.parse.urlsplit(raw)
            dbname = parsed.path.lstrip("/")
            if dbname and _IDENT_RE.match(dbname):
                return raw, dbname
    return None


def _drop_pg_shard_dbs(shard_dbs: dict[str, str], admin_dsn: str) -> None:
    if not shard_dbs or not admin_dsn:
        return
    try:
        import psycopg
        from psycopg import sql

        with psycopg.connect(admin_dsn, autocommit=True, connect_timeout=5) as conn:
            with conn.cursor() as cur:
                for db_name in shard_dbs.values():
                    if not _IDENT_RE.match(db_name):
                        continue
                    cur.execute(
                        "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                        "WHERE datname = %s AND pid <> pg_backend_pid()",
                        (db_name,),
                    )
                    cur.execute(sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(db_name)))
    except Exception:
        pass


def _provision_pg_shard_dbs(
    shard_names: list[str],
    *,
    pg_env_keys: tuple[str, ...],
    env: Mapping[str, str],
    db_prefix: str = "devkit_ps",
    disable_pg_shards: bool = False,
) -> tuple[dict[str, str], str, str] | None:
    """Clone template PG database into one isolated DB per shard."""
    detected = _detect_pg_template(pg_env_keys, env, disable_pg_shards=disable_pg_shards)
    if not detected:
        return None
    raw_url, template_db = detected
    try:
        import psycopg
        from psycopg import sql
    except Exception:
        return None

    clean_prefix = re.sub(r"[^A-Za-z0-9_]", "_", db_prefix.strip())[:24] or "devkit_ps"
    if not clean_prefix[0].isalpha() and clean_prefix[0] != "_":
        clean_prefix = f"d_{clean_prefix}"
    admin_dsn = _normalize_psycopg_dsn(rewrite_pg_url_db(raw_url, "postgres"))
    suffix = uuid.uuid4().hex[:8]
    created: dict[str, str] = {}
    try:
        with psycopg.connect(admin_dsn, autocommit=True, connect_timeout=5) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                    "WHERE datname = %s AND pid <> pg_backend_pid() AND state = 'idle'",
                    (template_db,),
                )
                for idx, sname in enumerate(shard_names, start=1):
                    db_name = f"{clean_prefix}_{suffix}_{idx}"
                    if not _IDENT_RE.match(db_name):
                        raise ValueError(f"invalid shard db name: {db_name}")
                    cur.execute(
                        sql.SQL("CREATE DATABASE {} TEMPLATE {}").format(
                            sql.Identifier(db_name), sql.Identifier(template_db)
                        )
                    )
                    created[sname] = db_name
        return created, admin_dsn, template_db
    except Exception as exc:
        print(f"[parallel_pytest] WARN: PG shard cloning unavailable ({exc})", file=sys.stderr)
        _drop_pg_shard_dbs(created, admin_dsn)
        return None


def _pack_lpt(files: list[Path], slots: int, prefix: str = "shard") -> list[tuple[str, list[Path]]]:
    buckets: list[list[Path]] = [[] for _ in range(min(max(1, slots), len(files)))]
    weights = [0] * len(buckets)
    sized = sorted(files, key=lambda p: (-(p.stat().st_size if p.exists() else 0), str(p)))
    for f in sized:
        idx = min(range(len(buckets)), key=lambda i: weights[i])
        buckets[idx].append(f)
        weights[idx] += f.stat().st_size if f.exists() else 1
    return [(f"{prefix}-{i}", b) for i, b in enumerate(buckets, start=1) if b]


def partition_test_files(
    files: list[Path],
    workers: int,
    *,
    isolate_db_per_shard: bool = False,
    db_pattern_re: re.Pattern[str] | None = None,
) -> list[tuple[str, list[Path]]]:
    """Partition `files` into balanced parallel shards (with DB-serial fallback when not PG-isolated)."""
    if not files:
        return []
    n_workers = max(1, int(workers))
    if n_workers == 1 or len(files) == 1:
        return [("shard-all", list(files))]
    if isolate_db_per_shard:
        return _pack_lpt(files, n_workers, prefix="shard")

    db_files: list[Path] = []
    unit_files: list[Path] = []
    for f in files:
        if is_db_stateful_test(f, db_pattern_re):
            db_files.append(f)
        else:
            unit_files.append(f)

    shards: list[tuple[str, list[Path]]] = []
    if db_files:
        shards.append(("shard-db", sorted(db_files, key=lambda p: str(p))))
    pure_slots = max(1, n_workers - (1 if db_files else 0))
    if unit_files:
        shards.extend(_pack_lpt(unit_files, pure_slots, prefix="shard"))
    return shards


def _build_shard_env(
    shard_db: str | None,
    pg_env_keys: tuple[str, ...],
    base_env: Mapping[str, str],
) -> dict[str, str]:
    env = dict(base_env)
    if shard_db:
        for key in pg_env_keys:
            raw = str(env.get(key) or "").strip()
            if _is_pg_url(raw):
                env[key] = rewrite_pg_url_db(raw, shard_db)
    return env


def _run_shard(
    name: str,
    files: list[Path],
    base_tmp: Path,
    extra_args: list[str],
    *,
    pg_env_keys: tuple[str, ...],
    base_env: Mapping[str, str],
    shard_db: str | None = None,
    shard_timeout: int = 600,
) -> dict[str, object]:
    shard_tmp = base_tmp / name
    cmd = [
        sys.executable,
        "-m",
        "pytest",
        "-q",
        f"--basetemp={shard_tmp}",
        *extra_args,
        *(str(f) for f in files),
    ]
    t0 = time.monotonic()
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            env=_build_shard_env(shard_db, pg_env_keys, base_env),
            timeout=shard_timeout,
        )
        return {
            "name": name,
            "file_count": len(files),
            "returncode": proc.returncode,
            "elapsed": time.monotonic() - t0,
            "stdout": proc.stdout or "",
            "stderr": proc.stderr or "",
        }
    except subprocess.TimeoutExpired as exc:
        return {
            "name": name,
            "file_count": len(files),
            "returncode": 124,
            "elapsed": time.monotonic() - t0,
            "stdout": (exc.stdout or "") if isinstance(exc.stdout, str) else "",
            "stderr": f"[parallel_pytest] shard {name} timed out after {shard_timeout}s\n",
        }
    except Exception as exc:
        return {
            "name": name,
            "file_count": len(files),
            "returncode": 1,
            "elapsed": time.monotonic() - t0,
            "stdout": "",
            "stderr": f"[parallel_pytest] shard {name} raised exception: {exc}\n",
        }


def run_parallel_pytest(
    targets: list[str],
    *,
    workers: int | None = None,
    extra_args: list[str] | None = None,
    shard_timeout: int | None = None,
    db_prefix: str = "devkit_ps",
    db_patterns: tuple[str, ...] | list[str] = (),
    pg_env_keys: tuple[str, ...] | list[str] = (),
    env_prefix: str = "AI_DEVKIT",
    disable_pg_shards: bool = False,
    require_pg_shards: bool = False,
    env: Mapping[str, str] | None = None,
) -> int:
    src_env = dict(env if env is not None else os.environ)
    files = discover_test_files(targets)
    if not files:
        print(f"[parallel_pytest] FAIL: no test files discovered under {targets}", file=sys.stderr)
        return 1

    eff_workers = _resolve_workers(workers, env_prefix, src_env)
    eff_timeout = _resolve_shard_timeout(shard_timeout, env_prefix, src_env)
    eff_disable_pg = disable_pg_shards or (
        _lookup_prefixed_env("PYTEST_DISABLE_PG_SHARDS", env_prefix, src_env).lower() in _TRUTHY_VALUES
    )
    eff_require_pg = require_pg_shards or (
        _lookup_prefixed_env("PYTEST_REQUIRE_PG_SHARDS", env_prefix, src_env).lower() in _TRUTHY_VALUES
    )
    eff_pg_keys = resolve_pg_env_keys(env_prefix, pg_env_keys)
    db_rx = build_db_stateful_regex(db_patterns)
    pytest_args = list(extra_args or [])

    if eff_workers == 1 or len(files) == 1:
        proc = subprocess.run([sys.executable, "-m", "pytest", "-q", *pytest_args, *(str(f) for f in files)], env=src_env)
        return proc.returncode

    t_start = time.monotonic()
    pg_configured = _detect_pg_template(eff_pg_keys, src_env, disable_pg_shards=eff_disable_pg) is not None
    provisional_names = [f"shard-{i}" for i in range(1, min(eff_workers, len(files)) + 1)]
    pg_prov = (
        _provision_pg_shard_dbs(
            provisional_names,
            pg_env_keys=eff_pg_keys,
            env=src_env,
            db_prefix=db_prefix,
            disable_pg_shards=eff_disable_pg,
        )
        if pg_configured
        else None
    )
    shard_dbs: dict[str, str] = {}
    admin_dsn = ""
    if pg_prov is not None:
        shard_dbs, admin_dsn, template_db = pg_prov
        shards = partition_test_files(files, len(shard_dbs), isolate_db_per_shard=True, db_pattern_re=db_rx)
        mode_note = f"pg-isolated({template_db} -> {len(shards)} DBs)"
    elif pg_configured:
        if eff_require_pg:
            print("[parallel_pytest] FAIL: require_pg_shards enabled but PG shard cloning failed", file=sys.stderr)
            return 1
        print("[parallel_pytest] WARN: running serially on shared PG DB to prevent cross-worker contention", file=sys.stderr)
        proc = subprocess.run([sys.executable, "-m", "pytest", "-q", *pytest_args, *(str(f) for f in files)], env=src_env)
        return proc.returncode
    else:
        shards = partition_test_files(files, eff_workers, isolate_db_per_shard=False, db_pattern_re=db_rx)
        mode_note = "offline(serial-db-shard)"

    try:
        with tempfile.TemporaryDirectory(prefix="devkit-pytest-shards-") as tmpdir:
            base_tmp = Path(tmpdir)
            with concurrent.futures.ThreadPoolExecutor(max_workers=len(shards)) as pool:
                futs = [
                    pool.submit(
                        _run_shard,
                        name,
                        sfiles,
                        base_tmp,
                        pytest_args,
                        pg_env_keys=eff_pg_keys,
                        base_env=src_env,
                        shard_db=shard_dbs.get(name),
                        shard_timeout=eff_timeout,
                    )
                    for name, sfiles in shards
                ]
                results = [f.result(timeout=eff_timeout + 30) for f in futs]
    finally:
        _drop_pg_shard_dbs(shard_dbs, admin_dsn)

    wall = time.monotonic() - t_start
    failed = [r for r in results if int(r["returncode"]) != 0]

    print(
        f"[parallel_pytest] {len(files)} files across {len(shards)} shard(s) [{mode_note}] "
        f"finished in {wall:.2f}s (failed_shards={len(failed)})"
    )
    for r in results:
        summary_line = ""
        for ln in reversed(str(r["stdout"]).splitlines()):
            if ln.strip():
                summary_line = ln.strip()
                break
        print(f"  - {r['name']:10s} files={r['file_count']:2d} rc={r['returncode']} {r['elapsed']:5.2f}s | {summary_line}")

    if failed:
        for r in failed:
            print(f"\n=== FAILED SHARD: {r['name']} (rc={r['returncode']}) ===", file=sys.stderr)
            if r["stdout"]:
                print(r["stdout"], file=sys.stderr)
            if r["stderr"]:
                print(r["stderr"], file=sys.stderr)
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run pytest files in DB-safe parallel shards.")
    parser.add_argument("targets", nargs="+", help="Test directories or files (e.g. tests/unit).")
    parser.add_argument("--workers", type=int, default=None)
    parser.add_argument("--shard-timeout", type=int, default=None)
    parser.add_argument("--db-prefix", default="devkit_ps")
    parser.add_argument("--db-pattern", action="append", default=[])
    parser.add_argument("--pg-env-key", action="append", default=[])
    parser.add_argument("--env-prefix", default="AI_DEVKIT")
    parser.add_argument("--disable-pg-shards", action="store_true")
    parser.add_argument("--require-pg-shards", action="store_true")
    args, extra = parser.parse_known_args(argv)
    if extra and extra[0] == "--":
        extra = extra[1:]
    return run_parallel_pytest(
        args.targets,
        workers=args.workers,
        extra_args=extra,
        shard_timeout=args.shard_timeout,
        db_prefix=args.db_prefix,
        db_patterns=args.db_pattern,
        pg_env_keys=args.pg_env_key,
        env_prefix=args.env_prefix,
        disable_pg_shards=args.disable_pg_shards,
        require_pg_shards=args.require_pg_shards,
    )


if __name__ == "__main__":
    raise SystemExit(main())
