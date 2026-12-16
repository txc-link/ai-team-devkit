"""Gate: MR hygiene, Agent-Ready templates, Git trailers & `ai/*` diff budget ratchet."""
from __future__ import annotations

import os
from pathlib import Path
import re
import subprocess

from ..config import DevKitConfig

REQUIRED_TEMPLATES = {
    ".gitlab/issue_templates/agent_ready.md": ("Tier-1", "I/O"),
    ".gitlab/merge_request_templates/Default.md": ("Risk Tier", "Proof of Work", "Work-Item"),
}
NON_BUSINESS_PREFIXES = ("tests/", "docs/", ".gitlab/", ".agents/", "tools/gates/baselines/")
NON_BUSINESS_SUFFIXES = (".md", ".lock", "package-lock.json", ".snap", ".json")

TRAILER_MODEL_RE = re.compile(r"^AI-Author-Model:\s*([a-zA-Z0-9._-]+)\s*$", re.M | re.I)
TRAILER_WORK_RE = re.compile(r"^Work-Item:\s*(\S+)\s*$", re.M | re.I)


def _git(repo_root: Path, *args: str) -> tuple[int, str]:
    proc = subprocess.run(["git", "-C", str(repo_root), *args], capture_output=True, text=True)
    return proc.returncode, proc.stdout


def _is_business_file(rel: str) -> bool:
    if rel.startswith(NON_BUSINESS_PREFIXES):
        return False
    if rel.endswith(NON_BUSINESS_SUFFIXES):
        return False
    return True


def check_commit_trailers(commit_messages: list[str]) -> list[str]:
    missing: list[str] = []
    for idx, msg in enumerate(commit_messages, start=1):
        has_model = bool(TRAILER_MODEL_RE.search(msg))
        has_work = bool(TRAILER_WORK_RE.search(msg))
        if not has_model or not has_work:
            first = msg.splitlines()[0] if msg.splitlines() else f"commit#{idx}"
            absent = [t for t, ok in (("AI-Author-Model", has_model), ("Work-Item", has_work)) if not ok]
            missing.append(f"commit {first!r} missing trailer(s): {', '.join(absent)}")
    return missing


def check_ai_diff_budget(numstat_lines: list[str], *, max_files: int, max_lines: int) -> list[str]:
    files: set[str] = set()
    net_lines = 0
    for line in numstat_lines:
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        added_s, deleted_s, rel = parts[0], parts[1], parts[2]
        if not _is_business_file(rel):
            continue
        files.add(rel)
        if added_s.isdigit() and deleted_s.isdigit():
            a, d = int(added_s), int(deleted_s)
            net_lines += abs(a - d) if d > a else a
    failures: list[str] = []
    if len(files) > max_files:
        failures.append(f"ai/* MR touches {len(files)} business files (limit <= {max_files})")
    if net_lines > max_lines:
        failures.append(f"ai/* MR adds {net_lines} business lines (limit <= {max_lines})")
    return failures


def check(cfg: DevKitConfig, *, write_baseline: bool = False) -> tuple[bool, str]:
    del write_baseline
    failures: list[str] = []
    for rel, needles in REQUIRED_TEMPLATES.items():
        fp = cfg.repo_root / rel
        if not fp.is_file():
            failures.append(f"missing template: {rel}")
            continue
        txt = fp.read_text(encoding="utf-8", errors="ignore")
        for needle in needles:
            if needle not in txt:
                failures.append(f"{rel} missing required marker {needle!r}")

    branch = (
        os.environ.get("CI_MERGE_REQUEST_SOURCE_BRANCH_NAME")
        or os.environ.get("CI_COMMIT_BRANCH")
        or ""
    ).strip()
    if not branch:
        rc, out = _git(cfg.repo_root, "rev-parse", "--abbrev-ref", "HEAD")
        branch = out.strip() if rc == 0 else ""

    base_sha = (os.environ.get("CI_MERGE_REQUEST_DIFF_BASE_SHA") or os.environ.get("AI_DEVKIT_BASE_REF") or "").strip()
    in_mr = bool(os.environ.get("CI_MERGE_REQUEST_IID", "").strip())
    is_ai_branch = branch.startswith("ai/")

    if base_sha and (in_mr or is_ai_branch):
        rc_b, _ = _git(cfg.repo_root, "cat-file", "-e", f"{base_sha}^{{commit}}")
        if rc_b == 0:
            rev_range = f"{base_sha}..HEAD" if is_ai_branch else "-n 1 HEAD"
            rc_log, log_out = (
                _git(cfg.repo_root, "log", "--format=%B%x1e", rev_range)
                if ".." in rev_range
                else _git(cfg.repo_root, "log", "-n", "1", "--format=%B%x1e", "HEAD")
            )
            if rc_log == 0 and log_out.strip():
                msgs = [m.strip() for m in log_out.split("\x1e") if m.strip()]
                failures.extend(check_commit_trailers(msgs))
            if is_ai_branch:
                rc_num, num_out = _git(cfg.repo_root, "diff", "--numstat", f"{base_sha}...HEAD")
                if rc_num == 0:
                    failures.extend(
                        check_ai_diff_budget(
                            num_out.splitlines(),
                            max_files=cfg.max_ai_business_files,
                            max_lines=cfg.max_ai_net_lines,
                        )
                    )

    if failures:
        return False, "; ".join(failures[:8])
    return True, "PASS: templates, trailers & ai/* diff budget verified"
