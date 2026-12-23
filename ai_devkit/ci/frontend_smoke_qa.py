#!/usr/bin/env python3
"""Headless Chromium Playwright smoke QA + idempotent PR/MR report poster (dual-forge, pure stdlib)."""
from __future__ import annotations

import os
from pathlib import Path
import shlex
import subprocess
import time
from typing import Any, Mapping
import urllib.error
import urllib.parse
import urllib.request

from ..config import DevKitConfig
from ..forge.env import append_github_step_summary, resolve_change_context
from ..forge.github import GitHubClient
from ..forge.gitlab import gitlab_get_paginated, gitlab_request

DEFAULT_QA_MARKER = "<!-- ai-devkit-qa-smoke -->"
DEFAULT_ROUTES = ("/",)
SAFE_SUBPROCESS_ENV_KEYS = (
    "PATH",
    "HOME",
    "USER",
    "LANG",
    "LC_ALL",
    "TZ",
    "TMPDIR",
    "TEMP",
    "TMP",
    "SystemRoot",
    "COMSPEC",
    "NODE_OPTIONS",
    "NODE_PATH",
    "PW_NODE_PATH",
    "PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH",
    "PLAYWRIGHT_BROWSERS_PATH",
)

PW_RUNNER_JS = r"""
const fs = require('fs');
const path = require('path');
const { chromium } = require('playwright-core');
(async () => {
  const baseUrl = process.env.QA_BASE_URL.replace(/\/$/, '');
  const routes = JSON.parse(process.env.QA_ROUTES_JSON || '["/"]');
  const allowStatuses = JSON.parse(process.env.QA_ALLOW_STATUSES_JSON || '[]');
  const outDir = process.env.QA_OUT_DIR;
  fs.mkdirSync(outDir, { recursive: true });
  const browser = await chromium.launch({
    executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH || undefined,
    headless: true,
    args: ['--no-sandbox', '--disable-dev-shm-usage'],
  });
  const results = [];
  try {
    for (const route of routes) {
      const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
      const consoleErrors = [];
      const pageErrors = [];
      page.on('console', (m) => { if (m.type() === 'error') consoleErrors.push(m.text().slice(0, 180)); });
      page.on('pageerror', (e) => pageErrors.push(String(e).slice(0, 180)));
      const slug = route === '/' ? 'home' : route.replace(/^\/+/, '').replace(/[^a-zA-Z0-9_-]+/g, '_');
      const shot = `${slug}.png`;
      const t0 = Date.now();
      let status = 0, navError = '';
      try {
        const resp = await page.goto(`${baseUrl}${route}`, { waitUntil: 'domcontentloaded', timeout: 25000 });
        status = resp ? resp.status() : 0;
        await page.waitForTimeout(1200);
        await page.screenshot({ path: path.join(outDir, shot), fullPage: false });
      } catch (err) {
        navError = String(err).slice(0, 200);
      }
      const statusOk = (status >= 200 && status < 400) || allowStatuses.includes(status);
      results.push({
        route, status, durationMs: Date.now() - t0, consoleErrors, pageErrors, navError, screenshot: shot,
        ok: !navError && statusOk && pageErrors.length === 0,
      });
      await page.close();
    }
  } finally {
    await browser.close();
  }
  console.log(JSON.stringify(results));
})();
"""


def build_safe_next_env(source_env: Mapping[str, str] | None = None, *, port: int = 3011) -> dict[str, str]:
    """Build a minimal allowlisted env for unreviewed Next.js smoke processes (zero CI secrets)."""
    src = source_env if source_env is not None else os.environ
    env: dict[str, str] = {}
    for key in SAFE_SUBPROCESS_ENV_KEYS:
        if key in src:
            env[key] = str(src[key])
    for key, val in src.items():
        if key.startswith("NEXT_PUBLIC_"):
            env[key] = str(val)
    env["NODE_ENV"] = "production"
    env["NEXT_TELEMETRY_DISABLED"] = "1"
    env["HOSTNAME"] = "127.0.0.1"
    env["PORT"] = str(port)
    return env


def wait_http_ready(url: str, timeout_s: int = 35) -> bool:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=2) as resp:
                if resp.status < 500:
                    return True
        except urllib.error.HTTPError as exc:
            if exc.code < 500:
                return True
        except Exception:
            pass
        time.sleep(0.6)
    return False


def start_next_server(
    frontend_dir: Path,
    port: int,
    log_file: Any,
    *,
    prebaked_node_modules: str = "",
    start_cmd: list[str] | None = None,
) -> subprocess.Popen[Any]:
    nm = frontend_dir / "node_modules"
    prebaked_raw = (prebaked_node_modules or os.environ.get("AI_DEVKIT_PREBAKED_NODE_MODULES") or "").strip()
    if prebaked_raw and not nm.exists():
        prebaked = Path(prebaked_raw)
        if prebaked.is_dir():
            nm.symlink_to(prebaked)
    cmd = list(start_cmd) if start_cmd else ["node", "node_modules/next/dist/bin/next", "start", "-H", "127.0.0.1", "-p", str(port)]
    return subprocess.Popen(
        cmd,
        cwd=str(frontend_dir),
        env=build_safe_next_env(port=port),
        stdout=log_file,
        stderr=subprocess.STDOUT,
    )


