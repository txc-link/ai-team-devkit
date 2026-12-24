"""Tests for Issue #63: declarative Multica agent_profiles sync, drift check, and secret guard."""
from __future__ import annotations

import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock
import urllib.error

from ai_devkit import cli, onboard
from ai_devkit.config import DevKitConfig, load_config

_ENV = {
    "MULTICA_URL": "https://mc.example.test",
    "MULTICA_WORKSPACE_ID": "ws-test",
    "MULTICA_TOKEN": "tok-test",
}


class _Resp:
    def __init__(self, payload: object) -> None:
        self._body = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> "_Resp":
        return self

    def __exit__(self, *_: object) -> None:
        return None


def _write_cfg(root: Path, yaml_text: str) -> Path:
    cfg_path = root / ".ai-devkit.yml"
    cfg_path.write_text(yaml_text, encoding="utf-8")
    return cfg_path


class MulticaAgentProfilesTests(unittest.TestCase):
    def test_config_parsing_agent_profiles(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _write_cfg(
                root,
                "\n".join(
                    [
                        "project:",
                        '  name: "demo"',
                        "multica:",
                        '  workspace_slug: "demo"',
                        "  agent_profiles:",
                        "    pm-bot:",
                        '      skills: ["triage", "triage", " spec-review "]',
                        '      disabled_runtime_skills: ["git-push", "git-push"]',
                        "      mcp_config:",
                        "        mcpServers:",
                        "          docs:",
                        '            url: "https://mcp.example.test/mcp/docs"',
                        "            headers:",
                        '              Authorization: "Bearer ${env:METAMCP_API_KEY}"',
                        "    helper-bot:",
                        '      skills: ["triage"]',
                        "      mcp_config: null",
                    ]
                ),
            )
            cfg = load_config(root)
            pm = cfg.multica_agent_profiles["pm-bot"]
            self.assertEqual(pm["skills"], ["triage", "spec-review"])
            self.assertEqual(pm["disabled_runtime_skills"], ["git-push"])
            self.assertEqual(
                pm["mcp_config"]["mcpServers"]["docs"]["headers"]["Authorization"],
                "Bearer ${env:METAMCP_API_KEY}",
            )
            helper = cfg.multica_agent_profiles["helper-bot"]
            self.assertEqual(helper["skills"], ["triage"])
            self.assertEqual(helper["disabled_runtime_skills"], [])
            self.assertIsNone(helper["mcp_config"])

    def test_skill_resolution_and_idempotent_update_skips_in_sync(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _write_cfg(
                root,
                "\n".join(
                    [
                        "multica:",
                        "  agent_profiles:",
                        "    synced-bot:",
                        '      skills: ["alpha", "beta"]',
                        '      disabled_runtime_skills: ["old-rt"]',
                        "      mcp_config:",
                        "        mcpServers:",
                        "          ro:",
                        '            url: "https://mcp.example.test/mcp/ro"',
                        "    drifted-bot:",
                        '      skills: ["alpha"]',
                        '      disabled_runtime_skills: ["shell-raw"]',
                        "      mcp_config:",
                        "        mcpServers:",
                        "          runner:",
                        '            url: "https://mcp.example.test/mcp/task-runner"',
                        "            headers:",
                        '              Authorization: "Bearer ${env:METAMCP_API_KEY}"',
                        "    keep-mcp-bot:",
                        '      skills: ["beta"]',
                        "      mcp_config: null",
                    ]
                ),
            )
            cfg = load_config(root)
            calls: list[tuple[str, str, dict | None]] = []

            def fake_urlopen(req, timeout=15):
                body = json.loads(req.data.decode("utf-8")) if req.data else None
                calls.append((req.method, req.full_url, body))
                if req.method == "GET" and req.full_url.endswith("/api/agents"):
                    return _Resp(
                        {
                            "agents": [
                                {
                                    "id": "ag-1",
                                    "name": "synced-bot",
                                    "skill_ids": ["sk-b", "sk-a"],
                                    "disabled_runtime_skills": ["old-rt"],
                                    "mcp_config": {"mcpServers": {"ro": {"url": "https://mcp.example.test/mcp/ro"}}},
                                },
                                {
                                    "id": "ag-2",
                                    "name": "drifted-bot",
                                    "skills": [{"id": "sk-b", "name": "beta"}],
                                    "disabled_runtime_skills": [],
                                    "mcp_config": "{}",
                                },
                                {
                                    "id": "ag-3",
                                    "name": "keep-mcp-bot",
                                    "skill_ids": [],
                                    "disabled_runtime_skills": [],
                                    "mcp_config": {"mcpServers": {"existing": {"url": "https://mcp.example.test/mcp/ex"}}},
                                },
                            ]
                        }
                    )
                if req.method == "GET" and req.full_url.endswith("/api/skills"):
                    return _Resp({"skills": [{"id": "sk-a", "name": "Alpha"}, {"id": "sk-b", "name": "beta"}]})
                return _Resp({"ok": True})

            with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
                res = onboard.sync_agent_profiles_to_multica(cfg, env=_ENV)

            by_check = {r["check"]: r for r in res}
            self.assertEqual(by_check["sync_multica_agent:synced-bot"]["status"], "PASS")
            self.assertIn("in-sync", by_check["sync_multica_agent:synced-bot"]["detail"])
            self.assertEqual(by_check["sync_multica_agent:drifted-bot"]["status"], "PASS")
            self.assertIn("updated", by_check["sync_multica_agent:drifted-bot"]["detail"])
            self.assertEqual(by_check["sync_multica_agent:keep-mcp-bot"]["status"], "PASS")

            writes = [(m, u, b) for m, u, b in calls if m != "GET"]
            self.assertEqual(
                writes,
                [
                    ("PUT", "https://mc.example.test/api/agents/ag-2/skills", {"skill_ids": ["sk-a"]}),
                    (
                        "PUT",
                        "https://mc.example.test/api/agents/ag-2",
                        {
                            "disabled_runtime_skills": ["shell-raw"],
                            "mcp_config": {
                                "mcpServers": {
                                    "runner": {
                                        "url": "https://mcp.example.test/mcp/task-runner",
                                        "headers": {"Authorization": "Bearer ${env:METAMCP_API_KEY}"},
                                    }
                                }
                            },
                        },
                    ),
                    ("PUT", "https://mc.example.test/api/agents/ag-3/skills", {"skill_ids": ["sk-b"]}),
                ],
            )

    def test_missing_agent_and_skill_fail_closed_zero_writes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _write_cfg(
                root,
                "\n".join(
                    [
                        "multica:",
                        "  agent_profiles:",
                        "    ghost-bot:",
                        '      skills: ["alpha"]',
                        "    real-bot:",
                        '      skills: ["alpha", "missing-skill"]',
                    ]
                ),
            )
            cfg = load_config(root)
            calls: list[tuple[str, str]] = []

            def fake_urlopen(req, timeout=15):
                calls.append((req.method, req.full_url))
                if req.full_url.endswith("/api/agents"):
                    return _Resp([{"id": "ag-1", "name": "real-bot", "skill_ids": []}])
                return _Resp([{"id": "sk-a", "name": "alpha"}])

            with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
                res = onboard.sync_agent_profiles_to_multica(cfg, env=_ENV)

            by_check = {r["check"]: r for r in res}
            self.assertEqual(by_check["sync_multica_agent:ghost-bot"]["status"], "FAIL")
            self.assertIn("unknown Multica agent", by_check["sync_multica_agent:ghost-bot"]["detail"])
            self.assertEqual(by_check["sync_multica_agent:real-bot"]["status"], "FAIL")
            self.assertIn("missing-skill", by_check["sync_multica_agent:real-bot"]["detail"])
            self.assertTrue(all(m == "GET" for m, _ in calls))

    def test_dry_run_performs_zero_writes_and_reports_drift(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _write_cfg(
                root,
                "\n".join(
                    [
                        "multica:",
                        "  agent_profiles:",
                        "    synced-bot:",
                        '      skills: ["alpha"]',
                        "    drifted-bot:",
                        '      skills: ["alpha"]',
                        '      disabled_runtime_skills: ["rt-x"]',
                    ]
                ),
            )
            cfg = load_config(root)
            calls: list[str] = []

            def fake_urlopen(req, timeout=15):
                calls.append(req.method)
                if req.full_url.endswith("/api/agents"):
                    return _Resp(
                        [
                            {"id": "ag-1", "name": "synced-bot", "skill_ids": ["sk-a"], "disabled_runtime_skills": []},
                            {"id": "ag-2", "name": "drifted-bot", "skill_ids": [], "disabled_runtime_skills": []},
                        ]
                    )
                return _Resp([{"id": "sk-a", "name": "alpha"}])

            with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
                res = onboard.sync_agent_profiles_to_multica(cfg, dry_run=True, env=_ENV)

            by_check = {r["check"]: r for r in res}
            self.assertEqual(by_check["sync_multica_agent:synced-bot"]["status"], "PASS")
            self.assertEqual(by_check["sync_multica_agent:drifted-bot"]["status"], "WARN")
            self.assertIn("dry-run", by_check["sync_multica_agent:drifted-bot"]["detail"])
            self.assertEqual(calls, ["GET", "GET"])

    def test_plaintext_secret_guard_blocks_before_network_and_redacts(self) -> None:
        sk_tok = "sk-" + "a" * 12
        gh_tok = "ghp_" + "b" * 12
        br_tok = "x" * 12
        url_pw = "p" * 8
        bad_configs = [
            (sk_tok, {"args": ["--key", sk_tok]}),
            (gh_tok, {"env": {"GITHUB_VAL": gh_tok}}),
            (br_tok, {"headers": {"Authorization": f"Bearer {br_tok}"}}),
            (url_pw, {"url": f"https://user:{url_pw}@mcp.example.test/sse"}),
            (url_pw, {"url": f"https://:{url_pw}@mcp.example.test/sse"}),
            (url_pw, {"env": {"DATABASE_URL": f"postgresql://app:{url_pw}@db.example.test:5432/app"}}),
            (url_pw, {"url": f"redis://:{url_pw}@cache.example.test:6379/0"}),
            (url_pw, {"url": f"wss://user:{url_pw}@mcp.example.test/ws"}),
            ("literal-val", {"api_key": "literal-val"}),
            ("hdr-val", {"headers": {"x-api-key": "hdr-val"}}),
            ("dash-val", {"api-key": "dash-val"}),
            ("camel-val", {"clientSecret": "camel-val"}),
            ("tok-val", {"accessToken": "tok-val"}),
            ("nested-val", {"api_key": {"value": "nested-val"}}),
            ("12345", {"password": 12345}),
            ("True", {"token": True}),
            ("sec-val", {"secrets": {"value": "sec-val"}}),
            ("cred-val", {"credentials": {"user": "alice", "pass": "cred-val"}}),
            ("key-1", {"api_keys": ["key-1"]}),
            ("pg-val", {"env": {"PGPASSWORD": "pg-val"}}),
            ("my-val", {"env": {"MYSQL_PWD": "my-val"}}),
            ("db-val", {"dbPass": "db-val"}),
            ("auth-val", {"auth": "auth-val"}),
        ]
        for secret_val, bad_mcp in bad_configs:
            with self.subTest(secret=secret_val):
                errs = onboard.find_mcp_config_secret_violations(bad_mcp)
                self.assertTrue(errs, f"expected violation for {bad_mcp}")
                self.assertNotIn(secret_val, " ".join(errs))

        good_mcp = {
            "mcpServers": {
                "gw": {
                    "url": "https://mcp.example.test/mcp/task-runner",
                    "description": "Uses Bearer token auth; Basic auth configuration guide",
                    "doc": "Use Bearer your-token-here please",
                    "bypass_cache": "yes",
                    "auth_mode": "oauth",
                    "token_url": "https://mcp.example.test/oauth/token",
                    "authorization_url": "https://mcp.example.test/oauth/authorize",
                    "password_min_length": 12,
                    "headers": {
                        "Authorization": "Bearer ${env:METAMCP_API_KEY}",
                        "X-Alt-Auth": "Token ${env:MY_TOKEN}",
                    },
                    "env": {
                        "API_TOKEN": "${API_TOKEN}",
                        "ALT_TOKEN": "$ALT_TOKEN",
                        "DATABASE_URL": "postgresql://app:${DB_PASS}@db.example.test:5432/app",
                    },
                    "bearer_token_env_var": "METAMCP_API_KEY",
                }
            }
        }
        self.assertEqual(onboard.find_mcp_config_secret_violations(good_mcp), [])

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            secret = "sk-" + "z" * 12
            _write_cfg(
                root,
                "\n".join(
                    [
                        "multica:",
                        "  agent_profiles:",
                        "    bad-bot:",
                        '      skills: ["alpha"]',
                        "      mcp_config:",
                        f'        note: "{secret}"',
                    ]
                ),
            )
            cfg = load_config(root)
            with mock.patch("urllib.request.urlopen") as mock_open:
                res = onboard.sync_agent_profiles_to_multica(cfg, dry_run=True, env=_ENV)
            mock_open.assert_not_called()
            self.assertEqual(res[0]["status"], "FAIL")
            self.assertNotIn(secret, res[0]["detail"])

    def test_fail_closed_invalid_root_duplicates_and_whitespace(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for label, body in (
                ("list_root", 'multica:\n  agent_profiles: [{"name": "bot"}]\n'),
                ("scalar_root", "multica:\n  agent_profiles: nope\n"),
                ("dup_case", 'multica:\n  agent_profiles:\n    Bot:\n      skills: ["a"]\n    bot:\n      skills: ["b"]\n'),
                ("ws_skill", 'multica:\n  agent_profiles:\n    bot:\n      skills: [" "]\n'),
            ):
                with self.subTest(case=label):
                    _write_cfg(root, body)
                    cfg = load_config(root)
                    with mock.patch("urllib.request.urlopen") as mock_open:
                        res = onboard.sync_agent_profiles_to_multica(cfg, env=_ENV)
                    mock_open.assert_not_called()
                    self.assertTrue(any(r["status"] == "FAIL" for r in res), res)

            non_map_cfg = DevKitConfig(repo_root=root, multica_agent_profiles="bad")  # type: ignore[arg-type]
            res_nm = onboard.sync_agent_profiles_to_multica(non_map_cfg, env=_ENV)
            self.assertEqual(res_nm[0]["status"], "FAIL")

    def test_remote_duplicates_name_only_skills_and_write_errors(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _write_cfg(
                root,
                "\n".join(
                    [
                        "multica:",
                        "  agent_profiles:",
                        "    dup-agent:",
                        '      skills: ["alpha"]',
                        "    dup-skill-bot:",
                        '      skills: ["dup-sk"]',
                        "    converged-bot:",
                        '      skills: ["alpha"]',
                        "    err-bot:",
                        '      skills: ["alpha"]',
                    ]
                ),
            )
            cfg = load_config(root)

            class _TextResp:
                def read(self) -> bytes:
                    return b"OK"

                def __enter__(self) -> "_TextResp":
                    return self

                def __exit__(self, *_: object) -> None:
                    return None

            def fake_urlopen(req, timeout=15):
                if req.method == "GET" and req.full_url.endswith("/api/agents"):
                    return _Resp(
                        [
                            {"id": "a1", "name": "dup-agent"},
                            {"id": "a2", "name": "DUP-AGENT"},
                            {"id": "a3", "name": "dup-skill-bot", "skill_ids": []},
                            {"id": "a4", "name": "converged-bot", "skill_ids": [], "skills": [{"name": "Alpha"}], "disabled_runtime_skills": []},
                            {"id": "a5", "name": "err-bot", "skill_ids": [], "disabled_runtime_skills": ["stale-rt"]},
                        ]
                    )
                if req.method == "GET" and req.full_url.endswith("/api/skills"):
                    return _Resp(
                        [
                            {"id": "sk-a", "name": "alpha"},
                            {"id": "sk-d1", "name": "dup-sk"},
                            {"id": "sk-d2", "name": "DUP-SK"},
                        ]
                    )
                if req.full_url.endswith("/api/agents/a5/skills"):
                    return _TextResp()
                if req.full_url.endswith("/api/agents/a5"):
                    raise urllib.error.HTTPError(req.full_url, 500, "Server Error", {}, io.BytesIO(b""))
                return _Resp({"ok": True})

            with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
                res = onboard.sync_agent_profiles_to_multica(cfg, env=_ENV)
            by_check = {r["check"]: r for r in res}
            self.assertEqual(by_check["sync_multica_agent:dup-agent"]["status"], "FAIL")
            self.assertEqual(by_check["sync_multica_agent:dup-skill-bot"]["status"], "FAIL")
            self.assertEqual(by_check["sync_multica_agent:converged-bot"]["status"], "PASS")
            self.assertIn("in-sync", by_check["sync_multica_agent:converged-bot"]["detail"])
            self.assertEqual(by_check["sync_multica_agent:err-bot"]["status"], "FAIL")

    def test_corrupt_remote_mcp_config_triggers_heal_put(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _write_cfg(
                root,
                'multica:\n  agent_profiles:\n    heal-bot:\n      skills: []\n      mcp_config: {}\n',
            )
            cfg = load_config(root)
            writes: list[tuple[str, str, dict | None]] = []

            def fake_urlopen(req, timeout=15):
                body = json.loads(req.data.decode("utf-8")) if req.data else None
                if req.method != "GET":
                    writes.append((req.method, req.full_url, body))
                    return _Resp({"ok": True})
                if req.full_url.endswith("/api/agents"):
                    return _Resp([{"id": "ag-h", "name": "heal-bot", "skill_ids": [], "disabled_runtime_skills": [], "mcp_config": "not-json{"}])
                return _Resp([])

            with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
                res = onboard.sync_agent_profiles_to_multica(cfg, env=_ENV)
            self.assertEqual(res[0]["status"], "PASS")
            self.assertEqual(writes, [("PUT", "https://mc.example.test/api/agents/ag-h", {"mcp_config": {}})])

    def test_cli_sync_multica_agents_exit_codes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _write_cfg(
                root,
                "\n".join(
                    [
                        "multica:",
                        "  agent_profiles:",
                        "    ok-bot:",
                        '      skills: ["alpha"]',
                    ]
                ),
            )

            def fake_ok(req, timeout=15):
                if req.full_url.endswith("/api/agents"):
                    return _Resp([{"id": "ag-1", "name": "ok-bot", "skill_ids": []}])
                return _Resp([{"id": "sk-a", "name": "alpha"}])

            with mock.patch.dict(os.environ, _ENV, clear=False), mock.patch("urllib.request.urlopen", side_effect=fake_ok):
                rc_warn = cli.main(["--repo", str(root), "sync", "--sync-multica-agents", "--dry-run"])
            self.assertEqual(rc_warn, 0)

            with mock.patch.dict(os.environ, _ENV, clear=False), mock.patch("urllib.request.urlopen", side_effect=fake_ok):
                rc_real = cli.main(["--repo", str(root), "sync", "--sync-multica-agents"])
            self.assertEqual(rc_real, 0)

            def fake_missing(req, timeout=15):
                if req.full_url.endswith("/api/agents"):
                    return _Resp([])
                return _Resp([{"id": "sk-a", "name": "alpha"}])

            with mock.patch.dict(os.environ, _ENV, clear=False), mock.patch("urllib.request.urlopen", side_effect=fake_missing):
                rc_fail = cli.main(["--repo", str(root), "sync", "--sync-multica-agents", "--dry-run"])
            self.assertEqual(rc_fail, 1)


if __name__ == "__main__":
    unittest.main()
