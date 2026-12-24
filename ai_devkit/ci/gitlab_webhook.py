"""GitLab 19.0+ Standard Webhooks HMAC-SHA256 (`signing_token`) verifier & wakeup listener (stdlib-only)."""
from __future__ import annotations

import base64
from collections import OrderedDict
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
import time
from typing import Any, Callable, Mapping, Sequence

DEFAULT_WEBHOOK_PATH = "/webhook/gitlab"
DEFAULT_WEBHOOK_MAX_SKEW_SECONDS = 300
DEFAULT_WEBHOOK_FALLBACK_POLL_SECONDS = 300
DEFAULT_MAX_BODY_BYTES = 1_048_576
WAKEUP_EVENT_KINDS = frozenset({"merge_request", "pipeline", "note", "push"})


def parse_listen_address(raw: str) -> tuple[str, int]:
    """Parse `host:port` or `[ipv6]:port` bind address (fail-closed on malformed values)."""
    val = str(raw or "").strip()
    if val.startswith("["):
        end = val.find("]")
        if end < 0 or end + 2 > len(val) or val[end + 1] != ":":
            raise ValueError(f"Invalid webhook listen address '{val}'; expected [host]:port")
        host, port_s = val[1:end].strip(), val[end + 2 :].strip()
    elif ":" in val:
        host, port_s = (p.strip() for p in val.rsplit(":", 1))
    else:
        raise ValueError(f"Invalid webhook listen address '{val}'; expected host:port")
    if not host or not port_s.isdigit() or not (0 <= int(port_s) <= 65535):
        raise ValueError(f"Invalid webhook listen address '{val}'; expected host:port (0..65535)")
    return host, int(port_s)


def decode_webhook_secret(secret: str) -> bytes:
    """Decode Standard Webhooks `whsec_<base64>` secret (or raw UTF-8 secret) into HMAC key bytes."""
    tok = str(secret or "").strip()
    if not tok:
        raise ValueError("webhook signing_token must not be empty")
    if tok.startswith("whsec_"):
        raw_b64 = tok[6:]
        try:
            key = base64.b64decode(raw_b64, validate=True) if raw_b64 else b""
        except Exception as exc:
            raise ValueError("invalid base64 payload in whsec_ signing_token") from exc
        if not key:
            raise ValueError("decoded whsec_ signing_token is empty")
        return key
    return tok.encode("utf-8")


def sign_standard_webhook(secret: str, webhook_id: str, timestamp: int | str, body: bytes) -> str:
    """Compute Standard Webhooks HMAC-SHA256 signature (`v1,<base64>`)."""
    msg = f"{webhook_id}.{timestamp}.".encode("utf-8") + body
    return "v1," + base64.b64encode(hmac.new(decode_webhook_secret(secret), msg, hashlib.sha256).digest()).decode("ascii")


class ReplayGuard:
    """Bounded, thread-safe TTL cache rejecting replayed `webhook-id` deliveries."""

    def __init__(self, *, ttl_seconds: int = 600, max_entries: int = 4096) -> None:
        self.ttl_seconds = max(60, int(ttl_seconds))
        self.max_entries = max(32, int(max_entries))
        self._lock = threading.Lock()
        self._seen: OrderedDict[str, float] = OrderedDict()

    def check_and_record(self, webhook_id: str, *, now: float | None = None) -> bool:
        """Return True on first delivery of `webhook_id`, False if replayed within TTL."""
        wid = str(webhook_id or "").strip()
        if not wid:
            return False
        cur = time.time() if now is None else float(now)
        cutoff = cur - self.ttl_seconds
        with self._lock:
            while self._seen and next(iter(self._seen.values())) < cutoff:
                self._seen.popitem(last=False)
            if wid in self._seen:
                return False
            self._seen[wid] = cur
            while len(self._seen) > self.max_entries:
                self._seen.popitem(last=False)
            return True


