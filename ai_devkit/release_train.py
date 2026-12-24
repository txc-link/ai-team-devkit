"""Read-only Release Train version monotonicity & v3.0.0 migration pre-flight checker (stdlib-only)."""
from __future__ import annotations

import ast
import json
import os
from pathlib import Path
import re
from typing import Any, Mapping, Sequence

from . import __version__
from .config_yaml import _strip_yaml_comment, parse_simple_yaml

_SKIP_DIRS = frozenset({".git", "node_modules", ".venv", "venv", "__pycache__", "dist", "build"})
_FLOATING_TAGS = frozenset({"latest", "main", "master", "edge", "dev", "head"})
_SEMVER_RE = re.compile(r"^v?(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")
_VERSION_RE = re.compile(r"""^__version__\s*(?::[^=]+)?=\s*['"]([^'"]+)['"]""", re.M)
_PYPROJ_VER_RE = re.compile(r"""^version\s*=\s*['"]([^'"]+)['"]""", re.M)
_ARG_VER_RE = re.compile(r"""^\s*ARG\s+AI_DEVKIT_VERSION\s*=\s*['"]?([^\s'"#]+)""", re.I)
_IMAGE_RE = re.compile(r"""^\s*(?:-\s*)?image\s*:\s*['"]?([^\s'"#]+)""", re.I)
_DEVKIT_TAG_RE = re.compile(r"devkit[-_]?([A-Za-z0-9._-]+)", re.I)
_LOADER_VER_RE = re.compile(r"""^PINNED_DEVKIT_VERSION\s*=\s*['"]([^'"]*)['"]""", re.M)
_LOADER_REF_RE = re.compile(r"""^PINNED_DEVKIT_REF\s*=\s*['"]([^'"]*)['"]""", re.M)
_DEVKIT_REF_RE = re.compile(r"ai-team-devkit(?:\.git|/[^\s@'\"]+)?@([^\s'\"#,;]+)", re.I)
_ALLOW_DEV_ASSIGN_RE = re.compile(r"""(?:^|[\s{,;])AI_DEVKIT_ALLOW_DEV_VERSION\s*[:=]\s*['"]?(1|true|yes|on)['"]?(?=$|[\s};,])""", re.I)
_DEPRECATED_KEYS: tuple[tuple[str, str, str], ...] = (
    ("gates", "gate_options", "gates.options"),
    ("gates", "required_gitignore", "gates.options.evolution_sync.required_gitignore"),
    ("gates", "require_non_empty_ledger", "gates.options.evolution_sync.require_non_empty_ledger"),
    ("gates", "extra_bypass_markers", "gates.options.anti_cheat.extra_bypass_markers"),
    ("gates", "file_sizes_exclude_tests", "gates.options.file_sizes.exclude_tests"),
    ("review", "require_two_team_review", "gates.options.mr_hygiene.require_two_team_review"),
    ("review", "require_reviewed_sha", "merge_queue.require_reviewed_sha"),
    ("review", "strict_reviewer_identity", "merge_queue.strict_reviewer_identity"),
    ("review", "trusted_review_actors", "merge_queue.trusted_review_actors"),
    ("review", "auto_tier2_two_team", "merge_queue.auto_tier2_two_team"),
    ("review", "mq_require_ai_zero_p1_tiers", "risk_tiers.mq_require_ai_zero_p1_tiers"),
    ("ci", "auto_tier2_two_team", "merge_queue.auto_tier2_two_team"),
    ("ci", "frontend_dir", "ci.web_smoke.dir"),
    ("ci", "frontend_routes", "ci.web_smoke.routes"),
    ("ci", "qa_marker", "ci.web_smoke.marker"),
    ("review", "fix_backend", "orchestration.backend"),
    ("review", "fix_webhook_url", "orchestration.webhook_url"),
    ("northstar", "max_escape_rate_pct", "observability.max_escape_rate_pct"),
)


def _md_cell(val: Any) -> str:
    txt = " ".join(str("" if val is None else val).replace("\r", " ").replace("\n", " ").split()).replace("\\", "\\\\").replace("`", "'")
    for ch in ("|", "<", ">", "[", "]"): txt = txt.replace(ch, f"\\{ch}")
    return txt