def run_playwright_routes(
    base_url: str,
    routes: list[str],
    out_dir: Path,
    *,
    allow_statuses: list[int] | None = None,
    pw_node_path: str = "",
) -> list[dict[str, Any]]:
    import json

    env = build_safe_next_env()
    pw_node = (pw_node_path or env.get("PW_NODE_PATH") or "/opt/pw-node/node_modules").strip()
    if pw_node:
        env["NODE_PATH"] = f"{pw_node}:{env['NODE_PATH']}" if env.get("NODE_PATH") else pw_node
    env["QA_BASE_URL"] = base_url
    env["QA_ROUTES_JSON"] = json.dumps(routes)
    env["QA_OUT_DIR"] = str(out_dir.resolve())
    env["QA_ALLOW_STATUSES_JSON"] = json.dumps(allow_statuses or [])
    proc = subprocess.run(["node", "-e", PW_RUNNER_JS], env=env, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"Playwright runner failed (rc={proc.returncode}): {(proc.stderr or proc.stdout)[-800:]}")
    lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
    return json.loads(lines[-1])


def render_qa_comment(
    results: list[dict[str, Any]],
    *,
    qa_marker: str = DEFAULT_QA_MARKER,
    job_url: str = "",
    artifacts_rel_dir: str = "artifacts/qa-screenshots",
    commit_sha: str = "",
) -> str:
    passed = sum(1 for r in results if r.get("ok"))
    rows: list[str] = []
    for r in results:
        mark = "PASS" if r.get("ok") else "FAIL"
        shot = str(r.get("screenshot") or "")
        shot_cell = f"[{shot}]({job_url.rstrip('/')}/artifacts/file/{artifacts_rel_dir}/{shot})" if (job_url and shot) else f"`{shot}`"
        errs = len(r.get("pageErrors") or []) + len(r.get("consoleErrors") or [])
        rows.append(
            f"| `{r.get('route')}` | **{mark}** (`HTTP {r.get('status')}`) | `{errs}` | `{r.get('durationMs')}ms` | {shot_cell} |"
        )
    table = "\n".join(rows) or "| _(none)_ | - | - | - | - |"
    return (
        f"{qa_marker}\n"
        f"## 前端无头 Chromium 冒烟 QA（{passed}/{len(results)} 通过）\n\n"
        f"- **提交**：`{commit_sha[:8] or 'local'}`"
        + (f" | [查看 CI 任务与截图]({job_url})" if job_url else "")
        + "\n\n| 路由 | 状态 | 控制台/页面报错 | 加载耗时 | 截图 |\n"
        "| :--- | :--- | :--- | :--- | :--- |\n"
        f"{table}\n\n"
        "_由 `ai-devkit ci frontend-smoke-qa` 幂等更新。_\n"
    )


def upsert_gitlab_qa_note(
    api_v4: str,
    project_id: str,
    mr_iid: str,
    token: str,
    qa_marker: str,
    body: str,
) -> str:
    enc_proj = urllib.parse.quote(str(project_id), safe="")
    notes_path = f"projects/{enc_proj}/merge_requests/{mr_iid}/notes"
    notes = gitlab_get_paginated(api_v4, token, notes_path, per_page=100, max_pages=10)
    existing = next((n for n in notes if qa_marker in str(n.get("body") or "")), None)
    if existing is not None:
        if str(existing.get("body") or "").strip() == body.strip():
            return "unchanged"
        gitlab_request(api_v4, token, f"{notes_path}/{existing['id']}", method="PUT", body={"body": body})
        return "updated qa note"
    gitlab_request(api_v4, token, notes_path, method="POST", body={"body": body})
    return "created qa note"


def _parse_start_cmd(raw_cmd: str | list[str] | tuple[str, ...] | None, port: int) -> list[str] | None:
    if not raw_cmd:
        return None
    parts = list(raw_cmd) if isinstance(raw_cmd, (list, tuple)) else shlex.split(str(raw_cmd))
    tokens = [str(part).replace("{port}", str(port)) for part in parts if str(part)]
    return tokens or None


