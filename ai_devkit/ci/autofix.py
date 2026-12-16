"""Two-stage zero-write-token CI autofix patch generator & verifier.

Stage 1 (`generate`): Runs with ZERO GitLab write tokens, collects `[AGENT_REPAIR]` gate diagnostics,
  requests a minimal unified diff from an online LLM, validates `git apply --check`, and emits `fix.patch`.
Stage 2 (`verify`): Validates `fix.patch` applies cleanly and passes `ai-devkit gates` before opening
  a separate child Draft MR (never force-pushes onto the original branch).
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
from typing import Any, Mapping
import urllib.request

from ..config import DevKitConfig
from ..gates.engine import format_gate_output, run_gates


def extract_unified_diff(text: str) -> str:
    m = re.search(r"```(?:diff|patch)?\s*\n(.*?)\n```", text, flags=re.S)
    candidate = m.group(1) if m else text
    lines = candidate.splitlines()
    start = next((i for i, ln in enumerate(lines) if ln.startswith(("diff --git ", "--- "))), -1)
    if start < 0:
        return ""
    return "\n".join(lines[start:]).strip() + "\n"


def generate_patch(
    cfg: DevKitConfig,
    *,
    patch_out: Path,
    report_out: Path,
    env: Mapping[str, str] | None = None,
) -> int:
    src = env if env is not None else os.environ
    if src.get("GITLAB_WRITE_TOKEN"):
        raise RuntimeError("Stage 1 autofix must run without GITLAB_WRITE_TOKEN (fail-closed privilege separation)")

    report = run_gates(cfg)
    if report["ok"]:
        report_out.parent.mkdir(parents=True, exist_ok=True)
        report_out.write_text(json.dumps({"status": "already_green", "report": report}, indent=2) + "\n", encoding="utf-8")
        return 0

    diagnostics = format_gate_output(report, fmt="agent")
    api_base = src.get("AI_AUTOFIX_API_BASE") or src.get("AI_REVIEW_API_BASE") or ""
    api_key = src.get("AI_AUTOFIX_API_KEY") or src.get("AI_REVIEW_API_KEY") or ""
    model = src.get("AI_AUTOFIX_MODEL") or "gpt-4.1"
    if not (api_base and api_key):
        report_out.parent.mkdir(parents=True, exist_ok=True)
        report_out.write_text(
            json.dumps({"status": "skipped_no_llm_key", "diagnostics": diagnostics}, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        return 1

    payload = {
        "model": model,
        "temperature": 0.0,
        "messages": [
            {"role": "system", "content": "Return ONLY a minimal unified git diff fixing the gate failures. Never inflate baselines."},
            {"role": "user", "content": diagnostics},
        ],
    }
    req = urllib.request.Request(
        f"{api_base.rstrip('/')}/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    content = str((((data.get("choices") or [{}])[0].get("message") or {}).get("content")) or "")
    patch = extract_unified_diff(content)
    if not patch:
        return 1
    patch_out.parent.mkdir(parents=True, exist_ok=True)
    patch_out.write_text(patch, encoding="utf-8")
    chk = subprocess.run(["git", "-C", str(cfg.repo_root), "apply", "--check", str(patch_out)], capture_output=True, text=True)
    report_out.parent.mkdir(parents=True, exist_ok=True)
    report_out.write_text(
        json.dumps({"status": "patch_valid" if chk.returncode == 0 else "patch_invalid", "stderr": chk.stderr}, indent=2) + "\n",
        encoding="utf-8",
    )
    return 0 if chk.returncode == 0 else 1