def parse_semver(raw: str) -> tuple[tuple[int, int, int], str]:
    """Parse strict `v?X.Y.Z` semver, rejecting `latest`, floating branches, and leading zeros."""
    text = str(raw or "").strip()
    if not text or text.lower() in _FLOATING_TAGS: raise ValueError(f"forbidden or empty version tag: {raw!r}")
    if not (m := _SEMVER_RE.fullmatch(text)): raise ValueError(f"invalid semver tag: {raw!r}")
    p = (int(m.group(1)), int(m.group(2)), int(m.group(3)))
    return p, f"{p[0]}.{p[1]}.{p[2]}"
def _read_text(path: Path) -> str:
    try: return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc: raise ValueError(f"unreadable file {path}: {exc}") from exc
def _finding(code: str, location: str, detail: str, severity: str = "error") -> dict[str, str]:
    return {"code": code, "severity": severity, "location": location, "detail": detail}
def _iter_scan_files(base: Path, *, only_workflows: bool = False) -> list[Path]:
    if base.is_symlink(): return []
    if base.is_file(): return [base]
    if not base.is_dir(): return []
    base_res, out = base.resolve(), []
    for cur, dirs, files in os.walk(base, followlinks=False):
        dirs[:] = sorted(d for d in dirs if d not in _SKIP_DIRS)
        for fname in sorted(files):
            fp = Path(cur) / fname
            if fp.is_symlink() or not fp.resolve().is_relative_to(base_res): continue
            low = fname.lower()
            if low.endswith((".yml", ".yaml")) or (not only_workflows and fname.startswith("Dockerfile")): out.append(fp)
    return out
def _image_tag(image_ref: str) -> str:
    no_digest = image_ref.split("@", 1)[0]
    s, c = no_digest.rfind("/"), no_digest.rfind(":")
    return no_digest[c + 1 :] if c > s else ""
def _scan_image_line(line: str, loc: str, *, findings: list[dict[str, str]], found_versions: list[tuple[tuple[int, int, int], str, str]], is_gitops: bool) -> None:
    if not (s := line.lstrip()) or s.startswith("#"): return
    inv_code = "invalid_gitops_version" if is_gitops else "invalid_consumer_version"
    if m_arg := _ARG_VER_RE.match(line):
        raw_v = m_arg.group(1).strip()
        if raw_v.lower() in _FLOATING_TAGS: findings.append(_finding("forbidden_latest_tag", loc, f"AI_DEVKIT_VERSION uses floating tag {raw_v!r}")); return
        try: vt, vs = parse_semver(raw_v); found_versions.append((vt, vs, loc))
        except ValueError as exc: findings.append(_finding(inv_code, loc, str(exc)))
        return
    if (m_img := _IMAGE_RE.match(line)) and any(k in (img := m_img.group(1).strip()).lower() for k in ("devkit", "arc-runner", "multica-agent-runtime")):
        tag = _image_tag(img)
        if not tag or tag.lower() in _FLOATING_TAGS or tag.lower().endswith("-latest"):
            findings.append(_finding("forbidden_latest_tag", loc, f"image {img!r} uses forbidden/missing tag")); return
        if m_dk := _DEVKIT_TAG_RE.search(tag):
            tok = m_dk.group(1)
            if tok.lower() in _FLOATING_TAGS: findings.append(_finding("forbidden_latest_tag", loc, f"image {img!r} uses floating devkit tag {tok!r}")); return
            try: vt, vs = parse_semver(tok); found_versions.append((vt, vs, loc))
            except ValueError as exc: findings.append(_finding(inv_code, loc, f"{img!r}: {exc}"))
        elif "devkit" in tag.lower():
            findings.append(_finding("forbidden_latest_tag", loc, f"image {img!r} uses unpinned devkit tag"))
        else:
            try: vt, vs = parse_semver(tag); found_versions.append((vt, vs, loc))
            except ValueError as exc: findings.append(_finding(inv_code, loc, f"{img!r}: {exc}"))
