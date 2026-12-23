"""Read-only multi-stack dependency version drift & unpinned audit (stdlib-only)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import tomllib
from typing import Any, Mapping

_MAX_MANIFEST_BYTES = 1_048_576
_SKIP_DIRS = frozenset({".git", "node_modules", ".venv", "venv", "target", "vendor", "dist", "build", "__pycache__", ".tox", ".mypy_cache", ".pytest_cache", ".next", ".nuxt", ".turbo", ".agent-state", ".eggs"})
_MANIFEST_MAP = {"package.json": "node", "pyproject.toml": "python", "go.mod": "go", "Cargo.toml": "rust"}
_EXACT_NODE_RE = re.compile(r"^(?:=\s*)?v?\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?$")
_EXACT_GO_RE = re.compile(r"^v\d+\.\d+\.\d+(?:[-+][0-9A-Za-z._-]+)?$")
_EXACT_RUST_RE = re.compile(r"^=\s*\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?$")
_EXACT_PY_RE = re.compile(r"^(?:===|==)\s*[^*,\s]+$|^=?\s*v?\d+\.\d+(?:\.\d+)*(?:[A-Za-z0-9._+-]*)$")
_HEX40_RE = re.compile(r"(?:^|#|@)[0-9a-fA-F]{40}$")
_PEP503_RE = re.compile(r"[-_.]+")
_PEP508_RE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)\s*(?:\[[^\]]*\])?\s*(.*)$")
_MAJOR_RE = re.compile(r"(\d+)\.")
_URL_SCHEME_RE = re.compile(r"^(?:https?|git\+|git|ssh|github|gitlab|bitbucket):", re.I)


def _norm_py(name: str) -> str:
    return _PEP503_RE.sub("-", name.strip()).lower()


def _entry(eco: str, manifest: str, section: str, pkg: str, spec: str, pinned: bool, reason: str = "", local: bool = False) -> dict[str, Any]:
    return {"ecosystem": eco, "manifest": manifest, "section": section, "package": pkg, "spec": spec, "pinned": pinned, "reason": reason, "local": local}


def _split_npm_alias(spec: str) -> tuple[str, str]:
    rest = spec[4:].strip()
    idx = (rest.find("@", rest.find("/") + 1) if "/" in rest else -1) if rest.startswith("@") else rest.find("@")
    return (rest[:idx].strip().lower(), rest[idx + 1:].strip()) if idx > 0 else (rest.lower(), "")


def _classify_node(spec: str) -> tuple[bool, str, bool]:
    s = spec.strip()
    if s.startswith(("workspace:", "file:", "link:")):
        return True, "", True
    if not s or s.lower() in ("*", "latest", "next", "canary"):
        return False, "wildcard_or_tag", False
    if s.startswith("npm:"):
        return _classify_node(_split_npm_alias(s)[1])
    if _EXACT_NODE_RE.fullmatch(s) or _HEX40_RE.search(s):
        return True, "", False
    return (False, "unpinned_ref", False) if _URL_SCHEME_RE.match(s) else (False, "range_spec", False)


def _parse_node(rel: str, text: str) -> list[dict[str, Any]]:
    data = json.loads(text)
    if not isinstance(data, Mapping):
        raise ValueError("package.json root must be an object")
    out: list[dict[str, Any]] = []
    for sec in ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies"):
        tbl = data.get(sec)
        if not isinstance(tbl, Mapping):
            continue
        for name, spec in tbl.items():
            if not isinstance(name, str) or not name.strip() or not isinstance(spec, str):
                continue
            raw_spec = spec.strip()
            pkg = (_split_npm_alias(raw_spec)[0] or name.strip().lower()) if raw_spec.startswith("npm:") else name.strip().lower()
            pinned, reason, local = _classify_node(raw_spec)
            out.append(_entry("node", rel, sec, pkg, raw_spec, pinned, reason, local))
    return out


def _classify_py(spec: str) -> tuple[bool, str, bool]:
    s = spec.strip()
    if not s or s == "*":
        return False, "wildcard_or_tag", False
    if s.startswith("@"):
        url = s[1:].strip()
        if url.lower().startswith("file:"):
            return True, "", True
        return (True, "", False) if _HEX40_RE.search(url) else (False, "unpinned_ref", False)
    if _EXACT_PY_RE.fullmatch(s):
        return True, "", False
    return False, "range_spec", False


def _parse_pep508(rel: str, sec: str, item: Any) -> dict[str, Any] | None:
    if not isinstance(item, str):
        return None
    head = item.split(";", 1)[0].strip()
    m = _PEP508_RE.match(head)
    if not m:
        return None
    pkg, spec = _norm_py(m.group(1)), m.group(2).strip()
    spec = spec[1:-1].strip() if spec.startswith("(") and spec.endswith(")") else spec
    pinned, reason, local = _classify_py(spec)
    return _entry("python", rel, sec, pkg, spec or "*", pinned, reason, local)


def _parse_poetry_table(rel: str, sec: str, tbl: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if not isinstance(tbl, Mapping):
        return out
    for name, val in tbl.items():
        if not isinstance(name, str) or _norm_py(name) == "python":
            continue
        pkg = _norm_py(name)
        if isinstance(val, str):
            pinned, reason, local = _classify_py(val)
            out.append(_entry("python", rel, sec, pkg, val.strip() or "*", pinned, reason, local))
        elif isinstance(val, Mapping):
            if val.get("path"):
                out.append(_entry("python", rel, sec, pkg, f"path:{val['path']}", True, "", True))
            elif val.get("git"):
                rev = str(val.get("rev") or "").strip()
                pinned = bool(re.fullmatch(r"[0-9a-fA-F]{40}", rev))
                spec = f"git+{val['git']}#{rev}" if rev else f"git+{val['git']}"
                out.append(_entry("python", rel, sec, pkg, spec, pinned, "" if pinned else "unpinned_ref", False))
            else:
                ver = str(val.get("version") or "").strip()
                pinned, reason, local = _classify_py(ver)
                out.append(_entry("python", rel, sec, pkg, ver or "*", pinned, reason, local))
    return out


def _parse_python(rel: str, text: str) -> list[dict[str, Any]]:
    data = tomllib.loads(text)
    out: list[dict[str, Any]] = []
    proj = data.get("project") if isinstance(data.get("project"), Mapping) else {}
    sec_items: list[tuple[str, Any]] = [("project.dependencies", proj.get("dependencies"))]
    for pfx, key in (("project.optional-dependencies", proj.get("optional-dependencies")), ("dependency-groups", data.get("dependency-groups"))):
        if isinstance(key, Mapping):
            sec_items.extend((f"{pfx}.{g}", items) for g, items in key.items())
    for sec, items in sec_items:
        for item in items if isinstance(items, list) else ():
            if e := _parse_pep508(rel, sec, item):
                out.append(e)
    poetry = (data.get("tool") or {}).get("poetry") if isinstance(data.get("tool"), Mapping) else None
    if isinstance(poetry, Mapping):
        for psec in ("dependencies", "dev-dependencies"):
            out.extend(_parse_poetry_table(rel, f"tool.poetry.{psec}", poetry.get(psec)))
        for grp, gtbl in (poetry.get("group") or {}).items() if isinstance(poetry.get("group"), Mapping) else ():
            if isinstance(gtbl, Mapping):
                out.extend(_parse_poetry_table(rel, f"tool.poetry.group.{grp}.dependencies", gtbl.get("dependencies")))
    return out


def _strip_go_comment(line: str) -> str:
    in_q = False
    for i, ch in enumerate(line):
        if ch == '"' and (i == 0 or line[i - 1] != "\\"):
            in_q = not in_q
        elif not in_q and ch == "/" and i + 1 < len(line) and line[i + 1] == "/":
            return line[:i]
    return line


def _parse_go(rel: str, text: str) -> list[dict[str, Any]]:
    out, block = [], ""
    for raw in text.splitlines():
        line = _strip_go_comment(raw).strip()
        if not line:
            continue
        if block:
            if line == ")":
                block = ""
            elif block == "require" and len(parts := line.split()) >= 2:
                mod, ver = parts[0].strip('"'), parts[1].strip('"')
                pin = bool(_EXACT_GO_RE.fullmatch(ver))
                out.append(_entry("go", rel, "require", mod, ver, pin, "" if pin else "wildcard_or_tag"))
            continue
        if bm := re.match(r"^(require|exclude|retract|replace)\s*\(\s*$", line):
            block = bm.group(1)
        elif (parts := line.split()) and parts[0] == "require" and len(parts) >= 3:
            mod, ver = parts[1].strip('"'), parts[2].strip('"')
            pin = bool(_EXACT_GO_RE.fullmatch(ver))
            out.append(_entry("go", rel, "require", mod, ver, pin, "" if pin else "wildcard_or_tag"))
    return out


def _parse_cargo_table(rel: str, sec: str, tbl: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if not isinstance(tbl, Mapping):
        return out
    for alias, val in tbl.items():
        if not isinstance(alias, str):
            continue
        if isinstance(val, str):
            s = val.strip()
            pinned = bool(_EXACT_RUST_RE.fullmatch(s))
            reason = "" if pinned else ("wildcard_or_tag" if not s or s == "*" else "range_spec")
            out.append(_entry("rust", rel, sec, alias.strip().lower().replace("_", "-"), s or "*", pinned, reason))
        elif isinstance(val, Mapping):
            pkg = str(val.get("package") or alias).strip().lower().replace("_", "-")
            if val.get("workspace") is True or val.get("path"):
                spec = "workspace:true" if val.get("workspace") is True else f"path:{val['path']}"
                out.append(_entry("rust", rel, sec, pkg, spec, True, "", True))
            elif val.get("git"):
                rev = str(val.get("rev") or "").strip()
                pinned = bool(re.fullmatch(r"[0-9a-fA-F]{40}", rev))
                spec = f"git+{val['git']}#{rev}" if rev else f"git+{val['git']}"
                out.append(_entry("rust", rel, sec, pkg, spec, pinned, "" if pinned else "unpinned_ref"))
            else:
                ver = str(val.get("version") or "").strip()
                pinned = bool(_EXACT_RUST_RE.fullmatch(ver))
                reason = "" if pinned else ("wildcard_or_tag" if not ver or ver == "*" else "range_spec")
                out.append(_entry("rust", rel, sec, pkg, ver or "*", pinned, reason))
    return out


def _parse_rust(rel: str, text: str) -> list[dict[str, Any]]:
    data = tomllib.loads(text)
    out = [e for sec in ("dependencies", "dev-dependencies", "build-dependencies") for e in _parse_cargo_table(rel, sec, data.get(sec))]
    ws = data.get("workspace") if isinstance(data.get("workspace"), Mapping) else {}
    out.extend(_parse_cargo_table(rel, "workspace.dependencies", ws.get("dependencies")))
    for tgt, ttbl in (data.get("target") or {}).items() if isinstance(data.get("target"), Mapping) else ():
        if isinstance(ttbl, Mapping):
            out.extend(e for sec in ("dependencies", "dev-dependencies", "build-dependencies") for e in _parse_cargo_table(rel, f"target.{tgt}.{sec}", ttbl.get(sec)))
    return out


_PARSERS = {"node": _parse_node, "python": _parse_python, "go": _parse_go, "rust": _parse_rust}


def _norm_spec(eco: str, spec: str) -> str:
    s = spec.strip()
    if eco == "node":
        s = (_split_npm_alias(s)[1] or "*") if s.startswith("npm:") else s
        if _EXACT_NODE_RE.fullmatch(s):
            return s.lstrip("= ").lstrip("v")
    elif eco == "python" and _EXACT_PY_RE.fullmatch(s):
        return "==" + re.sub(r"^(?:===|==?)\s*", "", s).lstrip("v")
    s = re.sub(r"\s+", "", s)
    return ",".join(sorted(p for p in s.split(",") if p)) if (eco == "python" and "," in s and not s.startswith("@")) else s


def discover_manifests(repo_root: Path) -> tuple[list[tuple[str, str, Path]], list[dict[str, str]]]:
    root, found, errors = repo_root.resolve(), [], []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_DIRS and not d.endswith(".egg-info"))
        for fname in sorted(filenames):
            if not (eco := _MANIFEST_MAP.get(fname)) or (fp := Path(dirpath) / fname).is_symlink():
                continue
            try:
                resolved = fp.resolve()
                rel = resolved.relative_to(root).as_posix()
                if resolved.stat().st_size > _MAX_MANIFEST_BYTES:
                    errors.append({"manifest": rel, "ecosystem": eco, "error": "manifest exceeds 1 MiB limit"})
                else:
                    found.append((rel, eco, resolved))
            except ValueError:
                continue
            except OSError as exc:
                errors.append({"manifest": rel, "ecosystem": eco, "error": type(exc).__name__})
    return sorted(found, key=lambda x: x[0]), errors


def _bound_majors(spec: str) -> set[str]:
    return {mj for br in spec.split("||") if (mj := next((m.group(1) for c in br.split(",") if (cs := c.strip()) and not cs.startswith(("<", "!=")) and (m := _MAJOR_RE.search(cs))), None))}


def _classify_mismatch(eco: str, entries: list[dict[str, Any]]) -> str:
    ms = [m for e in entries if (m := _bound_majors(_norm_spec(eco, e["spec"])))]
    exact_cnt = len({_norm_spec(eco, e["spec"]) for e in entries if e["pinned"]})
    return "version_conflict" if (exact_cnt > 1 or any(a.isdisjoint(b) for a in ms for b in ms)) else "version_drift"


def audit_repository_dependencies(repo_root: Path) -> dict[str, Any]:
    """Scan manifests strictly read-only and report cross-subpackage drift, conflicts & unpinned deps."""
    manifests_raw, parse_errors = discover_manifests(repo_root)
    manifests: list[dict[str, Any]] = []
    all_entries: list[dict[str, Any]] = []
    for rel, eco, fp in manifests_raw:
        try:
            entries = _PARSERS[eco](rel, fp.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError, RecursionError, tomllib.TOMLDecodeError) as exc:
            parse_errors.append({"manifest": rel, "ecosystem": eco, "error": f"{type(exc).__name__}: {str(exc)[:120]}"})
            continue
        manifests.append({"manifest": rel, "ecosystem": eco, "dependencies": sum(1 for e in entries if not e["local"])})
        all_entries.extend(entries)
    non_local = [e for e in all_entries if not e["local"]]
    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for e in non_local:
        groups.setdefault((e["ecosystem"], e["package"]), []).append(e)
    conflicts: list[dict[str, Any]] = []
    for (eco, pkg), entries in sorted(groups.items()):
        if len({_norm_spec(eco, e["spec"]) for e in entries}) <= 1:
            continue
        conflicts.append({
            "ecosystem": eco, "package": pkg, "kind": _classify_mismatch(eco, entries),
            "manifests_count": len({e["manifest"] for e in entries}),
            "specs": sorted({e["spec"] for e in entries}),
            "locations": [{"manifest": e["manifest"], "section": e["section"], "spec": e["spec"]} for e in sorted(entries, key=lambda x: (x["manifest"], x["section"]))],
        })
    unpinned = [
        {"ecosystem": e["ecosystem"], "manifest": e["manifest"], "section": e["section"], "package": e["package"], "spec": e["spec"], "reason": e["reason"]}
        for e in sorted(non_local, key=lambda x: (x["ecosystem"], x["manifest"], x["package"], x["section"])) if not e["pinned"]
    ]
    return {
        "ok": not conflicts and not parse_errors, "read_only": True, "manifests_scanned": len(manifests),
        "ecosystems": sorted({m["ecosystem"] for m in manifests}), "manifests": manifests,
        "summary": {"manifests": len(manifests), "dependencies": len(non_local), "conflicts": len(conflicts), "unpinned": len(unpinned), "parse_errors": len(parse_errors)},
        "conflicts": conflicts, "unpinned": unpinned, "parse_errors": parse_errors,
    }


def _md_cell(val: Any) -> str:
    return re.sub(r"\s+", " ", str(val or "")).replace("|", "_").replace("`", "_").strip()


def render_deps_audit_markdown(report: Mapping[str, Any]) -> str:
    s = report.get("summary") or {}
    lines = [
        "# 多栈第三方依赖只读审计报告",
        "",
        f"- **只读保证**：`{bool(report.get('read_only', True))}` | **生态**：`{', '.join(_md_cell(x) for x in (report.get('ecosystems') or ())) or 'none'}`",
        f"- **清单数**：{s.get('manifests', 0)} | **第三方依赖条目**：{s.get('dependencies', 0)} | **版本漂移/冲突**：{s.get('conflicts', 0)} | **未锁定**：{s.get('unpinned', 0)} | **解析错误**：{s.get('parse_errors', 0)}",
    ]
    if conflicts := (report.get("conflicts") or ()):
        lines += ["", "## 跨子包依赖版本漂移 / 冲突", "", "| 生态 | 依赖包 | 类型 | 声明版本 | 涉及清单 |", "| :--- | :--- | :--- | :--- | :--- |"]
        for c in conflicts:
            specs = ", ".join(_md_cell(x) for x in (c.get("specs") or ()))
            locs = ", ".join(sorted({_md_cell(loc.get("manifest")) for loc in (c.get("locations") or ())}))
            lines.append(f"| `{_md_cell(c.get('ecosystem'))}` | `{_md_cell(c.get('package'))}` | `{_md_cell(c.get('kind'))}` | `{specs}` | `{locs}` |")
    if unpinned := (report.get("unpinned") or ()):
        lines += ["", "## 未锁定依赖", "", "| 生态 | 清单 | 分组 | 依赖包 | 声明 | 原因 |", "| :--- | :--- | :--- | :--- | :--- | :--- |", *[f"| `{_md_cell(u.get('ecosystem'))}` | `{_md_cell(u.get('manifest'))}` | `{_md_cell(u.get('section'))}` | `{_md_cell(u.get('package'))}` | `{_md_cell(u.get('spec'))}` | `{_md_cell(u.get('reason'))}` |" for u in unpinned]]
    if errs := (report.get("parse_errors") or ()):
        lines += ["", "## 清单解析错误", *[f"- `{_md_cell(e.get('manifest'))}` ({_md_cell(e.get('ecosystem'))}): {_md_cell(e.get('error'))}" for e in errs]]
    return "\n".join(lines) + "\n"
