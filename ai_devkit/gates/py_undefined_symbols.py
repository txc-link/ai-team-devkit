"""Gate: Python AST undefined symbol & star-import private-symbol omission ratchet."""
from __future__ import annotations

import ast
import builtins
import json
from pathlib import Path
import subprocess

from ..config import DevKitConfig

BUILTIN_NAMES = frozenset(dir(builtins)) | {"__file__", "__name__", "__package__", "__spec__", "__doc__", "__annotations__"}
SKIP_DIRS = frozenset({".git", "node_modules", ".venv", "venv", "__pycache__", ".agent-state", "dist", "build"})


def _collect_assigned(target: ast.AST, out: set[str]) -> None:
    if isinstance(target, ast.Name):
        out.add(target.id)
    elif isinstance(target, (ast.Tuple, ast.List)):
        for elt in target.elts:
            _collect_assigned(elt, out)
    elif isinstance(target, ast.Starred):
        _collect_assigned(target.value, out)


def _scope_defined_names(body: list[ast.stmt]) -> tuple[set[str], bool]:
    names: set[str] = set()
    has_star = False

    def _walk_stmts(stmts: list[ast.stmt]) -> None:
        nonlocal has_star
        for node in stmts:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                names.add(node.name)
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    names.add(alias.asname or alias.name.split(".")[0])
            elif isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    if alias.name == "*":
                        has_star = True
                    else:
                        names.add(alias.asname or alias.name)
            elif isinstance(node, ast.Assign):
                for t in node.targets:
                    _collect_assigned(t, names)
            elif isinstance(node, ast.AnnAssign) and node.target is not None:
                _collect_assigned(node.target, names)
            elif isinstance(node, ast.AugAssign):
                _collect_assigned(node.target, names)
            elif isinstance(node, (ast.For, ast.AsyncFor)):
                _collect_assigned(node.target, names)
                _walk_stmts(node.body)
                _walk_stmts(node.orelse)
            elif isinstance(node, (ast.With, ast.AsyncWith)):
                for item in node.items:
                    if item.optional_vars is not None:
                        _collect_assigned(item.optional_vars, names)
                _walk_stmts(node.body)
            elif isinstance(node, ast.If):
                for sub in ast.walk(node.test):
                    if isinstance(sub, ast.NamedExpr):
                        _collect_assigned(sub.target, names)
                _walk_stmts(node.body)
                _walk_stmts(node.orelse)
            elif isinstance(node, ast.While):
                for sub in ast.walk(node.test):
                    if isinstance(sub, ast.NamedExpr):
                        _collect_assigned(sub.target, names)
                _walk_stmts(node.body)
                _walk_stmts(node.orelse)
            elif isinstance(node, ast.Try):
                _walk_stmts(node.body)
                for h in node.handlers:
                    if h.name:
                        names.add(h.name)
                    _walk_stmts(h.body)
                _walk_stmts(node.orelse)
                _walk_stmts(node.finalbody)
            elif hasattr(ast, "Match") and isinstance(node, ast.Match):
                for case in node.cases:
                    for sub in ast.walk(case.pattern):
                        if getattr(sub, "name", None):
                            names.add(str(sub.name))
                    _walk_stmts(case.body)
            elif isinstance(node, (ast.Global, ast.Nonlocal)):
                names.update(node.names)

    _walk_stmts(body)
    return names, has_star


