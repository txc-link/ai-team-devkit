"""Gate: Python AST undefined symbol & star-import private-leak ratchet (stdlib AST)."""
from __future__ import annotations

import ast
import builtins
import json
from pathlib import Path
import subprocess

from ..config import DevKitConfig

BUILTIN_NAMES = frozenset(dir(builtins)) | {
    "__name__",
    "__file__",
    "__doc__",
    "__package__",
    "__spec__",
    "__loader__",
    "__cached__",
    "__annotations__",
    "__builtins__",
    "__path__",
    "__all__",
    "__debug__",
    "__class__",
    "__qualname__",
    "__module__",
    "WindowsError",
}
SKIP_DIRS = frozenset({".git", "node_modules", ".venv", "venv", "__pycache__", ".agent-state", "dist", "build"})

_EXPORT_CACHE: dict[tuple[Path, int, int], set[str]] = {}


def _extract_target_names(node: ast.AST, out: set[str]) -> None:
    if isinstance(node, ast.Name):
        out.add(node.id)
    elif isinstance(node, (ast.Tuple, ast.List)):
        for elt in node.elts:
            _extract_target_names(elt, out)
    elif isinstance(node, ast.Starred):
        _extract_target_names(node.value, out)


def _extract_pattern_names(pattern: ast.AST, out: set[str]) -> None:
    if isinstance(pattern, ast.MatchAs):
        if pattern.name:
            out.add(pattern.name)
        if pattern.pattern is not None:
            _extract_pattern_names(pattern.pattern, out)
    elif isinstance(pattern, ast.MatchStar):
        if pattern.name:
            out.add(pattern.name)
    elif isinstance(pattern, ast.MatchMapping):
        if pattern.rest:
            out.add(pattern.rest)
        for p in pattern.patterns:
            _extract_pattern_names(p, out)
    elif isinstance(pattern, (ast.MatchSequence, ast.MatchOr)):
        for p in pattern.patterns:
            _extract_pattern_names(p, out)
    elif isinstance(pattern, ast.MatchClass):
        for p in pattern.patterns:
            _extract_pattern_names(p, out)
        for p in pattern.kwd_patterns:
            _extract_pattern_names(p, out)


def _collect_walrus_bindings(node: ast.AST, out: set[str]) -> None:
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
        return
    if isinstance(node, ast.NamedExpr) and isinstance(node.target, ast.Name):
        out.add(node.target.id)
    for child in ast.iter_child_nodes(node):
        _collect_walrus_bindings(child, out)


def _collect_block_bindings(
    stmts: list[ast.stmt],
    out: set[str],
    globals_decl: set[str] | None = None,
) -> tuple[bool, list[ast.ImportFrom]]:
    """Collect names bound in the current lexical scope (not descending into def/class/lambda)."""
    has_star = False
    star_imports: list[ast.ImportFrom] = []

    def _walk(block: list[ast.stmt]) -> None:
        nonlocal has_star
        for stmt in block:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                out.add(stmt.name)
                continue
            if isinstance(stmt, ast.Import):
                for alias in stmt.names:
                    out.add(alias.asname or alias.name.split(".", 1)[0])
                continue
            if isinstance(stmt, ast.ImportFrom):
                for alias in stmt.names:
                    if alias.name == "*":
                        has_star = True
                        star_imports.append(stmt)
                    else:
                        out.add(alias.asname or alias.name)
                continue
            if isinstance(stmt, ast.Global):
                if globals_decl is not None:
                    globals_decl.update(stmt.names)
                continue
            if isinstance(stmt, ast.Nonlocal):
                continue
            if isinstance(stmt, ast.Assign):
                for t in stmt.targets:
                    _extract_target_names(t, out)
            elif isinstance(stmt, ast.AnnAssign):
                _extract_target_names(stmt.target, out)
            elif isinstance(stmt, ast.AugAssign):
                _extract_target_names(stmt.target, out)
            elif isinstance(stmt, (ast.For, ast.AsyncFor)):
                _collect_walrus_bindings(stmt.iter, out)
                _extract_target_names(stmt.target, out)
                _walk(stmt.body)
                _walk(stmt.orelse)
                continue
            elif isinstance(stmt, (ast.With, ast.AsyncWith)):
                for item in stmt.items:
                    _collect_walrus_bindings(item.context_expr, out)
                    if item.optional_vars is not None:
                        _extract_target_names(item.optional_vars, out)
                _walk(stmt.body)
                continue
            elif isinstance(stmt, ast.Try) or (hasattr(ast, "TryStar") and isinstance(stmt, ast.TryStar)):
                _walk(stmt.body)
                for h in stmt.handlers:
                    if h.name:
                        out.add(h.name)
                    _walk(h.body)
                _walk(stmt.orelse)
                _walk(stmt.finalbody)
                continue
            elif isinstance(stmt, (ast.If, ast.While)):
                _collect_walrus_bindings(stmt.test, out)
                _walk(stmt.body)
                _walk(stmt.orelse)
                continue
            elif hasattr(ast, "Match") and isinstance(stmt, ast.Match):
                _collect_walrus_bindings(stmt.subject, out)
                for case in stmt.cases:
                    _extract_pattern_names(case.pattern, out)
                    if case.guard is not None:
                        _collect_walrus_bindings(case.guard, out)
                    _walk(case.body)
                continue
            elif hasattr(ast, "TypeAlias") and isinstance(stmt, ast.TypeAlias):
                if isinstance(stmt.name, ast.Name):
                    out.add(stmt.name.id)
                continue
            _collect_walrus_bindings(stmt, out)

    _walk(stmts)
    return has_star, star_imports


