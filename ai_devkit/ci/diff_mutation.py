"""Lightweight diff-scoped AST mutation checker (stdlib-only, <=12 mutants, <=120s)."""
from __future__ import annotations

import ast
import copy
from dataclasses import dataclass
import os
from pathlib import Path
import re
import subprocess
import time
from typing import Any, Mapping, Sequence

HARD_MAX_MUTANTS = 12
HARD_MAX_TIMEOUT_SECONDS = 120.0
_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")
_SKIP_PARTS = frozenset({"tests", "__pycache__", ".git"})


@dataclass(frozen=True)
class MutantSpec:
    mutant_id: str
    rel_path: str
    func_name: str
    lineno: int
    operator: str
    after_src: str


@dataclass(frozen=True)
class MutantOutcome:
    mutant_id: str
    rel_path: str
    func_name: str
    lineno: int
    operator: str
    status: str
    duration_s: float


@dataclass(frozen=True)
class DiffMutationReport:
    ok: bool
    total_mutants: int
    killed: int
    survived: int
    timed_out: int
    kill_rate_pct: float
    min_kill_rate_pct: float
    max_mutants: int
    timeout_seconds: float
    budget_exhausted: bool
    outcomes: tuple[MutantOutcome, ...]
    repair_hint: str = ""


def _is_eligible_py(rel_path: str) -> bool:
    raw = rel_path.strip().replace("\\", "/")
    if not raw or raw.startswith("/") or re.match(r"^[A-Za-z]:", raw):
        return False
    norm = re.sub(r"^(?:\./)+", "", raw)
    if not norm.endswith(".py"):
        return False
    parts = norm.split("/")
    if ".." in parts or any(p in _SKIP_PARTS for p in parts):
        return False
    return not parts[-1].startswith("test_")


def parse_diff_changed_lines(diff_text: str) -> dict[str, set[int]]:
    """Extract added/modified line numbers per eligible non-test Python file."""
    changed: dict[str, set[int]] = {}
    cur_file = ""
    for raw in str(diff_text or "").splitlines():
        if raw.startswith("+++ "):
            target = raw[4:].strip()
            if target == "/dev/null":
                cur_file = ""
                continue
            rel = target[2:] if target.startswith("b/") else target
            cur_file = rel if _is_eligible_py(rel) else ""
            continue
        if not cur_file:
            continue
        match = _HUNK_RE.match(raw)
        if not match:
            continue
        start = int(match.group(1))
        count = 1 if match.group(2) is None else int(match.group(2))
        if count > 0:
            changed.setdefault(cur_file, set()).update(range(start, start + count))
    return changed


def _func_overlaps(fn: ast.FunctionDef | ast.AsyncFunctionDef, lines: set[int]) -> bool:
    end = getattr(fn, "end_lineno", fn.lineno) or fn.lineno
    return any(fn.lineno <= ln <= end for ln in lines)


def _collect_sites(tree: ast.Module, lines: set[int]) -> list[tuple[tuple[Any, ...], str, int, str]]:
    """Collect deterministic mutation descriptors inside functions overlapping `lines`."""
    sites: list[tuple[tuple[Any, ...], str, int, str]] = []

    def _walk_node(node: ast.AST, func_name: str, path: tuple[Any, ...]) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if not _func_overlaps(node, lines):
                return
            next_func = node.name
        else:
            next_func = func_name

        if next_func:
            if isinstance(node, ast.Compare):
                for idx, op in enumerate(node.ops):
                    if isinstance(op, (ast.Eq, ast.NotEq)):
                        sites.append(((*path, ("cmp", idx)), next_func, getattr(node, "lineno", 1), "eq_neq"))
            elif isinstance(node, ast.BoolOp) and isinstance(node.op, (ast.And, ast.Or)):
                sites.append(((*path, ("boolop", 0)), next_func, getattr(node, "lineno", 1), "and_or"))
            elif isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Sub)):
                sites.append(((*path, ("binop", 0)), next_func, getattr(node, "lineno", 1), "add_sub"))
            elif isinstance(node, ast.Constant) and isinstance(node.value, bool):
                sites.append(((*path, ("bool", 0)), next_func, getattr(node, "lineno", 1), "bool_flip"))
            elif isinstance(node, (ast.Return, ast.Raise)):
                sites.append(((*path, ("stmt", 0)), next_func, getattr(node, "lineno", 1), "drop_return_or_raise"))

        for field_name, value in ast.iter_fields(node):
            if isinstance(value, list):
                for idx, item in enumerate(value):
                    if isinstance(item, ast.AST):
                        _walk_node(item, next_func, (*path, (field_name, idx)))
            elif isinstance(value, ast.AST):
                _walk_node(value, next_func, (*path, (field_name, None)))

    _walk_node(tree, "", ())
    return sites


