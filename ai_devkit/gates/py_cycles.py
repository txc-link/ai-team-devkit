"""Gate: Python module import-cycle (Tarjan SCC) & optional reachability shrink-only ratchet."""
from __future__ import annotations

import ast
from collections import deque
import json
from pathlib import Path
import re
import subprocess
import sys

from ..config import DevKitConfig

SKIP_DIRS = frozenset({".git", "node_modules", ".venv", "venv", "__pycache__", ".agent-state", "dist", "build", "tests"})
DYNAMIC_PY_REF_RE = re.compile(r"['\"]([a-zA-Z0-9_]+)\.py['\"]")
IMPORTLIB_RE = re.compile(r"import_module\(\s*['\"]([a-zA-Z0-9_]+)['\"]")


def _tarjan_scc(graph: dict[str, set[str]]) -> list[list[str]]:
    index = 0
    indices: dict[str, int] = {}
    lowlink: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    sccs: list[list[str]] = []

    sys.setrecursionlimit(max(5000, len(graph) * 4))

    def _strongconnect(node: str) -> None:
        nonlocal index
        indices[node] = index
        lowlink[node] = index
        index += 1
        stack.append(node)
        on_stack.add(node)

        for nxt in sorted(graph.get(node, ())):
            if nxt not in graph:
                continue
            if nxt not in indices:
                _strongconnect(nxt)
                lowlink[node] = min(lowlink[node], lowlink[nxt])
            elif nxt in on_stack:
                lowlink[node] = min(lowlink[node], indices[nxt])

        if lowlink[node] == indices[node]:
            comp: list[str] = []
            while True:
                w = stack.pop()
                on_stack.remove(w)
                comp.append(w)
                if w == node:
                    break
            if len(comp) > 1:
                sccs.append(sorted(comp))

    for n in sorted(graph):
        if n not in indices:
            _strongconnect(n)
    return sorted(sccs, key=lambda c: (-len(c), c[0]))


def bfs_closure(graph: dict[str, set[str]], seeds: list[str] | tuple[str, ...]) -> set[str]:
    visited: set[str] = set()
    q: deque[str] = deque(s for s in seeds if s in graph)
    while q:
        cur = q.popleft()
        if cur in visited:
            continue
        visited.add(cur)
        for nxt in graph.get(cur, ()):
            if nxt not in visited:
                q.append(nxt)
    return visited


def _build_graphs(cfg: DevKitConfig) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    raw_roots = cfg.gate_option("py_cycles", "scan_roots", [])
    scan_roots = tuple(str(x).replace("\\", "/").strip("/") for x in raw_roots if str(x).strip("/")) if isinstance(raw_roots, (list, tuple)) else ()
    root_only = bool(cfg.gate_option("py_cycles", "root_only", False))
    exclude_test_files = bool(cfg.gate_option("py_cycles", "exclude_test_files", True))

    if root_only and scan_roots:
        py_map: dict[str, Path] = {}
        for rdir in scan_roots:
            base_dir = cfg.repo_root / rdir
            if not base_dir.is_dir():
                continue
            for p in sorted(base_dir.glob("*.py")):
                if exclude_test_files and p.name.startswith("test_"):
                    continue
                py_map[p.stem] = p
        static_graph: dict[str, set[str]] = {mod: set() for mod in py_map}
        dynamic_graph: dict[str, set[str]] = {mod: set() for mod in py_map}
        for mod, fp in py_map.items():
            text = fp.read_text(encoding="utf-8", errors="ignore")
            try:
                tree = ast.parse(text, filename=str(fp))
            except SyntaxError:
                continue
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        top = alias.name.split(".", 1)[0]
                        if top in py_map and top != mod:
                            static_graph[mod].add(top)
                elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                    top = node.module.split(".", 1)[0]
                    if top in py_map and top != mod:
                        static_graph[mod].add(top)
            for rx in (DYNAMIC_PY_REF_RE, IMPORTLIB_RE):
                for match in rx.finditer(text):
                    target = match.group(1)
                    if target in py_map and target != mod:
                        dynamic_graph[mod].add(target)
        return static_graph, dynamic_graph

    proc = subprocess.run(["git", "-C", str(cfg.repo_root), "ls-files", "*.py"], capture_output=True, text=True)
    if proc.returncode == 0 and proc.stdout.strip():
        files = [ln.strip().replace("\\", "/") for ln in proc.stdout.splitlines() if ln.strip()]
    else:
        files = [
            str(p.relative_to(cfg.repo_root)).replace("\\", "/")
            for p in cfg.repo_root.rglob("*.py")
            if not (SKIP_DIRS & set(p.relative_to(cfg.repo_root).parts))
        ]
    norm_roots = tuple(r + "/" for r in scan_roots)
    py_files = [
        f
        for f in files
        if not (SKIP_DIRS & set(Path(f).parts))
        and (not exclude_test_files or not Path(f).name.startswith("test_"))
        and (not norm_roots or any(f.startswith(pfx) for pfx in norm_roots))
    ]

    mod_map: dict[str, str] = {}
    stem_to_rel: dict[str, str] = {}
    for rel in py_files:
        p = Path(rel)
        mod = ".".join(p.with_suffix("").parts)
        if mod.endswith(".__init__"):
            mod = mod[: -len(".__init__")]
        mod_map[mod] = rel
        if p.stem != "__init__":
            mod_map.setdefault(p.stem, rel)
            stem_to_rel.setdefault(p.stem, rel)

    static_graph = {rel: set() for rel in py_files}
    dynamic_graph = {rel: set() for rel in py_files}
    for rel in py_files:
        fp = cfg.repo_root / rel
        if not fp.is_file():
            continue
        text = fp.read_text(encoding="utf-8", errors="ignore")
        try:
            tree = ast.parse(text, filename=str(fp))
        except SyntaxError:
            continue
        pkg_parts = list(Path(rel).parent.parts)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    target = mod_map.get(alias.name)
                    if target and target != rel:
                        static_graph[rel].add(target)
            elif isinstance(node, ast.ImportFrom):
                if node.level > 0:
                    base = pkg_parts[: len(pkg_parts) - (node.level - 1)] if node.level <= len(pkg_parts) + 1 else []
                    mod_name = ".".join([*base, *(node.module.split(".") if node.module else [])])
                else:
                    mod_name = node.module or ""
                target = mod_map.get(mod_name)
                if target and target != rel:
                    static_graph[rel].add(target)
        for rx in (DYNAMIC_PY_REF_RE, IMPORTLIB_RE):
            for match in rx.finditer(text):
                target = stem_to_rel.get(match.group(1))
                if target and target != rel:
                    dynamic_graph[rel].add(target)
    return static_graph, dynamic_graph