def _resolve_local_module(
    importer: Path,
    module: str | None,
    level: int,
    search_roots: tuple[Path, ...],
) -> Path | None:
    if level > 0:
        base = importer.parent
        for _ in range(level - 1):
            base = base.parent
        parts = module.split(".") if module else []
        cand = base.joinpath(*parts)
        if cand.with_suffix(".py").is_file():
            return cand.with_suffix(".py")
        if (cand / "__init__.py").is_file():
            return cand / "__init__.py"
        return None
    if not module:
        return None
    parts = module.split(".")
    for root in (importer.parent, *search_roots):
        cand = root.joinpath(*parts)
        if cand.with_suffix(".py").is_file():
            return cand.with_suffix(".py")
        if (cand / "__init__.py").is_file():
            return cand / "__init__.py"
    return None


def _public_exports(path: Path) -> set[str]:
    try:
        st = path.stat()
        key = (path.resolve(), st.st_mtime_ns, st.st_size)
    except OSError:
        return set()
    if key in _EXPORT_CACHE:
        return _EXPORT_CACHE[key]
    try:
        tree = ast.parse(path.read_text(encoding="utf-8", errors="ignore"), filename=str(path))
    except SyntaxError:
        _EXPORT_CACHE[key] = set()
        return set()
    explicit_all: set[str] | None = None
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign):
            for t in stmt.targets:
                if isinstance(t, ast.Name) and t.id == "__all__" and isinstance(stmt.value, (ast.List, ast.Tuple, ast.Set)):
                    explicit_all = {
                        e.value for e in stmt.value.elts if isinstance(e, ast.Constant) and isinstance(e.value, str)
                    }
    if explicit_all is not None:
        _EXPORT_CACHE[key] = explicit_all
        return explicit_all
    bound: set[str] = set()
    _collect_block_bindings(tree.body, bound)
    public = {name for name in bound if not name.startswith("_")}
    _EXPORT_CACHE[key] = public
    return public


def _has_future_annotations(tree: ast.Module) -> bool:
    for stmt in tree.body:
        if isinstance(stmt, ast.ImportFrom) and stmt.module == "__future__":
            if any(a.name == "annotations" for a in stmt.names):
                return True
    return False


def _type_param_names(node: ast.AST) -> set[str]:
    params = getattr(node, "type_params", None) or []
    return {p.name for p in params if hasattr(p, "name") and isinstance(p.name, str)}


def _is_type_checking_guard(test: ast.expr) -> bool:
    if isinstance(test, ast.Name) and test.id == "TYPE_CHECKING":
        return True
    if isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING":
        return True
    return False


def _arg_names(args: ast.arguments) -> set[str]:
    names = {a.arg for a in (*args.posonlyargs, *args.args, *args.kwonlyargs)}
    if args.vararg:
        names.add(args.vararg.arg)
    if args.kwarg:
        names.add(args.kwarg.arg)
    return names