def _load_config_dict(repo_root: Path) -> tuple[Path | None, dict[str, Any]]:
    for name in (".ai-devkit.yml", ".ai-devkit.yaml", ".ai-devkit.json"):
        cand = repo_root / name
        if not cand.is_file(): continue
        text = _read_text(cand)
        if cand.suffix.lower() == ".json":
            loaded = json.loads(text)
            if not isinstance(loaded, dict): raise ValueError(f"{name} root must be a mapping")
            return cand, loaded
        lines = [c for ln in text.splitlines() if (c := _strip_yaml_comment(ln).strip())]
        if not lines: return cand, {}
        if lines[0].startswith("- ") or lines[0] == "-": raise ValueError(f"{name} root must be a mapping")
        joined = "\n".join(lines)
        if joined.count("[") != joined.count("]") or joined.count("{") != joined.count("}"):
            raise ValueError(f"{name} contains unbalanced YAML brackets")
        loaded = parse_simple_yaml(text)
        if not isinstance(loaded, dict) or not loaded: raise ValueError(f"{name} failed YAML mapping parse")
        return cand, loaded
    return None, {}
def _loader_has_ci_lock(text: str) -> bool:
    try: tree = ast.parse(text)
    except SyntaxError: return False
    consts = {n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)}
    names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
    return (("AI_DEVKIT_ALLOW_DEV_VERSION" in consts) or ("ALLOW_DEV_VERSION_ENV" in names)) and (("DevKitVersionError" in names) or ("CI_ENV_VARS" in names) or ("GITHUB_ACTIONS" in consts))
def _is_dev_bypass_line(ln: str) -> bool:
    cleaned = _strip_yaml_comment(ln).strip()
    if not cleaned or cleaned.startswith(("echo ", "printf ", "if ", "elif ", "case ", "test ", "[ ")): return False
    return bool(_ALLOW_DEV_ASSIGN_RE.search(cleaned))

