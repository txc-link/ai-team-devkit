"""Unit & integration tests for GitLab 19.0+ Standard Webhooks HMAC-SHA256 wakeup listener."""
from __future__ import annotations

import base64
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request

from ai_devkit.ci import gitlab_radar_daemon, gitlab_webhook
from ai_devkit.forge.gitlab_client import GitLabClient

TEST_SECRET = "whsec_" + base64.b64encode(b"0123456789abcdef0123456789abcdef").decode("ascii")
ALT_SECRET = "whsec_" + base64.b64encode(b"fedcba9876543210fedcba9876543210").decode("ascii")


def _http_call(url: str, *, method: str = "GET", data: bytes | None = None, headers: dict[str, str] | None = None) -> tuple[int, dict]:
    req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read().decode("utf-8"))
        finally:
            exc.close()


class _NoopGitLabClient(GitLabClient):
    def __init__(self, project_id: str = "org/app") -> None:
        super().__init__(project_id, "glpat-noop", api_url="https://gl.example/api/v4")

    def req(self, method: str, path: str, body: dict | None = None):  # type: ignore[override]
        return [] if "merge_requests" in path else {}


class GitLabWebhookHmacTests(unittest.TestCase):
    def test_standard_webhook_hmac_verification_tamper_skew_rotation_and_replay(self) -> None:
        body = json.dumps({"object_kind": "merge_request", "project": {"id": 42, "path_with_namespace": "org/app"}}).encode("utf-8")
        now = 1700000100
        ts = str(now - 10)
        wid = "msg_01J0TEST0001"
        sig = gitlab_webhook.sign_standard_webhook(TEST_SECRET, wid, ts, body)
        self.assertTrue(sig.startswith("v1,"))

        guard = gitlab_webhook.ReplayGuard(ttl_seconds=600)

        # Tampered body fails BEFORE poisoning replay cache.
        ok_bad, reason_bad = gitlab_webhook.verify_standard_webhook(
            TEST_SECRET, webhook_id=wid, timestamp=ts, signature=sig, body=body + b" ", now=now, replay_guard=guard
        )
        self.assertFalse(ok_bad)
        self.assertEqual(reason_bad, "signature_mismatch")

        # Valid signed delivery succeeds with the same webhook_id (proving unauth request didn't poison cache).
        ok, reason = gitlab_webhook.verify_standard_webhook(
            TEST_SECRET, webhook_id=wid, timestamp=ts, signature=sig, body=body, now=now, replay_guard=guard
        )
        self.assertTrue(ok, reason)

        # Exact replay within window is deterministically rejected.
        ok_rep, reason_rep = gitlab_webhook.verify_standard_webhook(
            TEST_SECRET, webhook_id=wid, timestamp=ts, signature=sig, body=body, now=now + 5, replay_guard=guard
        )
        self.assertFalse(ok_rep)
        self.assertEqual(reason_rep, "replay_detected")

        # Expired and future timestamps outside skew window rejected.
        old_ts = str(now - 301)
        old_sig = gitlab_webhook.sign_standard_webhook(TEST_SECRET, "msg_old", old_ts, body)
        self.assertEqual(
            gitlab_webhook.verify_standard_webhook(TEST_SECRET, webhook_id="msg_old", timestamp=old_ts, signature=old_sig, body=body, now=now),
            (False, "timestamp_out_of_window"),
        )
        fut_ts = str(now + 305)
        fut_sig = gitlab_webhook.sign_standard_webhook(TEST_SECRET, "msg_fut", fut_ts, body)
        self.assertEqual(
            gitlab_webhook.verify_standard_webhook(TEST_SECRET, webhook_id="msg_fut", timestamp=fut_ts, signature=fut_sig, body=body, now=now),
            (False, "timestamp_out_of_window"),
        )

        # Space-separated rotated signatures and secret list succeed.
        rot_sig = f"v1,invalidbase64== {gitlab_webhook.sign_standard_webhook(ALT_SECRET, 'msg_rot', ts, body)}"
        self.assertEqual(
            gitlab_webhook.verify_standard_webhook([TEST_SECRET, ALT_SECRET], webhook_id="msg_rot", timestamp=ts, signature=rot_sig, body=body, now=now),
            (True, "ok"),
        )

        # Malformed whsec_ secret or non-integer timestamp fail closed.
        with self.assertRaises(ValueError):
            gitlab_webhook.decode_webhook_secret("whsec_not*valid*base64")
        self.assertEqual(
            gitlab_webhook.verify_standard_webhook(TEST_SECRET, webhook_id="msg_badts", timestamp="abc", signature=sig, body=body, now=now),
            (False, "invalid_timestamp"),
        )

    def test_webhook_server_rejects_unauthenticated_replay_and_wakes_on_valid_event(self) -> None:
        wakeup = threading.Event()
        srv = gitlab_webhook.GitLabWebhookServer(
            "127.0.0.1:0",
            TEST_SECRET,
            watched_repos=("org/app", "42"),
            wakeup_event=wakeup,
            max_body_bytes=4096,
        )
        srv.start()
        try:
            host, port = srv.bound_address
            base = f"http://{host}:{port}"

            st_h, body_h = _http_call(f"{base}/healthz")
            self.assertEqual(st_h, 200)
            self.assertTrue(body_h["ok"])

            payload = json.dumps({
                "object_kind": "merge_request",
                "project": {"id": 42, "path_with_namespace": "org/app"},
                "object_attributes": {"iid": 7},
            }).encode("utf-8")
            ts = str(int(time.time()))

            # Plaintext X-Gitlab-Token without HMAC headers is rejected (no downgrade).
            st_plain, body_plain = _http_call(
                f"{base}/webhook/gitlab",
                method="POST",
                data=payload,
                headers={"Content-Type": "application/json", "X-Gitlab-Token": TEST_SECRET},
            )
            self.assertEqual(st_plain, 401)
            self.assertEqual(body_plain["reason"], "missing_headers")
            self.assertFalse(wakeup.is_set())

            # Oversized payload rejected with 413.
            st_big, _ = _http_call(
                f"{base}/webhook/gitlab",
                method="POST",
                data=b"x" * 5000,
                headers={"Content-Type": "application/json"},
            )
            self.assertEqual(st_big, 413)

            # Unwatched repo returns 202 queued=False without waking daemon.
            other_body = json.dumps({"object_kind": "pipeline", "project": {"id": 999, "path_with_namespace": "other/repo"}}).encode("utf-8")
            other_sig = gitlab_webhook.sign_standard_webhook(TEST_SECRET, "msg_other", ts, other_body)
            st_oth, body_oth = _http_call(
                f"{base}/webhook/gitlab",
                method="POST",
                data=other_body,
                headers={"Content-Type": "application/json", "webhook-id": "msg_other", "webhook-timestamp": ts, "webhook-signature": other_sig},
            )
            self.assertEqual(st_oth, 202)
            self.assertFalse(body_oth["queued"])
            self.assertFalse(wakeup.is_set())

            # Valid signed MR event wakes daemon immediately; replay returns 401.
            wid = "msg_valid_1"
            sig = gitlab_webhook.sign_standard_webhook(TEST_SECRET, wid, ts, payload)
            hdrs = {"Content-Type": "application/json", "webhook-id": wid, "webhook-timestamp": ts, "webhook-signature": sig}
            st_ok, body_ok = _http_call(f"{base}/webhook/gitlab", method="POST", data=payload, headers=hdrs)
            self.assertEqual(st_ok, 202)
            self.assertTrue(body_ok["queued"])
            self.assertTrue(wakeup.is_set())
            self.assertEqual(len(srv.drain_events()), 1)

            st_rep, body_rep = _http_call(f"{base}/webhook/gitlab", method="POST", data=payload, headers=hdrs)
            self.assertEqual(st_rep, 401)
            self.assertEqual(body_rep["reason"], "replay_detected")
        finally:
            srv.stop()

    def test_gitlab_radar_daemon_subsecond_webhook_wakeup_and_5min_poll_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            # Polling defaults to 300s (5-min reconciliation fallback) when webhook_listen is set.
            cfg_wh = gitlab_radar_daemon.load_gitlab_daemon_config(
                env={
                    "RADAR_REPOS": "org/app",
                    "AI_DEVKIT_GITLAB_API_URL": "https://gl.example/api/v4",
                    "RADAR_WORK_DIR": str(work),
                    "RADAR_WEBHOOK_LISTEN": "127.0.0.1:0",
                },
                dry_run=True,
            )
            self.assertEqual(cfg_wh.poll_seconds, 300)

            # Without signing token, daemon fails closed immediately.
            with self.assertRaises(ValueError):
                gitlab_radar_daemon.run_gitlab_daemon(cfg_wh, max_cycles=1, env={})

            # With signing token, a 300s-poll daemon wakes in < 1s when a signed webhook arrives.
            tok_file = work / "wh_signing_token"
            tok_file.write_text(TEST_SECRET + "\n", encoding="utf-8")
            cfg_live = gitlab_radar_daemon.load_gitlab_daemon_config(
                env={
                    "RADAR_REPOS": "org/app",
                    "AI_DEVKIT_GITLAB_API_URL": "https://gl.example/api/v4",
                    "RADAR_WORK_DIR": str(work),
                    "RADAR_WEBHOOK_LISTEN": "127.0.0.1:0",
                    "RADAR_WEBHOOK_SIGNING_TOKEN_FILE": str(tok_file),
                },
                dry_run=True,
            )

            def _send_after_ready(addr: tuple[str, int]) -> None:
                def _sender() -> None:
                    time.sleep(0.15)
                    payload = json.dumps({
                        "object_kind": "note",
                        "project": {"id": 42, "path_with_namespace": "org/app"},
                        "merge_request": {"iid": 9},
                    }).encode("utf-8")
                    ts = str(int(time.time()))
                    sig = gitlab_webhook.sign_standard_webhook(TEST_SECRET, "msg_wake_daemon", ts, payload)
                    _http_call(
                        f"http://{addr[0]}:{addr[1]}/webhook/gitlab",
                        method="POST",
                        data=payload,
                        headers={"Content-Type": "application/json", "webhook-id": "msg_wake_daemon", "webhook-timestamp": ts, "webhook-signature": sig},
                    )
                threading.Thread(target=_sender, daemon=True).start()

            t0 = time.monotonic()
            cycles = gitlab_radar_daemon.run_gitlab_daemon(
                cfg_live,
                max_cycles=2,
                env={},
                on_webhook_ready=_send_after_ready,
                clients={"org/app": _NoopGitLabClient("org/app")},
                sync_repo_fn=lambda *a, **kw: False,
                queue_fn=lambda *a, **kw: {"action": "idle"},
                radar_tick_fn=lambda *a, **kw: {"ok": True},
                reconcile_fn=lambda *a, **kw: {"ok": True},
            )
            elapsed = time.monotonic() - t0
            self.assertEqual(len(cycles), 2)
            self.assertLess(elapsed, 5.0, f"Expected sub-second wakeup instead of 300s poll, took {elapsed:.2f}s")
            self.assertEqual(cycles[0]["trigger"], "startup")
            self.assertEqual(cycles[1]["trigger"], "webhook")
            self.assertEqual(cycles[1]["webhook_events"][0]["mr_iid"], "9")


if __name__ == "__main__":
    unittest.main()
