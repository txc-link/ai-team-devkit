"""Gate: Python module import-cycle (Tarjan SCC) shrink-only ratchet."""
from __future__ import annotations

import ast
import json
from pathlib import Path
import subprocess

from ..config import DevKitConfig

SKIP_DIRS = frozenset({".git", "node_modules", ".venv", "venv", "__pycache__", ".agent-state", "dist", "build", "tests"})


def _tarjan_scc(graph: dict[str, set[str]]) -> list[list[str]]:
    index = 0
    indices: dict[str, int] = {}
    lowlink: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    sccs: list[list[str]] = []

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


def collect_cycles(cfg: DevKitConfig) -> list[list[str]]:
    proc = subprocess.run(["git", "-C", str(cfg.repo_root), "ls-files", "*.py"], capture_output=True, text=True)
    if proc.returncode == 0 and proc.stdout.strip():
        files = [ln.strip().replace("\\", "/") for ln in proc.stdout.splitlines() if ln.strip()]
    else:
        files = [
            str(p.relative_to(cfg.repo_root)).replace("\\", "/")
            for p in cfg.repo_root.rglob("*.py")
            if not (SKIP_DIRS & set(p.relative_to(cfg.repo_root).parts))
        ]
    py_files = [f for f in files if not (SKIP_DIRS & set(Path(f).parts))]

    mod_map: dict[str, str] = {}
    for rel in py_files:
        p = Path(rel)
        mod = ".".join(p.with_suffix("").parts)
        if mod.endswith(".__init__"):
            mod = mod[: -len(".__init__")]
        mod_map[mod] = rel
        if p.stem != "__init__":
            mod_map.setdefault(p.stem, rel)

    graph: dict[str, set[str]] = {rel: set() for rel in py_files}
    for rel in py_files:
        fp = cfg.repo_root / rel
        if not fp.is_file():
            continue
        try:
            tree = ast.parse(fp.read_text(encoding="utf-8", errors="ignore"))
        except SyntaxError:
            continue
        pkg_parts = list(Path(rel).parent.parts)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    target = mod_map.get(alias.name)
                    if target and target != rel:
                        graph[rel].add(target)
            elif isinstance(node, ast.ImportFrom):
                if node.level > 0:
                    base = pkg_parts[: len(pkg_parts) - (node.level - 1)] if node.level <= len(pkg_parts) + 1 else []
                    mod_name = ".".join([*base, *(node.module.split(".") if node.module else [])])
                else:
                    mod_name = node.module or ""
                target = mod_map.get(mod_name)
                if target and target != rel:
                    graph[rel].add(target)
    return _tarjan_scc(graph)


def check(cfg: DevKitConfig, *, write_baseline: bool = False) -> tuple[bool, str]:
    bpath = cfg.repo_root / cfg.baselines_dir / "py-cycles-baseline.json"
    sccs = collect_cycles(cfg)
    max_scc = max((len(c) for c in sccs), default=0)
    total_cyclic = sum(len(c) for c in sccs)
    state = {"scc_count": len(sccs), "max_scc_size": max_scc, "total_cyclic_modules": total_cyclic, "sccs": sccs}
    if write_baseline:
        bpath.parent.mkdir(parents=True, exist_ok=True)
        bpath.write_text(json.dumps(state, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        return True, f"wrote baseline (scc_count={len(sccs)}, max_scc={max_scc})"

    base = json.loads(bpath.read_text(encoding="utf-8")) if bpath.is_file() else {"scc_count": 0, "max_scc_size": 0, "total_cyclic_modules": 0}
    failures: list[str] = []
    if len(sccs) > int(base.get("scc_count", 0)):
        failures.append(f"scc_count grew {base.get('scc_count', 0)} -> {len(sccs)}")
    if max_scc > int(base.get("max_scc_size", 0)):
        failures.append(f"max_scc_size grew {base.get('max_scc_size', 0)} -> {max_scc}")
    if total_cyclic > int(base.get("total_cyclic_modules", 0)):
        failures.append(f"total_cyclic_modules grew {base.get('total_cyclic_modules', 0)} -> {total_cyclic}")
    if failures:
        return False, "; ".join(failures)
    return True, f"PASS: scc_count={len(sccs)}, max_scc={max_scc}, cyclic_modules={total_cyclic}"
