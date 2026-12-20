"""Tests for zero-dependency GitHub App JWT, downscoped tokens, credential helper & SoD guards."""
from __future__ import annotations

import base64
import datetime as dt
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock
import urllib.error

from ai_devkit.ci import github_merge_queue as gh_mq
from ai_devkit.config import DevKitConfig
from ai_devkit.forge.github import GitHubClient
from ai_devkit.forge import github_app


def _b64u_decode(seg: str) -> bytes:
    pad = "=" * ((4 - len(seg) % 4) % 4)
    return base64.urlsafe_b64decode(seg + pad)


class GitHubAppTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.priv_path = Path(cls._tmp.name) / "app.pem"
        cls.pub_path = Path(cls._tmp.name) / "app.pub.pem"
        subprocess.run(
            ["openssl", "genpkey", "-algorithm", "RSA", "-pkeyopt", "rsa_keygen_bits:2048", "-out", str(cls.priv_path)],
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["openssl", "rsa", "-in", str(cls.priv_path), "-pubout", "-out", str(cls.pub_path)],
            check=True,
            capture_output=True,
        )
        cls.priv_pem = cls.priv_path.read_text(encoding="utf-8")

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def setUp(self):
        github_app.clear_token_cache()

    def test_load_private_key_pem_formats(self):
        self.assertEqual(github_app.load_private_key_pem(path=str(self.priv_path)), self.priv_pem.strip() + "\n")
        self.assertEqual(github_app.load_private_key_pem(raw=str(self.priv_path)), self.priv_pem.strip() + "\n")
        escaped = self.priv_pem.strip().replace("\n", "\\n")
        self.assertEqual(github_app.load_private_key_pem(raw=escaped), self.priv_pem.strip() + "\n")
        b64 = base64.b64encode(self.priv_pem.encode("utf-8")).decode("ascii")
        self.assertEqual(github_app.load_private_key_pem(raw=b64), self.priv_pem.strip() + "\n")
        self.assertEqual(github_app.load_private_key_pem(raw="not-a-key"), "")

    def test_build_app_jwt_verifies_with_openssl(self):
        now = 1_760_000_000
        jwt_tok = github_app.build_app_jwt("12345", self.priv_pem, now=now, ttl_seconds=999)
        hdr_s, pay_s, sig_s = jwt_tok.split(".")
        hdr = json.loads(_b64u_decode(hdr_s))
        pay = json.loads(_b64u_decode(pay_s))
        self.assertEqual(hdr, {"alg": "RS256", "typ": "JWT"})
        self.assertEqual(pay["iss"], "12345")
        self.assertEqual(pay["iat"], now - 60)
        self.assertEqual(pay["exp"], now + 540)
        with tempfile.TemporaryDirectory() as td:
            sig_file = Path(td) / "sig.bin"
            sig_file.write_bytes(_b64u_decode(sig_s))
            proc = subprocess.run(
                ["openssl", "dgst", "-sha256", "-verify", str(self.pub_path), "-signature", str(sig_file)],
                input=f"{hdr_s}.{pay_s}".encode("ascii"),
                capture_output=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace"))

    def test_mint_installation_token_scopes_and_cache(self):
        calls: list[dict] = []
        future_exp = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=1)).isoformat().replace("+00:00", "Z")
        near_exp = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=2)).isoformat().replace("+00:00", "Z")

        def _fake_post(url: str, headers: dict, body: dict) -> dict:
            calls.append({"url": url, "headers": headers, "body": body})
            return {
                "token": f"ghs_tok_{len(calls)}",
                "expires_at": near_exp if len(calls) == 2 else future_exp,
                "permissions": body.get("permissions") or {},
            }

        res1 = github_app.mint_installation_token(
            "11", "22", self.priv_pem, scope="bot", repositories=["txc-link/uni-ai-platform"], http_post_fn=_fake_post
        )
        self.assertFalse(res1["cached"])
        self.assertEqual(calls[0]["body"]["repositories"], ["uni-ai-platform"])
        self.assertNotIn("workflows", calls[0]["body"]["permissions"])
        self.assertNotIn("administration", calls[0]["body"]["permissions"])
        self.assertEqual(calls[0]["body"]["permissions"]["contents"], "write")

        res1_cached = github_app.mint_installation_token(
            "11", "22", self.priv_pem, scope="bot", repositories=["txc-link/uni-ai-platform"], http_post_fn=_fake_post
        )
        self.assertTrue(res1_cached["cached"])
        self.assertEqual(res1_cached["token"], res1["token"])

        radar = github_app.mint_installation_token("11", "22", self.priv_pem, scope="radar", http_post_fn=_fake_post)
        self.assertEqual(radar["permissions"]["contents"], "read")
        radar_refresh = github_app.mint_installation_token("11", "22", self.priv_pem, scope="radar", http_post_fn=_fake_post)
        self.assertFalse(radar_refresh["cached"])

        mq = github_app.mint_installation_token("11", "22", self.priv_pem, scope="mq", http_post_fn=_fake_post)
        self.assertEqual(mq["permissions"]["contents"], "write")
        self.assertEqual(mq["permissions"]["checks"], "read")

    def test_config_resolve_github_auth_fallback_and_disable(self):
        cfg = DevKitConfig(repo_root=Path("/tmp"), github_repo="txc-link/demo")
        env = {
            "AI_DEVKIT_GITHUB_APP_ID": "10",
            "AI_DEVKIT_GITHUB_APP_INSTALLATION_ID": "20",
            "AI_DEVKIT_GITHUB_APP_PRIVATE_KEY": self.priv_pem,
            "GITHUB_TOKEN": "ghp_fallback_pat",
        }
        with mock.patch("ai_devkit.forge.github_app.mint_installation_token", return_value={"token": "ghs_app_tok"}):
            self.assertEqual(cfg.resolve_github_auth(env, scope="bot")[2], "ghs_app_tok")
        with mock.patch("ai_devkit.forge.github_app.mint_installation_token", side_effect=RuntimeError("boom")):
            self.assertEqual(cfg.resolve_github_auth(env, scope="bot")[2], "ghp_fallback_pat")
        env_disabled = {**env, "AI_DEVKIT_DISABLE_GITHUB_APP": "1"}
        self.assertEqual(cfg.resolve_github_auth(env_disabled)[2], "ghp_fallback_pat")

    def test_github_client_retries_once_on_401_with_token_provider(self):
        seen_auth: list[str] = []

        class _FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self) -> bytes:
                return b'{"ok": true}'

        def _fake_open(req, timeout=25):
            seen_auth.append(req.headers.get("Authorization", ""))
            if len(seen_auth) == 1:
                raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", {}, io.BytesIO(b""))
            return _FakeResp()

        client = GitHubClient("txc-link/demo", token="expired", token_provider=lambda: "fresh_tok")
        client._opener = mock.Mock(open=_fake_open)
        self.assertEqual(client.req("GET", "repos/txc-link/demo"), {"ok": True})
        self.assertEqual(seen_auth, ["Bearer expired", "Bearer fresh_tok"])

    def test_git_credential_helper_and_sod_guards(self):
        out = github_app.handle_git_credential_helper(
            "get", "protocol=https\nhost=github.com\n\n", mint_fn=lambda: "ghs_short"
        )
        self.assertIn("username=x-access-token\npassword=ghs_short\n", out)
        self.assertEqual(
            github_app.handle_git_credential_helper("get", "protocol=https\nhost=evil.example\n", mint_fn=lambda: "x"),
            "",
        )
        self.assertEqual(
            github_app.handle_git_credential_helper("store", "protocol=https\nhost=github.com\n", mint_fn=lambda: "x"),
            "",
        )

        gh = mock.Mock()
        gh.get_collaborator_role.return_value = {"access_level": 40, "bot": True}
        self.assertFalse(gh_mq.handle_slash_command(gh, 1, "/enqueue", "uni-ai-devops-app[bot]")["ok"])
        self.assertFalse(gh_mq.handle_slash_command(gh, 1, "/approve-tier3", "uni-ai-devops-app[bot]")["ok"])

        gh.list_workflow_runs.return_value = []
        gh.list_issue_comments.return_value = [
            {
                "user": {"id": 999, "login": "trusted-review[bot]", "type": "Bot"},
                "body": "<!-- ai-devkit-review -->\n<!-- ai-review-meta status: `completed` tier: `Tier-1` p1: `0` sha: `abcdef12` -->\n| **P1 Blockers** | **0** |",
            }
        ]
        cfg = DevKitConfig(repo_root=Path("/tmp"))
        with mock.patch.dict("os.environ", {"AI_DEVKIT_TRUSTED_REVIEW_BOTS": "trusted-review[bot]"}, clear=False):
            p1 = gh_mq._fetch_pr_ai_p1_github(cfg, gh, {"number": 7, "sha": "abcdef123456", "source_branch": "feat/x"}, {})
        self.assertEqual(p1, 0)

        manifest = github_app.build_app_manifest_guide("uni-ai-devops-app")
        self.assertNotIn("workflows", manifest["recommended_permissions"])
        self.assertIn("workflows", manifest["explicitly_excluded"])

    def test_parse_iso_epoch_public_api_and_compat_alias(self):
        self.assertIs(github_app._parse_iso_epoch, github_app.parse_iso_epoch)
        expected = dt.datetime(2026, 12, 20, 0, 0, tzinfo=dt.timezone.utc).timestamp()
        self.assertEqual(github_app.parse_iso_epoch("2026-12-20T00:00:00Z"), expected)
        self.assertEqual(github_app.parse_iso_epoch("2026-12-20T08:00:00+08:00"), expected)
        self.assertEqual(github_app.parse_iso_epoch("2026-12-20T00:00:00"), expected)
        self.assertEqual(github_app.parse_iso_epoch("not-a-timestamp"), 0.0)
        self.assertEqual(github_app.parse_iso_epoch(""), 0.0)


if __name__ == "__main__":
    unittest.main()
