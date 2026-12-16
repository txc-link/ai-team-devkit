"""Gate: Immutable-judge anti-cheat guard (blocks shrink-only baseline inflation & gate bypasses)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
from typing import Any

from ..config import DevKitConfig

FORBIDDEN_BYPASS_MARKERS = (
    "# noqa: gate",
    "# gate: ignore",
    "AI_DEVKIT_SKIP_GATES=1",
    "SKIP_MECHANICAL_GATES=1",
)


def _git(repo_root: Path, *args: str) -> tuple[int, str]:
    proc = subprocess.run(["git", "-C", str(repo_root), *args], capture_output=True, text=True)
    return proc.returncode, proc.stdout


def compare_baseline_objects(old_obj: Any, new_obj: Any, prefix: str = "") -> list[str]:
    """Return violations if new_obj inflates any numeric limit, dict keys, or collection size vs old_obj."""
    violations: list[str] = []
    if isinstance(old_obj, dict) and isinstance(new_obj, dict):
        extra = sorted(set(new_obj) - set(old_obj))
        if extra:
            violations.append(f"{prefix or 'root'}: new key(s) added {extra[:5]}")
        for k, old_v in old_obj.items():
            key_path = f"{prefix}.{k}" if prefix else str(k)
            if k in new_obj:
                violations.extend(compare_baseline_objects(old_v, new_obj[k], key_path))
    elif isinstance(old_obj, list) and isinstance(new_obj, list):
        if len(new_obj) > len(old_obj):
            violations.append(f"{prefix or 'root'}: list grew {len(old_obj)} -> {len(new_obj)}")
    elif isinstance(old_obj, (int, float)) and isinstance(new_obj, (int, float)) and not isinstance(old_obj, bool):
        if new_obj > old_obj:
            violations.append(f"{prefix or 'root'}: numeric limit inflated {old_obj} -> {new_obj}")
    elif type(old_obj) is not type(new_obj):
        violations.append(f"{prefix or 'root'}: type changed {type(old_obj).__name__} -> {type(new_obj).__name__}")
    return violations


def _resolve_base_ref(repo_root: Path) -> str:
    for var in ("AI_DEVKIT_BASE_REF", "CI_MERGE_REQUEST_DIFF_BASE_SHA"):
        val = os.environ.get(var, "").strip()
        if val:
            rc, _ = _git(repo_root, "cat-file", "-e", f"{val}^{{commit}}")
            if rc == 0:
                return val
    return "HEAD"


def check(
    cfg: DevKitConfig,
    *,
    write_baseline: bool = False,
    base_ref: str | None = None,
    branch: str | None = None,
) -> tuple[bool, str]:
    del write_baseline
    failures: list[str] = []
    resolved_base = base_ref or _resolve_base_ref(cfg.repo_root)
    active_branch = branch
    if active_branch is None:
        active_branch = (
            os.environ.get("CI_MERGE_REQUEST_SOURCE_BRANCH_NAME")
            or os.environ.get("CI_COMMIT_BRANCH")
            or _git(cfg.repo_root, "rev-parse", "--abbrev-ref", "HEAD")[1].strip()
        )

    changed: set[str] = set()
    if resolved_base == "HEAD":
        rc, out = _git(cfg.repo_root, "diff", "--name-only", "HEAD")
        if rc == 0:
            changed.update(ln.strip() for ln in out.splitlines() if ln.strip())
    else:
        for diff_args in (["diff", "--name-only", f"{resolved_base}...HEAD"], ["diff", "--name-only"]):
            rc, out = _git(cfg.repo_root, *diff_args)
            if rc == 0:
                changed.update(ln.strip() for ln in out.splitlines() if ln.strip())

    baselines_prefix = cfg.baselines_dir.strip("/") + "/"
    allow_gate_edit = os.environ.get("AI_DEVKIT_ALLOW_AI_GATE_EDIT", "").strip() == "1"

    for rel in sorted(changed):
        fp = cfg.repo_root / rel
        if rel.startswith(baselines_prefix) and rel.endswith(".json"):
            rc_old, old_raw = _git(cfg.repo_root, "show", f"{resolved_base}:{rel}")
            if rc_old == 0 and fp.is_file():
                try:
                    old_obj = json.loads(old_raw)
                    new_obj = json.loads(fp.read_text(encoding="utf-8"))
                    for v in compare_baseline_objects(old_obj, new_obj):
                        failures.append(f"baseline inflation in {rel}: {v}")
                except Exception as exc:
                    failures.append(f"unreadable baseline {rel}: {exc}")
        elif active_branch.startswith("ai/") and not allow_gate_edit and rel.startswith("tools/gates/"):
            failures.append(f"unauthorized gate edit on ai/* branch: {rel}")

        if fp.is_file() and fp.suffix.lower() in (".py", ".ts", ".tsx", ".js", ".yml", ".yaml", ".sh"):
            if rel.endswith("anti_cheat.py"):
                continue
            txt = fp.read_text(encoding="utf-8", errors="ignore")
            for marker in FORBIDDEN_BYPASS_MARKERS:
                if marker in txt:
                    failures.append(f"forbidden gate-bypass marker {marker!r} in {rel}")

    if failures:
        return False, "; ".join(failures[:8])
    return True, "PASS: zero baseline inflation, gate tampering, or bypass markers"