def check_release_train(
    target_version: str = "",
    *,
    gitops_paths: Sequence[str | Path] = (),
    consumer_root: Path | None = None,
    devkit_root: Path | None = None,
) -> dict[str, Any]:
    """Verify strict one-way version monotonicity (`devkit >= gitops >= consumer`) with zero floating tags."""
    findings: list[dict[str, str]] = []
    raw_target, target_t, norm_target = (target_version or __version__).strip(), None, (target_version or __version__).strip()
    try: target_t, norm_target = parse_semver(raw_target)
    except ValueError as exc: findings.append(_finding("invalid_target_version", "target_version", str(exc)))
    if devkit_root is not None:
        dk = Path(devkit_root)
        if not dk.is_dir(): findings.append(_finding("devkit_repo_missing", str(dk), "devkit repository directory does not exist"))
        else:
            init_p, pyproj_p = dk / "ai_devkit" / "__init__.py", dk / "pyproject.toml"
            if init_p.is_file() and pyproj_p.is_file():
                try:
                    m_i, m_p = _VERSION_RE.search(_read_text(init_p)), _PYPROJ_VER_RE.search(_read_text(pyproj_p))
                    vi, vp = (m_i.group(1) if m_i else ""), (m_p.group(1) if m_p else "")
                    if not vi or not vp or vi != vp or (target_t is not None and vi != norm_target):
                        findings.append(_finding("devkit_version_mismatch", str(dk), f"__init__={vi!r}, pyproject={vp!r}, target={norm_target!r}"))
                except ValueError as exc: findings.append(_finding("devkit_version_mismatch", str(dk), str(exc)))
    gitops_vers: list[tuple[tuple[int, int, int], str, str]] = []
    for raw_gp in gitops_paths:
        gp = Path(raw_gp)
        if not gp.exists(): findings.append(_finding("gitops_path_missing", str(gp), "configured gitops path does not exist")); continue
        for fp in _iter_scan_files(gp):
            try: lines = _read_text(fp).splitlines()
            except ValueError as exc: findings.append(_finding("invalid_gitops_version", str(fp), str(exc))); continue
            for idx, ln in enumerate(lines, start=1): _scan_image_line(ln, f"{fp}:{idx}", findings=findings, found_versions=gitops_vers, is_gitops=True)
    for vt, vs, loc in gitops_vers:
        if target_t is not None and vt > target_t: findings.append(_finding("gitops_ahead_of_devkit", loc, f"gitops version {vs} > devkit target {norm_target}"))
    min_gitops = min(gitops_vers, key=lambda x: x[0]) if gitops_vers else None
    consumer_vers: list[tuple[tuple[int, int, int], str, str]] = []
    if consumer_root is not None:
        cr = Path(consumer_root)
        if not cr.is_dir(): findings.append(_finding("consumer_repo_missing", str(cr), "consumer repository directory does not exist"))
        else:
            loader = cr / "tools" / "ci" / "_devkit_loader.py"
            if loader.is_file():
                try:
                    ltxt = _read_text(loader)
                    mv, mr = _LOADER_VER_RE.search(ltxt), _LOADER_REF_RE.search(ltxt)
                    lv, lr = (mv.group(1).strip() if mv else ""), (mr.group(1).strip() if mr else "")
                    vt_v, vs_v = parse_semver(lv) if lv else (None, "")
                    vt_r, vs_r = parse_semver(lr) if lr else (None, "")
                    if vt_v is None or vt_r is None: findings.append(_finding("invalid_consumer_version", str(loader), f"loader pins missing/invalid (version={lv!r}, ref={lr!r})"))
                    elif vs_v != vs_r: findings.append(_finding("consumer_loader_ref_mismatch", str(loader), f"PINNED_DEVKIT_VERSION={lv!r} != PINNED_DEVKIT_REF={lr!r}"))
                    else: consumer_vers.append((vt_v, vs_v, str(loader)))
                except ValueError as exc:
                    findings.append(_finding("forbidden_latest_tag" if "forbidden" in str(exc) else "invalid_consumer_version", str(loader), str(exc)))
            try:
                cfg_p, raw_cfg = _load_config_dict(cr)
                proj = raw_cfg.get("project") if isinstance(raw_cfg.get("project"), Mapping) else {}
                if c_pin := str(raw_cfg.get("devkit_version") or proj.get("devkit_version") or "").strip():
                    vt_c, vs_c = parse_semver(c_pin); consumer_vers.append((vt_c, vs_c, str(cfg_p)))
            except ValueError as exc: findings.append(_finding("invalid_consumer_version", str(cr), str(exc)))
            wf_files = _iter_scan_files(cr / ".github" / "workflows", only_workflows=True) + ([cr / ".gitlab-ci.yml"] if (cr / ".gitlab-ci.yml").is_file() else [])
            for wf in wf_files:
                try: wlines = _read_text(wf).splitlines()
                except ValueError as exc: findings.append(_finding("invalid_consumer_version", str(wf), str(exc))); continue
                for idx, ln in enumerate(wlines, start=1):
                    loc = f"{wf}:{idx}"
                    if not ln.lstrip().startswith("#"):
                        for m_ref in _DEVKIT_REF_RE.finditer(ln):
                            ref = m_ref.group(1).strip()
                            try: vt_ref, vs_ref = parse_semver(ref); consumer_vers.append((vt_ref, vs_ref, loc))
                            except ValueError: findings.append(_finding("forbidden_latest_tag", loc, f"floating/unpinned devkit ref {ref!r}"))
                    _scan_image_line(ln, loc, findings=findings, found_versions=consumer_vers, is_gitops=False)
            for vt, vs, loc in consumer_vers:
                if target_t is not None and vt > target_t: findings.append(_finding("consumer_ahead_of_devkit", loc, f"consumer version {vs} > devkit target {norm_target}"))
                if min_gitops is not None and vt > min_gitops[0]: findings.append(_finding("consumer_ahead_of_gitops", loc, f"consumer version {vs} > gitops pin {min_gitops[1]} ({min_gitops[2]})"))
    return {"schema": "devkit.release_train/v1", "ok": not findings, "target_version": norm_target, "gitops_versions": sorted({v[1] for v in gitops_vers}), "consumer_versions": sorted({v[1] for v in consumer_vers}), "findings": findings}