def check_source(
    source: str,
    path: Path | None = None,
    *,
    search_roots: tuple[Path, ...] = (),
) -> list[tuple[int, str]]:
    """Return sorted list of (lineno, symbol_name) for undefined names in source."""
    filename = str(path) if path is not None else "<string>"
    try:
        tree = ast.parse(source, filename=filename)
    except SyntaxError as exc:
        return [(int(exc.lineno or 1), f"SYNTAX_ERROR:{exc.msg}")]

    deferred_ann = _has_future_annotations(tree)
    module_bindings: set[str] = set()
    _, mod_stars = _collect_block_bindings(tree.body, module_bindings)

    unresolved_star = False
    for star_stmt in mod_stars:
        target = _resolve_local_module(path, star_stmt.module, star_stmt.level, search_roots) if path is not None else None
        if target is not None:
            module_bindings.update(_public_exports(target))
        else:
            unresolved_star = True

    findings: set[tuple[int, str]] = set()

    def _check_expr(expr: ast.AST | None, visible: set[str], allow_star: bool, *, is_annotation: bool = False) -> None:
        if expr is None or (is_annotation and deferred_ann):
            return
        if isinstance(expr, ast.Name) and isinstance(expr.ctx, ast.Load):
            if expr.id not in visible and expr.id not in BUILTIN_NAMES:
                if allow_star and not expr.id.startswith("_"):
                    return
                findings.add((getattr(expr, "lineno", 1), expr.id))
            return
        if isinstance(expr, ast.Lambda):
            for d in (*expr.args.defaults, *(x for x in expr.args.kw_defaults if x is not None)):
                _check_expr(d, visible, allow_star)
            _check_expr(expr.body, visible | _arg_names(expr.args), allow_star)
            return
        if isinstance(expr, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)):
            comp_vis = set(visible)
            for i, gen in enumerate(expr.generators):
                _check_expr(gen.iter, visible if i == 0 else comp_vis, allow_star)
                _extract_target_names(gen.target, comp_vis)
                for cond in gen.ifs:
                    _check_expr(cond, comp_vis, allow_star)
            if isinstance(expr, ast.DictComp):
                _check_expr(expr.key, comp_vis, allow_star)
                _check_expr(expr.value, comp_vis, allow_star)
            else:
                _check_expr(expr.elt, comp_vis, allow_star)
            return
        if isinstance(expr, ast.NamedExpr):
            _check_expr(expr.value, visible, allow_star)
            return
        for child in ast.iter_child_nodes(expr):
            _check_expr(child, visible, allow_star, is_annotation=is_annotation)

    def _check_stmts(stmts: list[ast.stmt], visible: set[str], enclosing_for_methods: set[str], allow_star: bool) -> None:
        for stmt in stmts:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for dec in stmt.decorator_list:
                    _check_expr(dec, visible, allow_star)
                tparams = _type_param_names(stmt)
                for d in (*stmt.args.defaults, *(x for x in stmt.args.kw_defaults if x is not None)):
                    _check_expr(d, visible, allow_star)
                if not deferred_ann:
                    for a in (*stmt.args.posonlyargs, *stmt.args.args, *stmt.args.kwonlyargs):
                        _check_expr(a.annotation, visible | tparams, allow_star, is_annotation=True)
                    if stmt.args.vararg:
                        _check_expr(stmt.args.vararg.annotation, visible | tparams, allow_star, is_annotation=True)
                    if stmt.args.kwarg:
                        _check_expr(stmt.args.kwarg.annotation, visible | tparams, allow_star, is_annotation=True)
                    _check_expr(stmt.returns, visible | tparams, allow_star, is_annotation=True)
                local_bindings: set[str] = _arg_names(stmt.args) | tparams
                global_decls: set[str] = set()
                _, local_stars = _collect_block_bindings(stmt.body, local_bindings, global_decls)
                local_unresolved = False
                for st in local_stars:
                    target = _resolve_local_module(path, st.module, st.level, search_roots) if path is not None else None
                    if target is not None:
                        local_bindings.update(_public_exports(target))
                    else:
                        local_unresolved = True
                fn_vis = enclosing_for_methods | local_bindings | global_decls
                _check_stmts(stmt.body, fn_vis, fn_vis, allow_star or local_unresolved)
                continue

            if isinstance(stmt, ast.ClassDef):
                for dec in stmt.decorator_list:
                    _check_expr(dec, visible, allow_star)
                tparams = _type_param_names(stmt)
                for base in stmt.bases:
                    _check_expr(base, visible | tparams, allow_star)
                for kw in stmt.keywords:
                    _check_expr(kw.value, visible | tparams, allow_star)
                cls_bindings: set[str] = set()
                cls_has_star, _ = _collect_block_bindings(stmt.body, cls_bindings)
                _check_stmts(stmt.body, visible | tparams | cls_bindings, enclosing_for_methods | tparams, allow_star or cls_has_star)
                continue

            if isinstance(stmt, ast.If):
                _check_expr(stmt.test, visible, allow_star)
                if not _is_type_checking_guard(stmt.test):
                    _check_stmts(stmt.body, visible, enclosing_for_methods, allow_star)
                _check_stmts(stmt.orelse, visible, enclosing_for_methods, allow_star)
                continue

            if isinstance(stmt, (ast.For, ast.AsyncFor)):
                _check_expr(stmt.iter, visible, allow_star)
                _check_stmts(stmt.body, visible, enclosing_for_methods, allow_star)
                _check_stmts(stmt.orelse, visible, enclosing_for_methods, allow_star)
                continue

            if isinstance(stmt, ast.While):
                _check_expr(stmt.test, visible, allow_star)
                _check_stmts(stmt.body, visible, enclosing_for_methods, allow_star)
                _check_stmts(stmt.orelse, visible, enclosing_for_methods, allow_star)
                continue

            if isinstance(stmt, (ast.With, ast.AsyncWith)):
                for item in stmt.items:
                    _check_expr(item.context_expr, visible, allow_star)
                _check_stmts(stmt.body, visible, enclosing_for_methods, allow_star)
                continue

            if isinstance(stmt, ast.Try) or (hasattr(ast, "TryStar") and isinstance(stmt, ast.TryStar)):
                _check_stmts(stmt.body, visible, enclosing_for_methods, allow_star)
                for h in stmt.handlers:
                    _check_expr(h.type, visible, allow_star)
                    _check_stmts(h.body, visible, enclosing_for_methods, allow_star)
                _check_stmts(stmt.orelse, visible, enclosing_for_methods, allow_star)
                _check_stmts(stmt.finalbody, visible, enclosing_for_methods, allow_star)
                continue

            if hasattr(ast, "Match") and isinstance(stmt, ast.Match):
                _check_expr(stmt.subject, visible, allow_star)
                for case in stmt.cases:
                    pat_names: set[str] = set()
                    _extract_pattern_names(case.pattern, pat_names)
                    _check_expr(case.guard, visible | pat_names, allow_star)
                    _check_stmts(case.body, visible | pat_names, enclosing_for_methods, allow_star)
                continue

            if isinstance(stmt, ast.AnnAssign):
                _check_expr(stmt.annotation, visible, allow_star, is_annotation=True)
                _check_expr(stmt.value, visible, allow_star)
                continue

            if isinstance(stmt, (ast.Import, ast.ImportFrom, ast.Global, ast.Nonlocal, ast.Pass, ast.Break, ast.Continue)):
                continue

            for child in ast.iter_child_nodes(stmt):
                _check_expr(child, visible, allow_star)

    _check_stmts(tree.body, module_bindings, module_bindings, unresolved_star)
    return sorted(findings)


