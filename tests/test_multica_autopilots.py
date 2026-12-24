"""Tests for Issue #64 PR 2: declarative Multica autopilots, triggers, redaction & workspace CLI."""
from __future__ import annotations

import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock
import urllib.error

from ai_devkit import cli, multica_workspace, onboard
from ai_devkit.config import load_config

_ENV = {
    "MULTICA_URL": "https://mc.example.test",
    "MULTICA_WORKSPACE_ID": "ws-test",
    "MULTICA_TOKEN": "tok-test",
}


def _write_cfg(root: Path, text: str) -> None:
    (root / ".ai-devkit.yml").write_text(text, encoding="utf-8")


_VALID_YAML = """
multica:
  workspace_slug: "demo"
  projects:
    - name: "CI Automation"
      description: "CI"
      match_labels: ["area:ci"]
      match_path_prefixes: ["ai_devkit/ci"]
      default: false
  autopilots:
    - title: "Nightly Triage"
      assignee_agent: "triage-bot"
      project: "CI Automation"
      prompt: "Check open issues"
      enabled: true
      triggers:
        - kind: "schedule"
          cron: "0 9 * * 1-5"
          timezone: "UTC"
        - kind: "webhook"
""".lstrip()


class MulticaAutopilotsTests(unittest.TestCase):
    def test_validation_cron_timezone_and_forbidden_webhook_keys(self) -> None:
        for bad_cron in ("* * *", "60 * * * *", "*/0 * * * *", "5-2 * * * *", "bad cron", "0 9 * * *\nextra", "² * * * *", "9" * 5000 + " * * * *", "*/" + "9" * 5000 + " * * * *"):
            ok, _ = multica_workspace.validate_cron_expression(bad_cron)
            self.assertFalse(ok, f"expected invalid cron: {bad_cron!r}")
        for good_cron in ("0 9 * * 1-5", "*/15 * * * *", "0,30 8-18 1-15 1,6 0-7"):
            ok, norm = multica_workspace.validate_cron_expression(good_cron)
            self.assertTrue(ok, f"expected valid cron: {good_cron!r}")
            self.assertEqual(norm, good_cron)
        self.assertFalse(multica_workspace._validate_timezone("../foo"))
        self.assertFalse(multica_workspace._validate_timezone("/etc/passwd"))
        self.assertTrue(multica_workspace._validate_timezone("utc"))

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bad_cases = {
                "scalar_root": "multica:\n  autopilots: nope\n",
                "dup_title": 'multica:\n  autopilots:\n    - title: "A"\n      assignee_agent: "b"\n    - title: "a"\n      assignee_agent: "b"\n',
                "missing_agent": 'multica:\n  autopilots:\n    - title: "A"\n      assignee_agent: " "\n',
                "blank_project": 'multica:\n  autopilots:\n    - title: "A"\n      assignee_agent: "b"\n      project: "   "\n',
                "str_enabled": 'multica:\n  autopilots:\n    - title: "A"\n      assignee_agent: "b"\n      enabled: "true"\n',
                "bad_cron": 'multica:\n  autopilots:\n    - title: "A"\n      assignee_agent: "b"\n      triggers:\n        - kind: "schedule"\n          cron: "99 * * * *"\n',
                "bad_cron_sup": 'multica:\n  autopilots:\n    - title: "A"\n      assignee_agent: "b"\n      triggers:\n        - kind: "schedule"\n          cron: "² * * * *"\n',
                "bad_cron_huge": f'multica:\n  autopilots:\n    - title: "A"\n      assignee_agent: "b"\n      triggers:\n        - kind: "schedule"\n          cron: "{"9" * 5000} * * * *"\n',
                "title_webhook_url": 'multica:\n  autopilots:\n    - title: "https://hooks.slack.com/services/T/B/SECRET"\n      assignee_agent: "b"\n',
                "dup_dow_cron": 'multica:\n  autopilots:\n    - title: "A"\n      assignee_agent: "b"\n      triggers:\n        - kind: "schedule"\n          cron: "0 9 * * 0"\n        - kind: "schedule"\n          cron: "0 9 * * 7"\n',
                "bad_tz": 'multica:\n  autopilots:\n    - title: "A"\n      assignee_agent: "b"\n      triggers:\n        - kind: "schedule"\n          cron: "0 9 * * *"\n          timezone: "Invalid/Zone_XYZ"\n',
                "path_tz": 'multica:\n  autopilots:\n    - title: "A"\n      assignee_agent: "b"\n      triggers:\n        - kind: "schedule"\n          cron: "0 9 * * *"\n          timezone: "../foo"\n',
                "ap_webhook_url": 'multica:\n  autopilots:\n    - title: "A"\n      assignee_agent: "b"\n      webhook_url: "https://hooks.slack.com/services/T/B/X"\n',
                "tr_url_key": 'multica:\n  autopilots:\n    - title: "A"\n      assignee_agent: "b"\n      triggers:\n        - kind: "webhook"\n          url: "https://hooks.slack.com/services/T/B/X"\n',
                "tr_camel_key": 'multica:\n  autopilots:\n    - title: "A"\n      assignee_agent: "b"\n      triggers:\n        - kind: "webhook"\n          webhookPath: "/api/webhook/s"\n',
                "prompt_slack_url": 'multica:\n  autopilots:\n    - title: "A"\n      assignee_agent: "b"\n      prompt: "post to https://hooks.slack.com/services/T/B/X"\n',
                "webhook_secret_key": 'multica:\n  autopilots:\n    - title: "A"\n      assignee_agent: "b"\n      triggers:\n        - kind: "webhook"\n          webhook_path: "/api/webhook/secret"\n',
            }
            for label, body in bad_cases.items():
                with self.subTest(case=label):
                    _write_cfg(root, body)
                    cfg = load_config(root)
                    with mock.patch("ai_devkit.multica_workspace.multica_request") as mreq:
                        res = multica_workspace.sync_autopilots_to_multica(cfg, env=_ENV)
                    mreq.assert_not_called()
                    self.assertTrue(any(r["status"] == "FAIL" for r in res), res)
                    for r in res:
                        for leaked in ("hooks.slack.com", "SECRET", "/api/webhook/secret"):
                            self.assertNotIn(leaked, r["check"], res)
                            self.assertNotIn(leaked, r["detail"], res)

    def test_unknown_or_ambiguous_agent_and_project_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _write_cfg(root, _VALID_YAML)
            cfg = load_config(root)

            def fake_missing(url, tok, ws, method, path, body=None):
                if path == "/api/agents":
                    return []
                if path == "/api/autopilots":
                    return []
                if path == "/api/projects":
                    return [{"id": "p-ci", "title": "CI Automation"}]
                raise AssertionError(f"unexpected write {method} {path}")

            with mock.patch("ai_devkit.multica_workspace.multica_request", side_effect=fake_missing):
                res = multica_workspace.sync_autopilots_to_multica(cfg, env=_ENV)
            self.assertEqual(res[0]["status"], "FAIL")
            self.assertIn("unknown Multica agent", res[0]["detail"])

            def fake_dup_proj(url, tok, ws, method, path, body=None):
                if path == "/api/agents":
                    return [{"id": "ag-1", "name": "triage-bot"}]
                if path == "/api/autopilots":
                    return []
                if path == "/api/projects":
                    return [{"id": "p-1", "title": "CI Automation"}, {"id": "p-2", "name": "ci automation"}]
                raise AssertionError(f"unexpected write {method} {path}")

            with mock.patch("ai_devkit.multica_workspace.multica_request", side_effect=fake_dup_proj):
                res_p = multica_workspace.sync_autopilots_to_multica(cfg, env=_ENV)
            self.assertEqual(res_p[0]["status"], "FAIL")
            self.assertIn("ambiguous Multica project", res_p[0]["detail"])

    def test_dry_run_idempotent_upsert_health_warn_and_webhook_redaction(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _write_cfg(root, _VALID_YAML)
            cfg = load_config(root)
            self.assertIs(onboard.sync_autopilots_to_multica, multica_workspace.sync_autopilots_to_multica)

            # 1. Dry-run create: zero writes
            calls: list[tuple[str, str]] = []

            def fake_create(url, tok, ws, method, path, body=None):
                calls.append((method, path))
                if method == "GET" and path == "/api/agents":
                    return [{"id": "ag-1", "name": "triage-bot"}]
                if method == "GET" and path == "/api/projects":
                    return [{"id": "p-ci", "title": "CI Automation"}]
                if method == "GET" and path == "/api/autopilots":
                    return []
                if method == "POST" and path == "/api/autopilots":
                    return {"id": "ap-new"}
                if method == "POST" and path.endswith("/triggers"):
                    wh_seg = "wh_" + "z" * 10
                    return {"id": "tr-1", "webhook_url": f"https://mc.example.test/api/webhooks/{wh_seg}"}
                return {}

            with mock.patch("ai_devkit.multica_workspace.multica_request", side_effect=fake_create):
                dry_res = multica_workspace.sync_autopilots_to_multica(cfg, dry_run=True, env=_ENV)
            self.assertTrue(all(m == "GET" for m, _ in calls))
            self.assertEqual(dry_res[0]["status"], "WARN")

            calls.clear()
            with mock.patch("ai_devkit.multica_workspace.multica_request", side_effect=fake_create):
                live_res = multica_workspace.sync_autopilots_to_multica(cfg, env=_ENV)
            self.assertEqual(live_res[0]["status"], "PASS")
            self.assertNotIn("webhook", live_res[0]["detail"].lower())
            self.assertNotIn("wh_" + "z" * 10, live_res[0]["detail"])
            self.assertEqual(
                [(m, p) for m, p in calls if m != "GET"],
                [
                    ("POST", "/api/autopilots"),
                    ("POST", "/api/autopilots/ap-new/triggers"),
                    ("POST", "/api/autopilots/ap-new/triggers"),
                ],
            )

            # 2. In-sync autopilot with consecutive_failures >= 3 emits WARN health check & 0 writes
            calls.clear()

            def fake_insync(url, tok, ws, method, path, body=None):
                calls.append((method, path))
                if path == "/api/agents":
                    return [{"id": "ag-1", "name": "triage-bot"}]
                if path == "/api/projects":
                    return [{"id": "p-ci", "title": "CI Automation"}]
                if path == "/api/autopilots":
                    return [{
                        "id": "ap-1", "title": "Nightly Triage", "assignee_id": "ag-1", "project_id": "p-ci",
                        "prompt": "Check open issues", "enabled": True, "consecutive_failures": 4,
                        "triggers": [{"kind": "schedule", "cron_expression": "0 9 * * 1-5", "timezone": "UTC"}, {"kind": "webhook"}],
                    }]
                raise AssertionError(f"unexpected {method} {path}")

            with mock.patch("ai_devkit.multica_workspace.multica_request", side_effect=fake_insync):
                res_ok = multica_workspace.sync_autopilots_to_multica(cfg, env=_ENV)
            self.assertTrue(all(m == "GET" for m, _ in calls))
            by_chk = {r["check"]: r for r in res_ok}
            self.assertEqual(by_chk["sync_multica_autopilot_health:Nightly Triage"]["status"], "WARN")
            self.assertEqual(by_chk["sync_multica_autopilot:Nightly Triage"]["status"], "PASS")

            # 3. Error text containing webhook path/url is redacted (URLError includes message verbatim)
            wh_secret = "tok_" + "q" * 10
            for fn_name, err_path in (
                ("sync_autopilots_to_multica", "/api/autopilots"),
                ("sync_projects_to_multica", "/api/projects"),
            ):
                def fake_err(url, tok, ws, method, path, body=None, _ep=err_path, _ws=wh_secret):
                    if path == _ep and method == "GET":
                        raise urllib.error.URLError(f"boom https://mc.example.test/api/webhooks/{_ws} x-webhook-signature: {_ws}")
                    return [{"id": "ag-1", "name": "triage-bot"}] if path == "/api/agents" else [{"id": "p-ci", "title": "CI Automation"}]

                with mock.patch("ai_devkit.multica_workspace.multica_request", side_effect=fake_err):
                    err_res = getattr(multica_workspace, fn_name)(cfg, env=_ENV)
                self.assertEqual(err_res[0]["status"], "FAIL")
                self.assertNotIn(wh_secret, err_res[0]["detail"])
                self.assertNotIn("mc.example.test", err_res[0]["detail"])

    def test_redaction_cron_canon_remote_normalization_and_extra_trigger_cleanup(self) -> None:
        tok = "s" * 8
        for sample in (
            f'{{"webhook_secret": "{tok}"}}',
            f'Authorization: Bearer "{tok}"',
            f"Authorization: Basic {tok}",
            f"X-Hub-Signature-256: sha256={tok}",
            f"x-webhook-signature: {tok}",
            f"webhook_id={tok} token={tok}",
            f"https://hooks.slack.com/services/T0/B0/{tok}",
            f"hooks.slack.com/services/T00/B00/{tok}",
            f"https:\\/\\/hooks.slack.com\\/services\\/T\\/B\\/{tok}",
            f"https%3A%2F%2Fhooks.slack.com%2Fservices%2FT%2FB%2F{tok}",
            f"path=%2Fwebhooks%2F{tok}",
            f"webhooks%2F{tok}",
            "/api/v1/webhook",
        ):
            out = multica_workspace.redact_webhook_secrets(sample)
            self.assertNotIn(tok, out, f"leaked in {sample!r} -> {out!r}")
            if sample == "/api/v1/webhook":
                self.assertIn("[REDACTED]", out)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _write_cfg(root, _VALID_YAML)
            cfg = load_config(root)

            # Equivalent cron (00 09, 1,2,3,4,5, utc) + nested assignee/project -> in-sync, 0 writes
            def fake_equiv(url, t, ws, method, path, body=None):
                if path == "/api/agents":
                    return [{"id": "ag-1", "name": "triage-bot"}]
                if path == "/api/projects":
                    return [{"id": "p-ci", "title": "CI Automation"}]
                if path == "/api/autopilots" and method == "GET":
                    return [{
                        "id": "ap-1", "title": "Nightly Triage",
                        "assignee": {"id": "ag-1", "name": "triage-bot"},
                        "project": {"id": "p-ci", "title": "CI Automation"},
                        "prompt": "Check open issues", "status": "active",
                        "triggers": [
                            {"id": "t-1", "kind": "schedule", "cron": "00 09 * * 1,2,3,4,5", "timezone": "utc"},
                            {"id": "t-2", "kind": "webhook"},
                        ],
                    }]
                raise AssertionError(f"unexpected {method} {path}")

            with mock.patch("ai_devkit.multica_workspace.multica_request", side_effect=fake_equiv):
                r_eq = multica_workspace.sync_autopilots_to_multica(cfg, env=_ENV)
            self.assertEqual(r_eq[0]["status"], "PASS")
            self.assertIn("in-sync", r_eq[0]["detail"])

            # Cron DOW 7 == 0 normalization
            self.assertEqual(
                multica_workspace._norm_trigger({"kind": "schedule", "cron": "0 9 * * 7", "timezone": "utc"}),
                multica_workspace._norm_trigger({"kind": "schedule", "cron": "0 9 * * 0", "timezone": "UTC"}),
            )

            # Unknown remote status containing webhook URL fails closed and is redacted
            def fake_bad_status(url, t, ws, method, path, body=None):
                if path == "/api/agents":
                    return [{"id": "ag-1", "name": "triage-bot"}]
                if path == "/api/projects":
                    return [{"id": "p-ci", "title": "CI Automation"}]
                return [{"id": "ap-1", "title": "Nightly Triage", "assignee_id": "ag-1", "project_id": "p-ci", "prompt": "Check open issues", "status": f"https://hooks.slack.com/services/T/B/{tok}", "triggers": []}]

            with mock.patch("ai_devkit.multica_workspace.multica_request", side_effect=fake_bad_status):
                r_bad = multica_workspace.sync_autopilots_to_multica(cfg, env=_ENV)
            self.assertEqual(r_bad[0]["status"], "FAIL")
            self.assertNotIn(tok, r_bad[0]["detail"])
            self.assertNotIn("hooks.slack.com", r_bad[0]["detail"])

            # Non-mapping remote trigger entry & index items fail closed
            def fake_bad_trig(url, t, ws, method, path, body=None):
                if path == "/api/agents":
                    return [{"id": "ag-1", "name": "triage-bot"}]
                if path == "/api/projects":
                    return [{"id": "p-ci", "title": "CI Automation"}]
                return [{"id": "ap-1", "title": "Nightly Triage", "assignee_id": "ag-1", "project_id": "p-ci", "prompt": "Check open issues", "status": "active", "triggers": [{"id": "t-1", "kind": "schedule", "cron": "0 9 * * 1-5", "timezone": "UTC"}, "garbage"]}]

            with mock.patch("ai_devkit.multica_workspace.multica_request", side_effect=fake_bad_trig):
                self.assertEqual(multica_workspace.sync_autopilots_to_multica(cfg, env=_ENV)[0]["status"], "FAIL")

            with mock.patch("ai_devkit.multica_workspace.multica_request", return_value=["bad"]):
                self.assertEqual(multica_workspace.sync_autopilots_to_multica(cfg, env=_ENV)[0]["status"], "FAIL")
                self.assertEqual(multica_workspace.sync_projects_to_multica(cfg, env=_ENV)[0]["status"], "FAIL")

            # Extra remote trigger missing id fails closed with zero DELETE writes
            def fake_missing_tid(url, t, ws, method, path, body=None):
                if method != "GET":
                    raise AssertionError(f"unexpected write {method} {path}")
                if path == "/api/agents":
                    return [{"id": "ag-1", "name": "triage-bot"}]
                if path == "/api/projects":
                    return [{"id": "p-ci", "title": "CI Automation"}]
                return [{"id": "ap-1", "title": "Nightly Triage", "assignee_id": "ag-1", "project_id": "p-ci", "prompt": "Check open issues", "status": "active", "triggers": [{"kind": "schedule", "cron": "0 2 * * *", "timezone": "UTC"}]}]

            with mock.patch("ai_devkit.multica_workspace.multica_request", side_effect=fake_missing_tid):
                r_mt = multica_workspace.sync_autopilots_to_multica(cfg, env=_ENV)
            self.assertEqual(r_mt[0]["status"], "FAIL")
            self.assertIn("missing id", r_mt[0]["detail"])

            # Omitted enabled defaults to True and assignee_name fallback matches in-sync
            _write_cfg(root, 'multica:\n  autopilots:\n    - title: "Default On"\n      assignee_agent: "triage-bot"\n')
            cfg_def = load_config(root)
            self.assertTrue(cfg_def.multica_autopilots[0]["enabled"])

            def fake_name_ref(url, t, ws, method, path, body=None):
                if path == "/api/agents":
                    return [{"id": "ag-1", "name": "triage-bot"}]
                if path == "/api/autopilots" and method == "GET":
                    return [{"id": "ap-2", "title": "Default On", "assignee_name": "triage-bot", "prompt": "", "status": "active", "triggers": []}]
                raise AssertionError(f"unexpected {method} {path}")

            with mock.patch("ai_devkit.multica_workspace.multica_request", side_effect=fake_name_ref):
                self.assertIn("in-sync", multica_workspace.sync_autopilots_to_multica(cfg_def, env=_ENV)[0]["detail"])

            # Disabled remote status triggers PATCH + duplicate/extra triggers are DELETEd
            writes: list[tuple[str, str]] = []

            def fake_converge(url, t, ws, method, path, body=None):
                if method != "GET":
                    writes.append((method, path))
                    return {}
                if path == "/api/agents":
                    return [{"id": "ag-1", "name": "triage-bot"}]
                if path == "/api/projects":
                    return [{"id": "p-ci", "title": "CI Automation"}]
                return [{
                    "id": "ap-1", "title": "Nightly Triage", "assignee_id": "ag-1", "project_id": "p-ci",
                    "prompt": "Check open issues", "status": "disabled",
                    "triggers": [
                        {"id": "t-keep", "kind": "schedule", "cron": "0 9 * * 1-5", "timezone": "UTC"},
                        {"id": "t-dup", "kind": "schedule", "cron": "00 09 * * 1,2,3,4,5", "timezone": "utc"},
                        {"id": "t-old", "kind": "schedule", "cron": "0 1 * * 7", "timezone": "UTC"},
                        {"id": "t-wh", "kind": "webhook"},
                    ],
                }]

            with mock.patch("ai_devkit.multica_workspace.multica_request", side_effect=fake_converge):
                r_cv = multica_workspace.sync_autopilots_to_multica(cfg, env=_ENV)
            self.assertEqual(r_cv[0]["status"], "PASS")
            self.assertIn("-2 trigger(s)", r_cv[0]["detail"])
            self.assertEqual(
                writes,
                [
                    ("PATCH", "/api/autopilots/ap-1"),
                    ("DELETE", "/api/autopilots/ap-1/triggers/t-dup"),
                    ("DELETE", "/api/autopilots/ap-1/triggers/t-old"),
                ],
            )

    def test_cli_sync_multica_workspace_invokes_all_four_once(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _write_cfg(root, _VALID_YAML)
            ok = [{"check": "ok", "status": "PASS", "detail": "ok"}]
            with (
                mock.patch.dict(os.environ, _ENV, clear=False),
                mock.patch("ai_devkit.cli.sync_skills_to_multica", return_value=ok) as m_sk,
                mock.patch("ai_devkit.cli.sync_agent_profiles_to_multica", return_value=ok) as m_ag,
                mock.patch("ai_devkit.cli.sync_projects_to_multica", return_value=ok) as m_pr,
                mock.patch("ai_devkit.cli.sync_autopilots_to_multica", return_value=ok) as m_ap,
            ):
                rc = cli.main(["--repo", str(root), "sync", "--sync-multica-workspace", "--dry-run"])
            self.assertEqual(rc, 0)
            for m in (m_sk, m_ag, m_pr, m_ap):
                m.assert_called_once()


if __name__ == "__main__":
    unittest.main()