def check_v3_migration(repo_root: Path) -> dict[str, Any]:
    """Read-only v3.0.0 Contract pre-flight scan for deprecated config keys and legacy shims."""
    root = Path(repo_root)
    if not root.is_dir():
        raise ValueError(f"repository directory does not exist: {root}")
    root_res = root.resolve()
    findings: list[dict[str, str]] = []
    cfg_path: Path | None = None
    try: cfg_path, raw_cfg = _load_config_dict(root)
    except ValueError as exc: findings.append(_finding("config_parse_error", str(root), str(exc))); raw_cfg = {}
    for sec, key, replacement in _DEPRECATED_KEYS:
        sec_map = raw_cfg.get(sec)
        if isinstance(sec_map, Mapping) and key in sec_map and sec_map.get(key) is not None:
            findings.append(_finding("deprecated_config_key", str(cfg_path or root), f"`{sec}.{key}` is deprecated; migrate to `{replacement}`", "warning"))
    for cur, dirs, files in os.walk(root, followlinks=False):
        dirs[:] = sorted(d for d in dirs if d not in _SKIP_DIRS)
        if "radar-loop.py" in files:
            fp = Path(cur) / "radar-loop.py"
            if not fp.is_symlink() and fp.resolve().is_relative_to(root_res):
                findings.append(_finding("legacy_radar_loop_shim", str(fp), "replace legacy `radar-loop.py` with `python3 -m ai_devkit ci radar-daemon`", "warning"))
    loader = root / "tools" / "ci" / "_devkit_loader.py"
    if loader.is_file() and not loader.is_symlink():
        try:
            if not _loader_has_ci_lock(_read_text(loader)):
                findings.append(_finding("legacy_loader_without_ci_lock", str(loader), "loader lacks CI hard-lock for AI_DEVKIT_ALLOW_DEV_VERSION; regenerate via `ai-devkit init --with-loader`", "warning"))
        except ValueError as exc: findings.append(_finding("config_parse_error", str(loader), str(exc)))
    wf_files = _iter_scan_files(root / ".github" / "workflows", only_workflows=True) + ([root / ".gitlab-ci.yml"] if (root / ".gitlab-ci.yml").is_file() else [])
    for wf in wf_files:
        try:
            for idx, ln in enumerate(_read_text(wf).splitlines(), start=1):
                if _is_dev_bypass_line(ln):
                    findings.append(_finding("forbidden_ci_dev_bypass", f"{wf}:{idx}", "remove truthy `AI_DEVKIT_ALLOW_DEV_VERSION` override from CI workflow", "error"))
        except ValueError as exc: findings.append(_finding("config_parse_error", str(wf), str(exc)))
    return {"schema": "devkit.migrate_v3_check/v1", "ok": not findings, "repo_root": str(root), "config_file": str(cfg_path) if cfg_path else "", "finding_count": len(findings), "findings": findings}

def _render_findings_md(title: str, ok: bool, summary_line: str, findings: Sequence[Mapping[str, Any]]) -> str:
    lines = [f"# {_md_cell(title)}", "", f"- **Status**: {'PASS' if ok else 'FAIL'}", f"- **Summary**: {_md_cell(summary_line)}", ""]
    if not findings: lines.append("No findings (0 warnings, 0 errors).")
    else:
        lines.extend(["| Severity | Code | Location | Detail |", "| :--- | :--- | :--- | :--- |"])
        for f in findings: lines.append(f"| {_md_cell(f.get('severity'))} | `{_md_cell(f.get('code'))}` | `{_md_cell(f.get('location'))}` | {_md_cell(f.get('detail'))} |")
    return "\n".join(lines) + "\n"
def render_release_check_markdown(report: Mapping[str, Any]) -> str:
    return _render_findings_md("Release Train Monotonicity Check", bool(report.get("ok")), f"target={report.get('target_version')}, gitops={report.get('gitops_versions')}, consumer={report.get('consumer_versions')}", report.get("findings") or ())
def render_v3_migration_markdown(report: Mapping[str, Any]) -> str:
    return _render_findings_md("v3.0.0 Migration Pre-Flight Check (Read-Only)", bool(report.get("ok")), f"findings={report.get('finding_count', 0)}", report.get("findings") or ())