def check_files(
    paths: list[Path],
    *,
    search_roots: tuple[Path, ...] = (),
) -> dict[str, list[tuple[int, str]]]:
    results: dict[str, list[tuple[int, str]]] = {}
    for p in paths:
        rp = p.resolve()
        if not rp.is_file():
            continue
        found = check_source(rp.read_text(encoding="utf-8", errors="ignore"), rp, search_roots=search_roots)
        if found:
            results[str(rp)] = found
    return results


def _tracked_py_files(cfg: DevKitConfig) -> tuple[list[str], tuple[Path, ...]]:
    raw_scan = cfg.gate_option("py_undefined_symbols", "scan_prefixes", [])
    scan_prefixes = tuple(str(x).replace("\\", "/").strip("/") + "/" for x in raw_scan if str(x).strip("/")) if isinstance(raw_scan, (list, tuple)) else ()

    raw_skip = cfg.gate_option("py_undefined_symbols", "skip_parts", None)
    skip_parts = set(SKIP_DIRS) | ({str(x).strip() for x in raw_skip if str(x).strip()} if isinstance(raw_skip, (list, tuple)) else set())

    raw_roots = cfg.gate_option("py_undefined_symbols", "search_roots", [])
    search_roots = (
        tuple(cfg.repo_root / str(x).strip() for x in raw_roots if str(x).strip())
        if isinstance(raw_roots, (list, tuple)) and raw_roots
        else (cfg.repo_root,)
    )

    proc = subprocess.run(["git", "-C", str(cfg.repo_root), "ls-files", "*.py"], capture_output=True, text=True)
    if proc.returncode == 0 and proc.stdout.strip():
        files = [ln.strip().replace("\\", "/") for ln in proc.stdout.splitlines() if ln.strip()]
    else:
        files = [
            str(p.relative_to(cfg.repo_root)).replace("\\", "/")
            for p in cfg.repo_root.rglob("*.py")
            if not (skip_parts & set(p.relative_to(cfg.repo_root).parts))
        ]
    filtered = [
        f
        for f in files
        if not (skip_parts & set(Path(f).parts)) and (not scan_prefixes or any(f.startswith(pfx) for pfx in scan_prefixes))
    ]
    return sorted(set(filtered)), search_roots


def collect_undefined(cfg: DevKitConfig) -> dict[str, list[str]]:
    files, search_roots = _tracked_py_files(cfg)
    found: dict[str, list[str]] = {}
    for rel in files:
        fp = cfg.repo_root / rel
        if not fp.is_file():
            continue
        issues = check_source(fp.read_text(encoding="utf-8", errors="ignore"), fp, search_roots=search_roots)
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