def check_source(source: str) -> list[tuple[int, str]]:
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        return [(int(exc.lineno or 1), f"SYNTAX_ERROR:{exc.msg}")]

    findings: list[tuple[int, str]] = []
    mod_names, mod_star = _scope_defined_names(tree.body)
    top_env = set(BUILTIN_NAMES) | mod_names

    def _check_expr(expr: ast.AST | None, env: set[str], allow_star: bool) -> None:
        if expr is None:
            return
        if isinstance(expr, ast.Name) and isinstance(expr.ctx, ast.Load):
            if expr.id not in env:
                if allow_star and not expr.id.startswith("_"):
                    return
                findings.append((getattr(expr, "lineno", 1), expr.id))
            return
        if isinstance(expr, ast.Lambda):
            args = {a.arg for a in (*expr.args.posonlyargs, *expr.args.args, *expr.args.kwonlyargs)}
            if expr.args.vararg:
                args.add(expr.args.vararg.arg)
            if expr.args.kwarg:
                args.add(expr.args.kwarg.arg)
            for d in (*expr.args.defaults, *(x for x in expr.args.kw_defaults if x is not None)):
                _check_expr(d, env, allow_star)
            _check_expr(expr.body, env | args, allow_star)
            return
        if isinstance(expr, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)):
            cur = set(env)
            for gen in expr.generators:
                _check_expr(gen.iter, cur, allow_star)
                _collect_assigned(gen.target, cur)
                for cond in gen.ifs:
                    _check_expr(cond, cur, allow_star)
            if isinstance(expr, ast.DictComp):
                _check_expr(expr.key, cur, allow_star)
                _check_expr(expr.value, cur, allow_star)
            else:
                _check_expr(expr.elt, cur, allow_star)
            return
        if isinstance(expr, ast.NamedExpr):
            _check_expr(expr.value, env, allow_star)
            return
        for child in ast.iter_child_nodes(expr):
            _check_expr(child, env, allow_star)

    def _visit_stmts(stmts: list[ast.stmt], env: set[str], allow_star: bool) -> None:
        for stmt in stmts:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for dec in stmt.decorator_list:
                    _check_expr(dec, env, allow_star)
                for d in (*stmt.args.defaults, *(x for x in stmt.args.kw_defaults if x is not None)):
                    _check_expr(d, env, allow_star)
                arg_names = {a.arg for a in (*stmt.args.posonlyargs, *stmt.args.args, *stmt.args.kwonlyargs)}
                if stmt.args.vararg:
                    arg_names.add(stmt.args.vararg.arg)
                if stmt.args.kwarg:
                    arg_names.add(stmt.args.kwarg.arg)
                local_defs, local_star = _scope_defined_names(stmt.body)
                _visit_stmts(stmt.body, env | arg_names | local_defs, allow_star or local_star)
            elif isinstance(stmt, ast.ClassDef):
                for dec in stmt.decorator_list:
                    _check_expr(dec, env, allow_star)
                for base in stmt.bases:
                    _check_expr(base, env, allow_star)
                cls_defs, cls_star = _scope_defined_names(stmt.body)
                _visit_stmts(stmt.body, env | cls_defs, allow_star or cls_star)
            elif isinstance(stmt, ast.AnnAssign):
                _check_expr(stmt.value, env, allow_star)
            elif isinstance(stmt, (ast.For, ast.AsyncFor)):
                _check_expr(stmt.iter, env, allow_star)
                _visit_stmts(stmt.body, env, allow_star)
                _visit_stmts(stmt.orelse, env, allow_star)
            elif isinstance(stmt, (ast.With, ast.AsyncWith)):
                for item in stmt.items:
                    _check_expr(item.context_expr, env, allow_star)
                _visit_stmts(stmt.body, env, allow_star)
            elif isinstance(stmt, ast.If):
                _check_expr(stmt.test, env, allow_star)
                _visit_stmts(stmt.body, env, allow_star)
                _visit_stmts(stmt.orelse, env, allow_star)
            elif isinstance(stmt, ast.While):
                _check_expr(stmt.test, env, allow_star)
                _visit_stmts(stmt.body, env, allow_star)
                _visit_stmts(stmt.orelse, env, allow_star)
            elif isinstance(stmt, ast.Try):
                _visit_stmts(stmt.body, env, allow_star)
                for h in stmt.handlers:
                    _check_expr(h.type, env, allow_star)
                    _visit_stmts(h.body, env, allow_star)
                _visit_stmts(stmt.orelse, env, allow_star)
                _visit_stmts(stmt.finalbody, env, allow_star)
            elif isinstance(stmt, (ast.Import, ast.ImportFrom, ast.Global, ast.Nonlocal, ast.Pass, ast.Break, ast.Continue)):
                continue
            else:
                for child in ast.iter_child_nodes(stmt):
                    _check_expr(child, env, allow_star)

    _visit_stmts(tree.body, top_env, mod_star)
    return sorted(set(findings))


def _tracked_py_files(repo_root: Path) -> list[str]:
    proc = subprocess.run(["git", "-C", str(repo_root), "ls-files", "*.py"], capture_output=True, text=True)
    if proc.returncode == 0 and proc.stdout.strip():
        files = [ln.strip().replace("\\", "/") for ln in proc.stdout.splitlines() if ln.strip()]
    else:
        files = [
            str(p.relative_to(repo_root)).replace("\\", "/")
            for p in repo_root.rglob("*.py")
            if not (SKIP_DIRS & set(p.relative_to(repo_root).parts))
        ]
    return sorted(f for f in files if not (SKIP_DIRS & set(Path(f).parts)))


def collect_undefined(cfg: DevKitConfig) -> dict[str, list[str]]:
    found: dict[str, list[str]] = {}
    for rel in _tracked_py_files(cfg.repo_root):
        fp = cfg.repo_root / rel
        if not fp.is_file():
            continue
        issues = check_source(fp.read_text(encoding="utf-8", errors="ignore"))
        if issues:
            found[rel] = sorted({sym for _, sym in issues})
    return dict(sorted(found.items()))


def check(cfg: DevKitConfig, *, write_baseline: bool = False) -> tuple[bool, str]:
    bpath = cfg.repo_root / cfg.baselines_dir / "py-undefined-symbols-baseline.json"
    current = collect_undefined(cfg)
    if write_baseline:
        bpath.parent.mkdir(parents=True, exist_ok=True)
        bpath.write_text(json.dumps({"files": current}, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        return True, f"wrote baseline ({len(current)} file(s))"

    base_files: dict[str, list[str]] = {}
    if bpath.is_file():
        loaded = json.loads(bpath.read_text(encoding="utf-8"))
        base_files = loaded.get("files", {}) if isinstance(loaded, dict) else {}

    violations: list[str] = []
    for rel, syms in current.items():
        allowed = set(base_files.get(rel, []))
        extra = sorted(set(syms) - allowed)
        if extra:
            violations.append(f"{rel}: undefined symbol(s) {extra[:5]}")
    if violations:
        return False, "; ".join(violations[:10])
    return True, f"PASS: 0 new undefined Python symbols ({len(current)} grandfathered file(s))"
