"""Path-level lease contracts and atomic CAS stores for parallel dispatch."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import json, os, re, subprocess, tempfile, time
from pathlib import Path
from typing import Any, Iterator, Protocol, Sequence

try:
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None  # type: ignore[assignment]

DEFAULT_LEASE_REF, ZERO_OID = "refs/ai-devkit/leases/state", "0" * 40
_REF_RE = re.compile(r"^refs/[A-Za-z0-9._/-]+$")


def normalize_lease_path(raw: str) -> str:
    """Normalize a repo-relative path or prefix, rejecting traversal and absolutes."""
    text = str(raw or "").strip().replace("\\", "/")
    if not text or text.startswith("/") or re.match(r"^[A-Za-z]:", text):
        raise ValueError(f"invalid_lease_path:{raw}")
    while text.startswith("./"):
        text = text[2:]
    text = re.sub(r"/+", "/", text).rstrip("/")
    if not text or text == ".":
        return "."
    parts = [p for p in text.split("/") if p]
    if ".." in parts:
        raise ValueError(f"lease_path_traversal:{raw}")
    return "/".join(parts)


def paths_overlap(left: str, right: str) -> bool:
    """Return True when two repo-relative paths or directory prefixes intersect."""
    def _strip(val: str) -> str:
        ps = normalize_lease_path(val).split("/")
        while ps and ps[-1] in ("**", "*"):
            ps.pop()
        return "/".join(ps) or "."
    a, b = _strip(left), _strip(right)
    return a == "." or b == "." or a == b or a.startswith(b + "/") or b.startswith(a + "/")


@dataclass(frozen=True)
class PathLease:
    work_item: str; paths: tuple[str, ...]; owner: str = ""; created_at: int = 0; expires_at: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {"work_item": self.work_item, "paths": list(self.paths), "owner": self.owner, "created_at": int(self.created_at), "expires_at": int(self.expires_at)}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> PathLease:
        paths = tuple(normalize_lease_path(str(p)) for p in (data.get("paths") or ()) if str(p).strip())
        return cls(str(data.get("work_item") or "").strip(), paths, str(data.get("owner") or "").strip(), int(data.get("created_at") or 0), int(data.get("expires_at") or 0))


def _prune_expired(state: dict[str, dict[str, Any]], now_ts: int) -> dict[str, PathLease]:
    active: dict[str, PathLease] = {}
    for key, raw in state.items():
        if isinstance(raw, dict):
            lease = PathLease.from_dict({**raw, "work_item": raw.get("work_item") or key})
            if lease.work_item and lease.paths and not (0 < lease.expires_at <= now_ts):
                active[lease.work_item] = lease
    return active


def find_lease_conflicts(candidate_paths: Sequence[str], active_leases: Sequence[PathLease], *, exclude_work_item: str = "") -> list[str]:
    cands = [normalize_lease_path(p) for p in candidate_paths if str(p).strip()]
    return sorted({l.work_item for l in active_leases if l.work_item != exclude_work_item and any(paths_overlap(c, p) for c in cands for p in l.paths)})


def _try_acquire_in_map(state: dict[str, dict[str, Any]], lease: PathLease, now_ts: int) -> tuple[bool, list[str], dict[str, dict[str, Any]]]:
    if not lease.work_item.strip():
        raise ValueError("lease_work_item_required")
    norm_paths = tuple(dict.fromkeys(normalize_lease_path(p) for p in lease.paths))
    if not norm_paths:
        raise ValueError("lease_paths_required")
    active = _prune_expired(state, now_ts)
    conflicts = find_lease_conflicts(norm_paths, list(active.values()), exclude_work_item=lease.work_item)
    if conflicts:
        return False, conflicts, {k: v.to_dict() for k, v in active.items()}
    active[lease.work_item] = PathLease(lease.work_item, norm_paths, lease.owner, lease.created_at or now_ts, lease.expires_at)
    return True, [], {k: v.to_dict() for k, v in sorted(active.items())}


class LeaseStore(Protocol):
    def list_active(self, *, now: int | None = None) -> list[PathLease]: ...
    def acquire(self, lease: PathLease, *, now: int | None = None) -> tuple[bool, list[str]]: ...
    def release(self, work_item: str) -> bool: ...


class FileLeaseStore:
    """Local JSON lease store guarded by advisory flock and atomic replace."""
    def __init__(self, path: Path | str) -> None:
        self.path, self.lock_path = Path(path), Path(path).with_name(f"{Path(path).name}.lock")

    @contextmanager
    def _locked(self) -> Iterator[None]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.lock_path.open("a+", encoding="utf-8") as fh:
            if fcntl is not None: fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try: yield
            finally:
                if fcntl is not None: fcntl.flock(fh.fileno(), fcntl.LOCK_UN)

    def _read(self) -> dict[str, dict[str, Any]]:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8")) if self.path.is_file() else {}
        except (OSError, json.JSONDecodeError):
            return {}
        return raw if isinstance(raw, dict) else {}

    def _write(self, state: dict[str, dict[str, Any]]) -> None:
        fd, tmp = tempfile.mkstemp(prefix=".leases.", dir=str(self.path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh: json.dump(state, fh, ensure_ascii=False, sort_keys=True)
            os.replace(tmp, self.path)
        finally:
            if os.path.exists(tmp): os.unlink(tmp)

    def list_active(self, *, now: int | None = None) -> list[PathLease]:
        ts = int(time.time()) if now is None else int(now)
        with self._locked():
            return sorted(_prune_expired(self._read(), ts).values(), key=lambda i: i.work_item)

    def acquire(self, lease: PathLease, *, now: int | None = None) -> tuple[bool, list[str]]:
        ts = int(time.time()) if now is None else int(now)
        with self._locked():
            ok, conflicts, next_state = _try_acquire_in_map(self._read(), lease, ts)
            if ok: self._write(next_state)
            return ok, conflicts

    def release(self, work_item: str) -> bool:
        with self._locked():
            state = self._read()
            if work_item not in state: return False
            del state[work_item]
            self._write(state)
            return True


class GitRefLeaseStore:
    """Atomic compare-and-swap lease store backed by a dedicated Git ref."""
    def __init__(self, repo_root: Path | str, *, ref_name: str = DEFAULT_LEASE_REF, max_retries: int = 5) -> None:
        if not _REF_RE.match(ref_name) or ".." in ref_name:
            raise ValueError(f"invalid_lease_ref:{ref_name}")
        self.repo_root, self.ref_name, self.max_retries = Path(repo_root), ref_name, max(1, int(max_retries))

    def _git(self, *args: str, input_text: str | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["git", "-C", str(self.repo_root), *args], input=input_text, capture_output=True, text=True)

    def _read_state(self) -> tuple[str, dict[str, dict[str, Any]]]:
        rev = self._git("rev-parse", "--verify", "-q", self.ref_name)
        if rev.returncode != 0: return "", {}
        oid = rev.stdout.strip()
        blob = self._git("cat-file", "-p", oid)
        try: raw = json.loads(blob.stdout) if blob.returncode == 0 else {}
        except json.JSONDecodeError: raw = {}
        return oid, raw if isinstance(raw, dict) else {}

    def _cas_write(self, old_oid: str, state: dict[str, dict[str, Any]]) -> bool:
        hashed = self._git("hash-object", "-w", "--stdin", input_text=json.dumps(state, ensure_ascii=False, sort_keys=True))
        if hashed.returncode != 0: raise RuntimeError(f"git_hash_object_failed:{hashed.stderr.strip()}")
        return self._git("update-ref", self.ref_name, hashed.stdout.strip(), old_oid or ZERO_OID).returncode == 0

    def list_active(self, *, now: int | None = None) -> list[PathLease]:
        ts = int(time.time()) if now is None else int(now)
        return sorted(_prune_expired(self._read_state()[1], ts).values(), key=lambda i: i.work_item)

    def acquire(self, lease: PathLease, *, now: int | None = None) -> tuple[bool, list[str]]:
        ts = int(time.time()) if now is None else int(now)
        for _ in range(self.max_retries):
            old_oid, state = self._read_state()
            ok, conflicts, next_state = _try_acquire_in_map(state, lease, ts)
            if not ok: return False, conflicts
            if self._cas_write(old_oid, next_state): return True, []
        return False, ["cas_contention"]

    def release(self, work_item: str) -> bool:
        for _ in range(self.max_retries):
            old_oid, state = self._read_state()
            if work_item not in state: return False
            del state[work_item]
            if self._cas_write(old_oid, state): return True
        return False