def collect_cycles(cfg: DevKitConfig) -> list[list[str]]:
    static_graph, _ = _build_graphs(cfg)
    return _tarjan_scc(static_graph)


def check(cfg: DevKitConfig, *, write_baseline: bool = False) -> tuple[bool, str]:
    bpath = cfg.repo_root / cfg.baselines_dir / "py-cycles-baseline.json"
    reach_path = cfg.repo_root / cfg.baselines_dir / "reachability-baseline.json"
    raw_entries = cfg.gate_option("py_cycles", "entrypoints", [])
    entrypoints = [str(e).strip() for e in raw_entries if str(e).strip()] if isinstance(raw_entries, (list, tuple)) else []
    check_scc_count = bool(cfg.gate_option("py_cycles", "check_scc_count", True))

    static_graph, dynamic_graph = _build_graphs(cfg)
    sccs = _tarjan_scc(static_graph)
    cyclic_modules = sorted({m for comp in sccs for m in comp})
    max_scc = max((len(c) for c in sccs), default=0)
    total_cyclic = len(cyclic_modules)

    existing: dict[str, object] = {}
    if bpath.is_file():
        loaded = json.loads(bpath.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            existing = loaded

    if write_baseline:
        bpath.parent.mkdir(parents=True, exist_ok=True)
        if "cyclic_module_count" in existing:
            state: dict[str, object] = {
                "total_non_test_root_modules": len(static_graph),
                "scc_count": len(sccs),
                "max_scc_size": max_scc,
                "cyclic_module_count": total_cyclic,
                "sccs": sccs,
            }
        else:
            state = {"scc_count": len(sccs), "max_scc_size": max_scc, "total_cyclic_modules": total_cyclic, "sccs": sccs}
        bpath.write_text(json.dumps(state, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        if entrypoints:
            combined = {m: static_graph[m] | dynamic_graph[m] for m in static_graph}
            static_reach = sorted(bfs_closure(static_graph, entrypoints))
            total_reach = sorted(bfs_closure(combined, entrypoints))
            unreachable = sorted(set(static_graph) - set(total_reach))
            reach_snapshot = {
                "entrypoints": [e for e in entrypoints if e in static_graph],
                "static_reachable_count": len(static_reach),
                "combined_reachable_count": len(total_reach),
                "unreachable_count": len(unreachable),
                "static_reachable": static_reach,
                "dynamic_only_reachable": sorted(set(total_reach) - set(static_reach)),
                "unreachable": unreachable,
            }
            reach_path.write_text(json.dumps(reach_snapshot, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        return True, f"wrote baseline (scc_count={len(sccs)}, max_scc={max_scc})"

    base_sccs = existing.get("sccs", []) if isinstance(existing.get("sccs"), list) else []
    base_scc_count = int(existing.get("scc_count", len(base_sccs)))
    base_max_scc = int(existing.get("max_scc_size", max((len(c) for c in base_sccs), default=0)))
    base_cyclic_count = int(existing.get("cyclic_module_count", existing.get("total_cyclic_modules", 0)))
    base_cyclic = {m for comp in base_sccs for m in comp}
    newly_cyclic = sorted(set(cyclic_modules) - base_cyclic)

    failures: list[str] = []
    allow_split_shrink = (
        base_scc_count > 0
        and total_cyclic < base_cyclic_count
        and max_scc <= base_max_scc
        and not newly_cyclic
    )
    if check_scc_count and len(sccs) > base_scc_count and not allow_split_shrink:
        failures.append(f"scc_count grew {base_scc_count} -> {len(sccs)}")
    if max_scc > base_max_scc:
        failures.append(f"max_scc_size grew {base_max_scc} -> {max_scc}")
    if total_cyclic > base_cyclic_count:
        failures.append(f"total_cyclic_modules grew {base_cyclic_count} -> {total_cyclic}")
    if newly_cyclic:
        failures.append(f"newly cyclic module(s) outside baseline: {newly_cyclic[:10]}")
    if failures:
        return False, "; ".join(failures)
    return True, f"PASS: scc_count={len(sccs)}, max_scc={max_scc}, cyclic_modules={total_cyclic}"