def _apply_site(tree: ast.Module, full_path: tuple[Any, ...]) -> ast.Module:
    cloned = copy.deepcopy(tree)
    steps, action = full_path[:-1], full_path[-1]
    kind, arg = action
    if kind == "stmt":
        parent: Any = cloned
        for field_name, idx in steps[:-1]:
            child = getattr(parent, field_name)
            parent = child[idx] if idx is not None else child
        last_field, last_idx = steps[-1]
        container = getattr(parent, last_field)
        if isinstance(container, list) and last_idx is not None:
            container[last_idx] = ast.copy_location(ast.Pass(), container[last_idx])
        else:
            setattr(parent, last_field, ast.copy_location(ast.Pass(), container))
        return cloned

    node: Any = cloned
    for field_name, idx in steps:
        child = getattr(node, field_name)
        node = child[idx] if idx is not None else child
    if kind == "cmp":
        node.ops[arg] = ast.NotEq() if isinstance(node.ops[arg], ast.Eq) else ast.Eq()
    elif kind == "boolop":
        node.op = ast.Or() if isinstance(node.op, ast.And) else ast.And()
    elif kind == "binop":
        node.op = ast.Sub() if isinstance(node.op, ast.Add) else ast.Add()
    elif kind == "bool":
        node.value = not bool(node.value)
    return cloned


def discover_diff_mutants(
    repo_root: Path,
    changed_lines: Mapping[str, set[int]],
    *,
    max_mutants: int = HARD_MAX_MUTANTS,
) -> list[MutantSpec]:
    """Generate up to `min(12, max_mutants)` single-site AST mutants for changed functions."""
    cap = max(1, min(HARD_MAX_MUTANTS, int(max_mutants)))
    root_res = repo_root.resolve()
    mutants: list[MutantSpec] = []
    for rel_path in sorted(changed_lines):
        if len(mutants) >= cap:
            break
        lines = changed_lines[rel_path]
        target = repo_root / rel_path
        if not lines or not _is_eligible_py(rel_path) or not target.is_file():
            continue
        if not target.resolve().is_relative_to(root_res):
            continue
        try:
            tree = ast.parse(target.read_text(encoding="utf-8"), filename=rel_path)
        except (OSError, SyntaxError):
            continue
        for site_path, func_name, lineno, operator in _collect_sites(tree, lines):
            if len(mutants) >= cap:
                break
            try:
                mutated_tree = ast.fix_missing_locations(_apply_site(tree, site_path))
                after_src = ast.unparse(mutated_tree) + "\n"
                compile(after_src, f"<mutant:{rel_path}>", "exec")
            except Exception:
                continue
            mid = f"{rel_path}:{lineno}:{operator}:{len(mutants) + 1}"
            mutants.append(MutantSpec(mid, rel_path, func_name, lineno, operator, after_src))
    return mutants


def format_agent_repair(report: DiffMutationReport, *, reason: str = "") -> str:
    """Emit structured [AGENT_REPAIR] block when kill rate falls below threshold or baseline fails."""
    if report.ok:
        return ""
    lines = ["[AGENT_REPAIR]", "rule_id: diff_mutation"]
    if reason:
        lines.append(f"why: {reason}")
    else:
        lines.append(
            f"why: mutant kill rate {report.kill_rate_pct}% < {report.min_kill_rate_pct}% "
            f"(killed={report.killed}, survived={report.survived}, timed_out={report.timed_out})"
        )
    for out in report.outcomes:
        if out.status in ("survived", "timeout"):
            lines.append(f"- {out.rel_path}:{out.lineno} ({out.func_name}, {out.operator}) [{out.status}]")
    lines.append("exact_fix_pattern: Strengthen unit test assertions to fail on the surviving mutation(s) above.")
    lines.append("reverify_cmd: python3 -m unittest discover -s tests -q")
    return "\n".join(lines)