def _split_secrets(secret: str | Sequence[str]) -> list[str]:
    if isinstance(secret, str):
        return [p.strip() for line in secret.splitlines() for p in line.split(",") if p.strip()]
    return [str(s).strip() for s in secret if str(s).strip()]


def verify_standard_webhook(
    secret: str | Sequence[str], *, webhook_id: str, timestamp: str, signature: str, body: bytes,
    now: float | None = None, max_skew_seconds: int = DEFAULT_WEBHOOK_MAX_SKEW_SECONDS,
    replay_guard: ReplayGuard | None = None,
) -> tuple[bool, str]:
    """Verify GitLab 19.0+ Standard Webhooks HMAC-SHA256 headers with anti-replay checks."""
    secrets = _split_secrets(secret)
    wid, ts_raw, sig_raw = str(webhook_id or "").strip(), str(timestamp or "").strip(), str(signature or "").strip()
    if not (secrets and wid and ts_raw and sig_raw):
        return False, "missing_headers"
    if not ts_raw.isdigit():
        return False, "invalid_timestamp"
    cur = time.time() if now is None else float(now)
    if abs(cur - int(ts_raw)) > max(1, int(max_skew_seconds)):
        return False, "timestamp_out_of_window"
    v1_tokens = [tok for tok in sig_raw.split() if tok.startswith("v1,") and len(tok) > 3]
    if not v1_tokens:
        return False, "invalid_signature_format"
    matched = False
    for sec in secrets:
        try:
            expected = sign_standard_webhook(sec, wid, ts_raw, body)
        except ValueError:
            continue
        if any(hmac.compare_digest(expected, cand) for cand in v1_tokens):
            matched = True
            break
    if not matched:
        return False, "signature_mismatch"
    if replay_guard is not None and not replay_guard.check_and_record(wid, now=cur):
        return False, "replay_detected"
    return True, "ok"


