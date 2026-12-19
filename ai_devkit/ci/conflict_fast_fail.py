"""Stage-1 <3s PR/MR merge-conflict fail-fast preflight (`git merge-tree --write-tree`)."""
from __future__ import annotations

import os
from pathlib import Path
import re
import subprocess

CONFLICT_FILE_RE = re.compile(r"CONFLICT\s*\([^)]+\):\s*Merge conflict in\s+(.+)$")


def _git(repo_root: Path, *args: str) -> tuple[int, str, str]:
    proc = subprocess.run(
        ["git", "-C", str(repo_root), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return proc.returncode, proc.stdout, proc.stderr


def _parse_conflict_files(stdout: str) -> list[str]:
    files: list[str] = []
    seen: set[str] = set()
    for raw in stdout.splitlines():
        ln = raw.strip()
        if not ln:
            continue
        match = CONFLICT_FILE_RE.search(ln)
        if match:
            rel = match.group(1).strip()
            if rel and rel not in seen:
                seen.add(rel)
                files.append(rel)
    if files:
        return files
    lines = stdout.splitlines()
    for ln in lines[1:]:
        s = ln.strip()
        if not s:
            break
        if s not in seen and not s.startswith(("Auto-merging ", "CONFLICT ")):
            seen.add(s)
            files.append(s)
    return files


def check_mr_conflicts(
    repo_root: Path,
    target_ref: str,
    head_ref: str = "HEAD",
) -> tuple[int, str, list[str]]:
    """Run `git merge-tree --write-tree --name-only <target_ref> <head_ref>`.

    Returns `(rc, message, conflict_files)` where `rc == 0` means clean/non-conflicting
    and `rc == 1` means a real merge conflict was detected.
    """
    rc_t, _, _ = _git(repo_root, "cat-file", "-e", f"{target_ref}^{{commit}}")
    if rc_t != 0:
        return 0, f"[conflict-preflight] SKIP: target ref {target_ref!r} not present locally", []

    rc_bh, bh_out, _ = _git(repo_root, "rev-list", "--count", f"{head_ref}..{target_ref}")
    behind = int(bh_out.strip()) if rc_bh == 0 and bh_out.strip().isdigit() else 0

    rc, out, err = _git(repo_root, "merge-tree", "--write-tree", "--name-only", target_ref, head_ref)
    if rc == 0:
        note = f"behind by {behind} commit(s), zero conflicts (rebase safe)" if behind else "up-to-date, zero conflicts"
        return 0, f"[conflict-preflight] PASS vs {target_ref}: {note}", []
    if rc == 129:
        return 0, f"[conflict-preflight] SKIP: git < 2.38 does not support --write-tree ({err.strip()})", []
    if rc != 1:
        return 0, f"[conflict-preflight] WARN: unexpected git merge-tree rc={rc} ({err.strip()}); not blocking", []

    conflicts = _parse_conflict_files(out)
    target_short = target_ref.removeprefix("origin/").removeprefix("refs/remotes/origin/")
    conflict_lines = "\n".join(f"  - {f}" for f in conflicts[:20]) if conflicts else "  - (see merge-tree output)"
    msg = (
        f"[conflict-preflight] FAIL-FAST: 当前分支与 `{target_ref}` 存在真实合并冲突（落后 {behind} 个提交），"
        "已短路跳过后续测试 / 构建 / AI 评审以节省 Runner 与 Token。\n"
        f"冲突文件 ({len(conflicts)}):\n{conflict_lines}\n"
        "修复命令：\n"
        f"  git fetch origin {target_short} && git rebase origin/{target_short} && git push --force-with-lease\n"
        "或贴 `ai:fix-conflict` 标签交由自动化代理核查解冲突。"
    )
    return 1, msg, conflicts


def run_conflict_fast_fail(
    repo_root: Path,
    *,
    target: str = "",
    head: str = "HEAD",
    force: bool = False,
) -> tuple[int, str, list[str]]:
    in_gitlab_mr = bool(os.environ.get("CI_MERGE_REQUEST_IID", "").strip())
    in_github_pr = (
        os.environ.get("GITHUB_EVENT_NAME", "").strip().lower() in ("pull_request", "pull_request_target")
        or bool(os.environ.get("GITHUB_PR_NUMBER", "").strip())
    )
    tgt = (
        target
        or os.environ.get("CI_MERGE_REQUEST_TARGET_BRANCH_NAME")
        or os.environ.get("GITHUB_BASE_REF")
        or ""
    ).strip()
    if not (force or in_gitlab_mr or in_github_pr) or not tgt:
        return 0, "[conflict-preflight] SKIP: not in PR/MR context or target branch unset", []
    target_ref = tgt if tgt.startswith(("origin/", "refs/")) else f"origin/{tgt}"
    return check_mr_conflicts(repo_root.resolve(), target_ref, head)
