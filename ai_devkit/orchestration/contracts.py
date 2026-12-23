"""Typed contracts and HMAC-SHA256 replay-safe signing for orchestration adapters."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
import hashlib, hmac, time
from typing import Any


@dataclass(frozen=True)
class TaskSpec:
    task_id: str; kind: str; repo: str; ref: str; title: str; description: str
    agent: str = ""; priority: str = "high"; allowed_paths: tuple[str, ...] = ()
    skill_fingerprint: str = ""; metadata: dict[str, Any] = field(default_factory=dict); schema: str = "devkit.task/v1"
    def to_dict(self) -> dict[str, Any]: return asdict(self)


@dataclass(frozen=True)
class EventEnvelope:
    kind: str; repo: str; head_sha: str; run_url: str = ""
    payload: dict[str, Any] = field(default_factory=dict); schema: str = "devkit.event/v1"
    def to_dict(self) -> dict[str, Any]: return asdict(self)


@dataclass(frozen=True)
class DispatchResult:
    ok: bool; backend: str; action: str; external_id: str = ""; status: str = ""; url: str = ""; detail: str = ""


def sign_hmac_sha256(secret: str, timestamp: str, body: bytes) -> str:
    digest = hmac.new(secret.encode("utf-8"), f"{timestamp}.".encode("utf-8") + body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def verify_hmac_sha256(secret: str, timestamp: str, body: bytes, signature: str, *, now: int | None = None, max_skew_seconds: int = 300) -> bool:
    if not (secret and timestamp and signature):
        return False
    try:
        ts_val = int(str(timestamp).strip())
    except ValueError:
        return False
    cur = int(time.time()) if now is None else int(now)
    return abs(cur - ts_val) <= max(1, int(max_skew_seconds)) and hmac.compare_digest(sign_hmac_sha256(secret, str(ts_val), body), str(signature).strip())