def extract_gitlab_webhook_event(payload: Mapping[str, Any], headers: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Extract normalized repo/event metadata from a verified GitLab webhook JSON payload."""
    kind = str(payload.get("object_kind") or "").strip().lower()
    hdrs = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
    proj = payload.get("project") if isinstance(payload.get("project"), Mapping) else {}
    mr_obj = payload.get("object_attributes") if kind == "merge_request" and isinstance(payload.get("object_attributes"), Mapping) else payload.get("merge_request")
    return {
        "object_kind": kind,
        "event_header": hdrs.get("x-gitlab-event", "").strip(),
        "project_id": str(proj.get("id") or payload.get("project_id") or "").strip(),
        "path_with_namespace": str(proj.get("path_with_namespace") or "").strip().strip("/"),
        "mr_iid": str(mr_obj.get("iid") or "").strip() if isinstance(mr_obj, Mapping) else "",
        "should_wake": kind in WAKEUP_EVENT_KINDS,
    }


def matches_watched_repos(event: Mapping[str, Any], watched_repos: Sequence[str]) -> bool:
    """Return True if event belongs to one of `watched_repos` (or if watch list is empty)."""
    if not watched_repos:
        return True
    watched = {str(r).strip().strip("/").lower() for r in watched_repos if str(r).strip()}
    pid = str(event.get("project_id") or "").strip().lower()
    path_ns = str(event.get("path_with_namespace") or "").strip().strip("/").lower()
    return (bool(pid) and pid in watched) or (bool(path_ns) and path_ns in watched)


class GitLabWebhookServer:
    """Lightweight stdlib HTTP server verifying GitLab Standard Webhooks to wake radar daemon."""

    def __init__(
        self, listen_addr: str, signing_token: str | Sequence[str], *, path: str = DEFAULT_WEBHOOK_PATH,
        watched_repos: Sequence[str] = (), wakeup_event: threading.Event | None = None,
        max_skew_seconds: int = DEFAULT_WEBHOOK_MAX_SKEW_SECONDS, max_body_bytes: int = DEFAULT_MAX_BODY_BYTES,
        on_event: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        host, port = parse_listen_address(listen_addr)
        secrets = _split_secrets(signing_token)
        if not secrets:
            raise ValueError("webhook signing_token is required (fail-closed)")
        for sec in secrets:
            decode_webhook_secret(sec)
        self.path = "/" + str(path or DEFAULT_WEBHOOK_PATH).lstrip("/")
        self.watched_repos = tuple(watched_repos)
        self.wakeup_event = wakeup_event if wakeup_event is not None else threading.Event()
        self.max_skew_seconds, self.max_body_bytes, self.on_event = max(1, int(max_skew_seconds)), max(1024, int(max_body_bytes)), on_event
        self.replay_guard = ReplayGuard(ttl_seconds=max(600, self.max_skew_seconds * 2))
        self._secrets, self._events_lock = secrets, threading.Lock()
        self._pending_events: list[dict[str, Any]] = []
        self._thread: threading.Thread | None = None
        owner = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _send_json(self, status: int, data: dict[str, Any]) -> None:
                raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self) -> None:
                ok_h = self.path.split("?", 1)[0] == "/healthz"
                self._send_json(200 if ok_h else 404, {"ok": ok_h, **({"mode": "webhook"} if ok_h else {"reason": "not_found"})})

            def do_POST(self) -> None:
                if self.path.split("?", 1)[0] != owner.path:
                    return self._send_json(404, {"ok": False, "reason": "not_found"})
                raw_len = (self.headers.get("Content-Length") or "").strip()
                if not raw_len.isdigit():
                    return self._send_json(400, {"ok": False, "reason": "invalid_content_length"})
                length = int(raw_len)
                if length > owner.max_body_bytes:
                    return self._send_json(413, {"ok": False, "reason": "payload_too_large"})
                body = self.rfile.read(length) if length > 0 else b""
                ok, reason = verify_standard_webhook(
                    owner._secrets, webhook_id=self.headers.get("webhook-id") or "",
                    timestamp=self.headers.get("webhook-timestamp") or "",
                    signature=self.headers.get("webhook-signature") or "",
                    body=body, max_skew_seconds=owner.max_skew_seconds, replay_guard=owner.replay_guard,
                )
                if not ok:
                    return self._send_json(401, {"ok": False, "reason": reason})
                try:
                    parsed = json.loads(body.decode("utf-8"))
                except Exception:
                    return self._send_json(400, {"ok": False, "reason": "invalid_json"})
                if not isinstance(parsed, Mapping):
                    return self._send_json(400, {"ok": False, "reason": "invalid_json_object"})
                ev = extract_gitlab_webhook_event(parsed, dict(self.headers.items()))
                if not ev["should_wake"]:
                    return self._send_json(202, {"ok": True, "queued": False, "reason": "ignored_event", "event": ev["object_kind"]})
                if not matches_watched_repos(ev, owner.watched_repos):
                    return self._send_json(202, {"ok": True, "queued": False, "reason": "repo_not_watched", "event": ev["object_kind"]})
                with owner._events_lock:
                    owner._pending_events = (owner._pending_events + [ev])[-256:]
                owner.wakeup_event.set()
                if owner.on_event is not None:
                    try:
                        owner.on_event(ev)
                    except Exception:
                        pass
                self._send_json(202, {"ok": True, "queued": True, "event": ev["object_kind"], "repo": ev["path_with_namespace"] or ev["project_id"]})

        class _Server(ThreadingHTTPServer):
            allow_reuse_address = True
            daemon_threads = True

        self._httpd = _Server((host, port), _Handler)

    @property
    def bound_address(self) -> tuple[str, int]:
        return str(self._httpd.server_address[0]), int(self._httpd.server_address[1])

    def start(self) -> None:
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(target=self._httpd.serve_forever, name="gitlab-webhook-server", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5.0)
            self._thread = None

    def drain_events(self) -> list[dict[str, Any]]:
        with self._events_lock:
            items = list(self._pending_events)
            self._pending_events.clear()
        return items