def run_frontend_smoke_qa(
    cfg: DevKitConfig,
    *,
    forge: str = "auto",
    frontend_dir: str = "",
    routes: list[str] | tuple[str, ...] | None = None,
    base_url: str = "",
    start_cmd: str | list[str] | tuple[str, ...] | None = None,
    health_url: str = "",
    port: int = 3011,
    output_dir: str = "artifacts/qa-screenshots",
    allow_statuses: list[int] | None = None,
    ready_timeout: int = 35,
    qa_marker: str = "",
    prebaked_node_modules: str = "",
    require_build: bool = False,
    post_comment: bool = True,
    dry_run: bool = False,
    api_url: str = "",
    project_id: str = "",
    repo_slug: str = "",
    mr_number: str = "",
    env: Mapping[str, str] | None = None,
) -> int:
    import json

    src_env = env if env is not None else os.environ
    eff_routes = [str(r).strip() for r in (routes if routes is not None else cfg.ci_frontend_routes) if str(r).strip()]
    if not eff_routes:
        eff_routes = list(DEFAULT_ROUTES)
    eff_marker = (qa_marker or cfg.ci_qa_marker or DEFAULT_QA_MARKER).strip()
    ws_cfg = cfg.ci_web_smoke if isinstance(cfg.ci_web_smoke, Mapping) else {}
    eff_fdir_raw = (frontend_dir or cfg.ci_frontend_dir or str(ws_cfg.get("dir") or "") or "").strip()
    eff_start_cmd = _parse_start_cmd(start_cmd if start_cmd is not None else ws_cfg.get("start_cmd"), port)
    eff_health_raw = str(health_url or ws_cfg.get("health_url") or "").strip()
    out_dir = Path(output_dir)

    if dry_run:
        sample = [
            {"route": r, "status": 200, "durationMs": 120, "consoleErrors": [], "pageErrors": [], "screenshot": f"{'home' if r == '/' else r.strip('/').replace('/', '_')}.png", "ok": True}
            for r in eff_routes
        ]
        print(render_qa_comment(sample, qa_marker=eff_marker, artifacts_rel_dir=output_dir.replace("\\", "/"), commit_sha="dryrun00"))
        return 0

    proc: subprocess.Popen[Any] | None = None
    log_handle: Any = None
    eff_base = base_url.strip()
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
        if not eff_base:
            fdir = Path(eff_fdir_raw or ("" if eff_start_cmd else "frontend"))
            if not eff_fdir_raw and eff_start_cmd:
                fdir = cfg.repo_root
            elif not fdir.is_absolute():
                fdir = (cfg.repo_root / fdir).resolve()
            if not eff_start_cmd and not (fdir / ".next" / "BUILD_ID").is_file():
                if require_build:
                    print(f"[frontend_smoke_qa] FAIL: .next/BUILD_ID missing in {fdir}", file=__import__("sys").stderr)
                    return 1
                print(f"[frontend_smoke_qa] .next/BUILD_ID absent in {fdir}; skipping browser smoke cleanly.")
                return 0
            log_handle = (out_dir / "next-server.log").open("w", encoding="utf-8")
            proc = start_next_server(fdir, port, log_handle, prebaked_node_modules=prebaked_node_modules, start_cmd=eff_start_cmd)
            eff_base = f"http://127.0.0.1:{port}"
            probe_url = eff_health_raw.replace("{port}", str(port)) if eff_health_raw else eff_base
            if not wait_http_ready(probe_url, timeout_s=ready_timeout):
                raise RuntimeError(f"Web server did not become ready at {probe_url} within {ready_timeout}s")

        results = run_playwright_routes(eff_base, eff_routes, out_dir, allow_statuses=allow_statuses)
        (out_dir / "qa-smoke-report.json").write_text(json.dumps(results, indent=2, ensure_ascii=False), encoding="utf-8")
        commit_sha = (
            str(src_env.get("CI_COMMIT_SHA") or src_env.get("GITHUB_PR_HEAD_SHA") or src_env.get("GITHUB_SHA") or "").strip()
        )
        comment = render_qa_comment(
            results,
            qa_marker=eff_marker,
            job_url=str(src_env.get("CI_JOB_URL") or "").strip(),
            artifacts_rel_dir=output_dir.replace("\\", "/"),
            commit_sha=commit_sha,
        )

        ctx = resolve_change_context(
            repo_root=cfg.repo_root,
            explicit_forge="" if forge == "auto" else forge,
            env=src_env,
            env_prefix=cfg.env_prefix,
        )
        eff_num = str(mr_number or ctx.get("number") or "").strip().lstrip("#!")
        if ctx["forge"] == "github":
            append_github_step_summary(comment, env=src_env)
            if post_comment:
                gh_api, gh_repo, gh_tok = cfg.resolve_github_auth(env=src_env)
                eff_repo = repo_slug or str(ctx.get("repo") or gh_repo)
                if eff_repo and eff_num and gh_tok:
                    gh = GitHubClient(eff_repo, gh_tok, api_url=api_url or gh_api)
                    status = gh.upsert_pr_comment(eff_num, eff_marker, comment)
                    print(f"[frontend_smoke_qa] {status} on PR #{eff_num}")
                else:
                    print(comment)
            else:
                print(comment)
        else:
            if post_comment:
                gl_api, gl_proj, gl_tok = cfg.resolve_gitlab_auth(env=src_env)
                eff_api = (api_url or gl_api).rstrip("/")
                eff_proj = project_id or gl_proj
                if eff_api and eff_proj and eff_num and gl_tok:
                    status = upsert_gitlab_qa_note(eff_api, eff_proj, eff_num, gl_tok, eff_marker, comment)
                    print(f"[frontend_smoke_qa] {status} on MR !{eff_num}")
                else:
                    print(comment)
            else:
                print(comment)
        return 0 if all(r.get("ok") for r in results) else 1
    finally:
        if proc is not None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
        if log_handle is not None:
            log_handle.close()


run_web_smoke_qa = run_frontend_smoke_qa