def _clear_pyc(target: Path) -> None:
    cache_dir = target.parent / "__pycache__"
    if cache_dir.is_dir():
        for pyc in cache_dir.glob(f"{target.stem}.*.pyc"):
            pyc.unlink(missing_ok=True)


def _run_cmd(cmd: Sequence[str], cwd: Path, timeout_s: float) -> tuple[str, float]:
    t0 = time.monotonic()
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    try:
        proc = subprocess.run(cmd, cwd=str(cwd), env=env, timeout=max(0.05, timeout_s), capture_output=True, text=True)
        return ("killed" if proc.returncode != 0 else "survived"), round(time.monotonic() - t0, 3)
    except subprocess.TimeoutExpired:
        return "timeout", round(time.monotonic() - t0, 3)


def run_diff_mutation_check(
    repo_root: Path,
    mutants: Sequence[MutantSpec],
    test_cmd: Sequence[str],
    *,
    min_kill_rate_pct: float = 60.0,
    total_timeout_seconds: float = HARD_MAX_TIMEOUT_SECONDS,
    per_mutant_timeout_seconds: float = 20.0,
) -> DiffMutationReport:
    """Execute budgeted diff mutation checks, always restoring original file bytes."""
    budget = min(HARD_MAX_TIMEOUT_SECONDS, max(1.0, float(total_timeout_seconds)))
    if not mutants:
        return DiffMutationReport(True, 0, 0, 0, 0, 100.0, float(min_kill_rate_pct), HARD_MAX_MUTANTS, budget, False, ())

    started = time.monotonic()
    base_status, _ = _run_cmd(test_cmd, repo_root, min(per_mutant_timeout_seconds, budget))
    if base_status != "survived":
        empty = DiffMutationReport(False, len(mutants), 0, 0, int(base_status == "timeout"), 0.0, float(min_kill_rate_pct), HARD_MAX_MUTANTS, budget, False, ())
        return DiffMutationReport(**{**empty.__dict__, "repair_hint": format_agent_repair(empty, reason=f"baseline test command failed ({base_status})")})

    outcomes: list[MutantOutcome] = []
    budget_exhausted = False
    for m in mutants:
        remaining = budget - (time.monotonic() - started)
        if remaining <= 0:
            budget_exhausted = True
            break
        target = repo_root / m.rel_path
        orig_bytes = target.read_bytes()
        try:
            _clear_pyc(target)
            target.write_text(m.after_src, encoding="utf-8")
            status, elapsed = _run_cmd(test_cmd, repo_root, min(float(per_mutant_timeout_seconds), remaining))
        finally:
            target.write_bytes(orig_bytes)
            _clear_pyc(target)
        outcomes.append(MutantOutcome(m.mutant_id, m.rel_path, m.func_name, m.lineno, m.operator, status, elapsed))

    killed = sum(1 for o in outcomes if o.status == "killed")
    survived = sum(1 for o in outcomes if o.status == "survived")
    timed_out = sum(1 for o in outcomes if o.status == "timeout")
    evaluated = killed + survived
    if evaluated > 0:
        kill_rate = round(killed * 100.0 / evaluated, 1)
    else:
        kill_rate = 0.0 if (timed_out > 0 or budget_exhausted) else 100.0
    ok = kill_rate >= float(min_kill_rate_pct)
    report = DiffMutationReport(ok, len(mutants), killed, survived, timed_out, kill_rate, float(min_kill_rate_pct), HARD_MAX_MUTANTS, budget, budget_exhausted, tuple(outcomes))
    return report if ok else DiffMutationReport(**{**report.__dict__, "repair_hint": format_agent_repair(report)})
