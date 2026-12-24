"""Tests for v2.1 GitHub templates, label SSOT, and sanitized Rancher IaC manifests."""
from __future__ import annotations

from pathlib import Path
import re
import subprocess
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]


class RancherIaCAndTemplatesTests(unittest.TestCase):
    def test_github_labels_and_template_parity(self):
        tmpl = (REPO_ROOT / "ai_devkit" / "templates" / "github_labels.yml.tmpl").read_text(encoding="utf-8")
        repo_labels = (REPO_ROOT / ".github" / "labels.yml").read_text(encoding="utf-8")
        for lbl in ("bot:codex", "bot:pi", "bot:claude", "ai:fixing", "ai:fix-failed", "tier3:approved", "mq:ready"):
            self.assertIn(f'name: "{lbl}"', tmpl)
            self.assertIn(f'name: "{lbl}"', repo_labels)

    def test_rancher_templates_contain_zero_secrets_or_private_hosts(self):
        rancher_dir = REPO_ROOT / "deploy" / "rancher"
        files = sorted(p for p in rancher_dir.rglob("*") if p.is_file())
        self.assertGreaterEqual(len(files), 6)
        forbidden = (
            ("private_ip_10", re.compile(r"\b10\.103\.")),
            ("private_ip_192", re.compile(r"\b192\.168\.")),
            ("personal_domain", re.compile(r"sleepnow\.top", re.I)),
            ("personal_home", re.compile(r"/Users/")),
            ("secret_sk", re.compile(r"\bsk-[A-Za-z0-9]{16,}")),
            ("secret_ghp", re.compile(r"\bghp_[A-Za-z0-9]{16,}")),
            ("secret_pat", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{16,}")),
        )
        for fp in files:
            txt = fp.read_text(encoding="utf-8")
            for name, pat in forbidden:
                self.assertIsNone(pat.search(txt), f"{fp} matched forbidden pattern {name}")


    def test_workflows_and_templates_supply_chain_hardening(self):
        expected_sha = "fa0500f6b7e41d28791ebc680f5dd9899cd42b58629218a5f041efa899151a8e"
        ci_yml = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        ci_tmpl_raw = (REPO_ROOT / "ai_devkit" / "templates" / "github_ci.yml.tmpl").read_text(encoding="utf-8")
        ci_tmpl = ci_tmpl_raw.format(default_branch="main", github_runner="ubuntu-latest")
        for text in (ci_yml, ci_tmpl):
            self.assertIn(expected_sha, text)
            self.assertIn("sha256sum -c -", text)
            self.assertIn("failure|timed_out", text)
            self.assertIn('cancelled) STATUS="cancelled" ;;', text)
            self.assertNotIn("--forge support pending PR #7", text)
        self.assertIn("github.event.pull_request.head.repo.full_name == github.repository", ci_tmpl)
        self.assertEqual(ci_tmpl.count("head.repo.full_name == github.repository"), 2)

        rel_yml = (REPO_ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
        self.assertIn("permissions:\n  contents: read", rel_yml)
        self.assertIn("permissions:\n      contents: write", rel_yml)
        self.assertIn("setuptools wheel", rel_yml)
        self.assertIn("devkit-release-smoke", rel_yml)
        self.assertIn("SHA256SUMS.txt", rel_yml)

        mq_yml = (REPO_ROOT / ".github" / "workflows" / "pr-merge-queue-and-radar.yml").read_text(encoding="utf-8")
        mq_tmpl_raw = (REPO_ROOT / "ai_devkit" / "templates" / "github_merge_queue.yml.tmpl").read_text(encoding="utf-8")
        mq_tmpl = mq_tmpl_raw.format(default_branch="main", github_runner="ubuntu-latest")
        for text in (mq_yml, mq_tmpl):
            self.assertIn('"ai:fix-failed"', text)
            self.assertIn("github.event.action == 'labeled'", text)
            self.assertNotIn("--help 2>&1 | grep -q -- '--no-dispatch-fixes'", text)

        dockerfile = (REPO_ROOT / "deploy" / "rancher" / "arc" / "Dockerfile.arc-runner").read_text(encoding="utf-8")
        self.assertIn("setuptools wheel build", dockerfile)
        self.assertIn("gitleaks version", dockerfile)
        self.assertIn("COPY gh /usr/local/bin/gh", dockerfile)
        self.assertIn("gh --version", dockerfile)
        self.assertIn("ai_devkit.__version__ == os.environ['AI_DEVKIT_VERSION']", dockerfile)

        build_wf = (REPO_ROOT / ".github" / "workflows" / "build-rancher-images.yml").read_text(encoding="utf-8")
        self.assertIn("permissions:\n  contents: read", build_wf)
        self.assertNotIn("sleepnow.top", build_wf)
        self.assertIsNone(re.search(r"run:.*\$\{\{\s*inputs\.", build_wf, re.S))
        for run_block in re.findall(r"run:\s*\|?\n((?:[ ]{10,}.*\n)+)", build_wf):
            self.assertNotIn("${{ inputs.", run_block)

    def test_v221_backport_templates_relay_and_pr_cadence(self):
        ci_yml = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        ci_tmpl_raw = (REPO_ROOT / "ai_devkit" / "templates" / "github_ci.yml.tmpl").read_text(encoding="utf-8")
        ci_tmpl = ci_tmpl_raw.format(default_branch="main", github_runner="ubuntu-latest")
        for text in (ci_yml, ci_tmpl):
            self.assertIn("github.event.pull_request.draft != true", text)
        self.assertIn("multica-kb-sync:", ci_tmpl)
        self.assertIn("python -m ai_devkit kb-sync sync-git", ci_tmpl)

        mq_tmpl_raw = (REPO_ROOT / "ai_devkit" / "templates" / "github_merge_queue.yml.tmpl").read_text(encoding="utf-8")
        mq_tmpl = mq_tmpl_raw.format(default_branch="main", github_runner="ubuntu-latest")
        self.assertIn("converted_to_draft", mq_tmpl)
        self.assertIn("multica-notify --forge github --pipeline-status success", mq_tmpl)

        relay_tmpl_raw = (REPO_ROOT / "ai_devkit" / "templates" / "github_multica_triage_relay.yml.tmpl").read_text(
            encoding="utf-8"
        )
        relay_rendered = relay_tmpl_raw.format(default_branch="main", github_runner="ubuntu-latest")
        relay_wf = (REPO_ROOT / ".github" / "workflows" / "multica-triage-relay.yml").read_text(encoding="utf-8")
        self.assertEqual(relay_rendered, relay_wf)
        self.assertIn("permissions:\n  contents: read", relay_wf)
        self.assertIn("MULTICA_TRIAGE_WEBHOOK_URL", relay_wf)
        self.assertIn("MULTICA_TRIAGE_WEBHOOK_SECRET", relay_wf)
        self.assertIn("actions/setup-python@v5", relay_wf)
        self.assertIn("tools/ci/_devkit_loader.py", relay_wf)
        self.assertIn("python3 -m ai_devkit orchestration emit-event --help", relay_wf)
        self.assertIn("persist-credentials: false", relay_wf)
        self.assertGreater(
            relay_wf.index("MULTICA_TRIAGE_WEBHOOK_SECRET"),
            relay_wf.index("Forward filtered event"),
        )
        self.assertGreater(
            relay_wf.index("MULTICA_TRIAGE_WEBHOOK_URL"),
            relay_wf.index("Forward filtered event"),
        )
        self.assertIn("github.event.workflow_run.event == 'push'", relay_wf)
        self.assertIn("github.event.workflow_run.head_repository.full_name == github.repository", relay_wf)
        self.assertIn("%{http_code}", relay_wf)
        run_blocks = re.findall(r"run:\s*\|?\n((?:[ ]{10,}.*\n)+)", relay_wf)
        self.assertEqual(len(run_blocks), 2)
        for run_block in run_blocks:
            self.assertNotIn("${{", run_block)
            chk = subprocess.run(["bash", "-n"], input=run_block, text=True, capture_output=True)
            self.assertEqual(chk.returncode, 0, chk.stderr)
        fwd_script = "\n".join(line[10:] for line in run_blocks[1].splitlines())
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            stub_bin = tdir / "bin"
            stub_bin.mkdir()
            (stub_bin / "python3").write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
            marker = tdir / "curl_args.txt"
            (stub_bin / "curl").write_text(
                f"#!/bin/sh\nprintf '%s\\n' \"$@\" > '{marker}'\n",
                encoding="utf-8",
            )
            (stub_bin / "python3").chmod(0o755)
            (stub_bin / "curl").chmod(0o755)
            ev_file = tdir / "event.json"
            ev_file.write_text("{}", encoding="utf-8")
            base_env = {
                "PATH": f"{stub_bin}:/bin:/usr/bin",
                "MULTICA_TRIAGE_WEBHOOK_URL": "https://example.invalid/hook",
                "GH_EVENT_NAME": "issues",
                "GH_DELIVERY_ID": "1-1",
                "GH_REPOSITORY": "acme/demo",
                "GH_HEAD_SHA": "abc1234",
                "GITHUB_SERVER_URL": "https://github.com",
                "GITHUB_RUN_ID": "1",
                "GITHUB_EVENT_PATH": str(ev_file),
            }
            fail_res = subprocess.run(
                ["bash", "-eo", "pipefail", "-c", fwd_script],
                env={**base_env, "MULTICA_TRIAGE_WEBHOOK_SECRET": "dummy-hmac-" + "val"},
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(fail_res.returncode, 0)
            self.assertIn("FAIL: MULTICA_TRIAGE_WEBHOOK_SECRET is set", fail_res.stderr)
            self.assertFalse(marker.exists())
            ok_res = subprocess.run(
                ["bash", "-eo", "pipefail", "-c", fwd_script],
                env={**base_env, "MULTICA_TRIAGE_WEBHOOK_SECRET": ""},
                capture_output=True,
                text=True,
            )
            self.assertEqual(ok_res.returncode, 0, ok_res.stderr)
            self.assertIn(f"@{ev_file}", marker.read_text(encoding="utf-8"))

        agents_tmpl = (REPO_ROOT / "ai_devkit" / "templates" / "AGENTS.md.tmpl").read_text(encoding="utf-8")
        autopilot_skill = (
            REPO_ROOT / "ai_devkit" / "templates" / "skills" / "ai-autopilot" / "SKILL.md"
        ).read_text(encoding="utf-8")
        for text in (agents_tmpl, autopilot_skill):
            self.assertIn("Tier A", text)
            self.assertIn("Tier B", text)
            self.assertIn("Tier C", text)

    def test_v222_radar_daemon_dual_image_workflow_and_agents_contract(self):
        radar_yaml = (
            REPO_ROOT / "deploy" / "rancher" / "multica" / "github-pr-radar.example.yaml"
        ).read_text(encoding="utf-8")
        self.assertIn('command: ["python3", "-m", "ai_devkit", "ci", "radar-daemon"]', radar_yaml)
        self.assertIn("multica-agent-runtime:devkit2.9.0", radar_yaml)
        self.assertNotIn("configMap", radar_yaml)
        self.assertNotIn("radar-loop.py", radar_yaml)
        self.assertNotIn("git clone", radar_yaml)

        agent_df = (
            REPO_ROOT / "deploy" / "rancher" / "multica" / "Dockerfile.agent-runtime"
        ).read_text(encoding="utf-8")
        self.assertIn("ARG AI_DEVKIT_VERSION=2.9.0", agent_df)
        self.assertIn("ai_devkit.__version__ == os.environ['AI_DEVKIT_VERSION']", agent_df)
        self.assertIn("radar-daemon --help", agent_df)

        arc_df = (REPO_ROOT / "deploy" / "rancher" / "arc" / "Dockerfile.arc-runner").read_text(encoding="utf-8")
        self.assertIn("ARG AI_DEVKIT_VERSION=2.9.0", arc_df)

        runner_vals = (
            REPO_ROOT / "deploy" / "rancher" / "arc" / "values-runner.example.yaml"
        ).read_text(encoding="utf-8")
        self.assertIn("arc-runner:2.339.1-devkit2.9.0", runner_vals)

        runtime_yaml = (
            REPO_ROOT / "deploy" / "rancher" / "multica" / "multica-agent-runtime.example.yaml"
        ).read_text(encoding="utf-8")
        self.assertIn("multica-agent-runtime:devkit2.9.0", runtime_yaml)

        build_wf = (REPO_ROOT / ".github" / "workflows" / "build-rancher-images.yml").read_text(encoding="utf-8")
        for needle in (
            "build_arc_runner:",
            "build_agent_runtime:",
            "open_gitops_bump_pr:",
            "default: false",
            "deploy/rancher/multica/Dockerfile.agent-runtime",
            "devkit${DEVKIT_VER}",
            "vars.AI_DEVKIT_GITOPS_REPO",
            "secrets.AI_DEVKIT_GITOPS_BUMP_TOKEN",
            "AGENT_BUILD_CONTEXT_DIR",
            "ARC_BUILD_CONTEXT_DIR",
            "radar-daemon --help",
        ):
            self.assertIn(needle, build_wf)
        self.assertNotIn("ailink-gitops", build_wf)
        self.assertNotIn("uni-ai-platform", build_wf)
        self.assertIsNone(re.search(r"run:.*\$\{\{\s*inputs\.", build_wf, re.S))

        agents_md = (REPO_ROOT / "AGENTS.md").read_text(encoding="utf-8")
        self.assertLessEqual(len(agents_md.splitlines()), 120)
        for needle in (
            "ai-team-devkit",
            "ailink-gitops",
            "Upstream-First",
            "Expand-Contract",
            "devkit → gitops → consumer",
            "radar-daemon",
        ):
            self.assertIn(needle, agents_md)

    def test_rancher_dockerfiles_have_valid_instructions_and_no_bare_heredoc(self):
        valid_instructions = {
            "ARG",
            "FROM",
            "USER",
            "SHELL",
            "ENV",
            "RUN",
            "COPY",
            "ADD",
            "WORKDIR",
            "EXPOSE",
            "ENTRYPOINT",
            "CMD",
            "LABEL",
            "VOLUME",
            "HEALTHCHECK",
            "STOPSIGNAL",
            "ONBUILD",
        }
        dockerfiles = sorted((REPO_ROOT / "deploy" / "rancher").rglob("Dockerfile*"))
        self.assertGreaterEqual(len(dockerfiles), 2)
        for df in dockerfiles:
            raw_lines = df.read_text(encoding="utf-8").splitlines()
            has_syntax_directive = any(
                ln.strip().lower().startswith("# syntax=docker/dockerfile:1") for ln in raw_lines[:5]
            )
            logical_lines: list[tuple[int, str]] = []
            buf = ""
            start_lineno = 0
            for lineno, line in enumerate(raw_lines, start=1):
                stripped = line.strip()
                if not buf:
                    if not stripped or stripped.startswith("#"):
                        continue
                    start_lineno = lineno
                    buf = stripped
                else:
                    if stripped.startswith("#"):
                        continue
                    buf = f"{buf} {stripped}"
                if buf.endswith("\\"):
                    buf = buf[:-1].rstrip()
                else:
                    logical_lines.append((start_lineno, buf))
                    buf = ""
            self.assertEqual(buf, "", f"{df}: dangling line continuation starting at line {start_lineno}")
            for lineno, stmt in logical_lines:
                kw = stmt.split(None, 1)[0]
                self.assertIn(
                    kw,
                    valid_instructions,
                    f"{df}:{lineno}: invalid Dockerfile instruction {kw!r} in {stmt[:80]!r}",
                )
                if kw == "RUN" and not has_syntax_directive:
                    self.assertIsNone(
                        re.search(r"<<-?\s*['\"]?[A-Za-z_]", stmt),
                        f"{df}:{lineno}: bare heredoc in RUN without BuildKit syntax directive",
                    )

    def test_v23_gitlab_ci_template_parity_and_yaml_lint_guards(self):
        expected_sha = "fa0500f6b7e41d28791ebc680f5dd9899cd42b58629218a5f041efa899151a8e"
        raw = (REPO_ROOT / "ai_devkit" / "templates" / "gitlab-ci.yml.tmpl").read_text(encoding="utf-8")
        rendered = raw.format(ci_python_image="python:3.12-slim", runner_tags_yaml="    - docker")
        for needle in (
            expected_sha,
            "sha256sum -c -",
            "conflict-fast-fail:",
            "mechanical-gates-and-secrets:",
            "rebase-reuse --forge gitlab --plan",
            "--emit-verdict unit-tests",
            "mr-ai-review:",
            "overlap-notify --forge gitlab",
            "ai-review-fix-dispatch:",
            "ai-autofix-generate:",
            "multica-notify --forge gitlab --pipeline-status auto",
            "multica-kb-sync:",
            "weekly-northstar-and-entropy-gc:",
            "optional: true",
            "GIT_DEPTH: \"0\"",
            "CI_MERGE_REQUEST_DIFF_BASE_SHA",
        ):
            self.assertIn(needle, rendered)
        for bad in (
            r"10\.103\.",
            r"192\.168\.",
            r"sleepnow\.top",
            "uni" + "stip",
            "gep-stack-" + "poc",
        ):
            self.assertIsNone(re.search(bad, rendered, re.I), f"gitlab-ci.yml.tmpl matched forbidden pattern {bad}")

        # GitLab CI lint guard: never mix top-level `when:` with `rules:` in the same job.
        job_blocks = re.split(r"(?m)^(?=[A-Za-z0-9_.-]+:\s*$)", rendered)
        for blk in job_blocks:
            if not blk.strip():
                continue
            has_rules = bool(re.search(r"(?m)^  rules:\s*$", blk))
            has_top_when = bool(re.search(r"(?m)^  when:\s*\S+", blk))
            self.assertFalse(has_rules and has_top_when, f"Job mixes top-level when: with rules:\n{blk[:200]}")

    def test_v28_gitlab_rancher_templates_and_build_workflow_parity(self):
        gl_dir = REPO_ROOT / "deploy" / "rancher" / "gitlab"
        gl_df = (gl_dir / "Dockerfile.gitlab-ci").read_text(encoding="utf-8")
        self.assertIn("ARG AI_DEVKIT_VERSION=2.9.0", gl_df)
        self.assertIn("gitleaks version", gl_df)
        self.assertIn("ai_devkit.__version__ == os.environ['AI_DEVKIT_VERSION']", gl_df)
        self.assertIn("radar-daemon --help", gl_df)

        gl_runner = (gl_dir / "values-gitlab-runner.example.yaml").read_text(encoding="utf-8")
        self.assertIn("gitlab-python-devkit:2.9.0", gl_runner)
        self.assertIn("secret: gitlab-runner-token", gl_runner)
        self.assertIn("serviceAccount:", gl_runner)

        gl_radar = (gl_dir / "gitlab-mr-radar.example.yaml").read_text(encoding="utf-8")
        self.assertIn('command: ["python3", "-m", "ai_devkit", "ci", "radar-daemon", "--forge", "gitlab"]', gl_radar)
        self.assertIn("multica-agent-runtime:devkit2.9.0", gl_radar)
        self.assertIn("RADAR_GITLAB_TOKEN_FILE", gl_radar)
        self.assertIn("/tmp/radar/heartbeat", gl_radar)

        gl_readme = (gl_dir / "README.md").read_text(encoding="utf-8")
        self.assertIn("submit-bot-review --forge gitlab", gl_readme)
        self.assertIn("Push Mirroring", gl_readme)

        agent_df = (REPO_ROOT / "deploy" / "rancher" / "multica" / "Dockerfile.agent-runtime").read_text(encoding="utf-8")
        self.assertIn("GLAB_TARBALL_URL", agent_df)
        self.assertIn("GLAB_SHA256", agent_df)
        self.assertIn("sha256sum -c -", agent_df)

        build_wf = (REPO_ROOT / ".github" / "workflows" / "build-rancher-images.yml").read_text(encoding="utf-8")
        for needle in (
            "build_gitlab_ci_image:",
            "BUILD_GITLAB_CI_IMAGE",
            "GITLAB_CI_BUILD_CONTEXT_DIR",
            "deploy/rancher/gitlab/Dockerfile.gitlab-ci",
            "/gitlab-python-devkit:",
        ):
            self.assertIn(needle, build_wf)
        self.assertIsNone(re.search(r"run:.*\$\{\{\s*inputs\.", build_wf, re.S))


if __name__ == "__main__":
    unittest.main()
