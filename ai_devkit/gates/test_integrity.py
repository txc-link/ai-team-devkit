"""Test-integrity ratchet and pure-stdlib diff-scoped line coverage parser (stdlib-only)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
from typing import Any, Mapping

from ..config import DevKitConfig

_TRUTHY_FLAG_VALUES = frozenset({"1", "true", "yes", "on"})

_SKIP_MARKER_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("@unittest.skip", re.compile(r"@unittest\.skip(?:If|Unless)?\b")),
    ("@pytest.mark.skip", re.compile(r"@pytest\.mark\.skip(?:if)?\b")),
    ("pytest.skip(", re.compile(r"\bpytest\.skip\s*\(")),
    ("@pytest.mark.xfail", re.compile(r"@pytest\.mark\.xfail\b")),
    ("it.skip", re.compile(r"\bit\.skip\s*\(")),
    ("describe.skip", re.compile(r"\bdescribe\.skip\s*\(")),
    ("test.skip", re.compile(r"\btest\.skip\s*\(")),
    ("xit(", re.compile(r"\bxit\s*\(")),
    ("xdescribe(", re.compile(r"\bxdescribe\s*\(")),
    ("t.Skip(", re.compile(r"\bt\.Skip(?:f|Now)?\s*\(")),
)

_ASSERTION_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bself\.assert[A-Za-z0-9_]*\s*\("),
    re.compile(r"^\s*assert\b"),
    re.compile(r"\bexpect\s*\("),
    re.compile(r"\bassert\.[A-Za-z0-9_]+\s*\("),
    re.compile(r"\bt\.(?:Error|Errorf|Fatal|Fatalf)\s*\("),
    re.compile(r"\brequire\.[A-Za-z0-9_]+\s*\("),
)

_TICKET_REF_RE = re.compile(r"(?:#\d+|[A-Z]{2,12}-\d+)")
_REASON_HINT_RE = re.compile(r"\breason\s*=|\b(?:because|why|ticket|issue|jira|ref)\b|//|#", re.I)
_HUNK_HEADER_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")
_DIFF_HEADER_RE = re.compile(r"^diff --git a/(.+?) b/(.+?)$")

_MEASURABLE_SOURCE_SUFFIXES = (".py", ".ts", ".tsx", ".js", ".jsx", ".go", ".rs", ".java", ".kt")


def _is_truthy(val: object) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, int):
        return val == 1
    return str(val or "").strip().lower() in _TRUTHY_FLAG_VALUES


def is_test_file(rel: str) -> bool:
    """Return True if repo-relative path looks like a unit/integration test file."""
    norm = rel.replace("\\", "/")
    low = norm.lower()
    name = Path(norm).name
    name_low = name.lower()
    if low.startswith("tests/") or "/tests/" in low or "/__tests__/" in low:
        return True
    if name_low.startswith("test_") and name_low.endswith(".py"):
        return True
    if name_low.endswith("_test.py") or name_low.endswith("_test.go"):
        return True
    if ".test." in name_low or ".spec." in name_low:
        return True
    if name.endswith(("Test.java", "Test.kt")):
        return True
    return False


def _is_measurable_source(rel: str) -> bool:
    low = rel.replace("\\", "/").lower()
    if is_test_file(low) or low.startswith(("docs/", ".github/", ".gitlab/", ".agents/")):
        return False
    return low.endswith(_MEASURABLE_SOURCE_SUFFIXES)


def _is_assertion_line(text: str) -> bool:
    stripped = text.strip()
    if not stripped or stripped.startswith(("#", "//", "/*", "*")):
        return False
    return any(pat.search(text) for pat in _ASSERTION_PATTERNS)


def _has_reason_and_ticket(hunk: list[str], idx: int) -> bool:
    lo = max(0, idx - 2)
    hi = min(len(hunk), idx + 3)
    added_window = " ".join(h[1:] for h in hunk[lo:hi] if h.startswith("+"))
    if not _TICKET_REF_RE.search(added_window):
        return False
    # Strip skip markers, ticket refs, and punctuation so bare `@unittest.skip("#1")` fails.
    scrubbed = added_window
    for _, pat in _SKIP_MARKER_PATTERNS:
        scrubbed = pat.sub(" ", scrubbed)
    scrubbed = _TICKET_REF_RE.sub(" ", scrubbed)
    if re.search(r"\breason\s*=\s*['\"]?\s*[A-Za-z0-9\u4e00-\u9fff]{4,}", scrubbed, re.I):
        return True
    meaningful = re.sub(r"\breason\b", " ", scrubbed, flags=re.I)
    alpha_cjk = re.findall(r"[A-Za-z\u4e00-\u9fff]", meaningful)
    return len(alpha_cjk) >= 6


def _split_diff_files(diff_text: str) -> list[tuple[str, list[str]]]:
    entries: list[tuple[str, list[str]]] = []
    cur_path = ""
    cur_lines: list[str] = []
    for line in (diff_text or "").splitlines():
        m = _DIFF_HEADER_RE.match(line)
        if m:
            if cur_path:
                entries.append((cur_path, cur_lines))
            cur_path = m.group(2).strip()
            cur_lines = []
        elif cur_path:
            cur_lines.append(line)
    if cur_path:
        entries.append((cur_path, cur_lines))
    return entries


def count_non_test_deleted_lines(diff_text: str) -> int:
    """Count deleted non-header lines outside test files in a unified diff."""
    total = 0
    for rel, lines in _split_diff_files(diff_text):
        if is_test_file(rel):
            continue
        for ln in lines:
            if ln.startswith("-") and not ln.startswith("---"):
                total += 1
    return total


def count_non_test_net_code_deletions(diff_text: str) -> int:
    """Count net deleted production code lines (excluding comments/blanks/docs/tests)."""
    added = 0
    deleted = 0
    for rel, lines in _split_diff_files(diff_text):
        if not _is_measurable_source(rel):
            continue
        for ln in lines:
            if ln.startswith(("+++", "---")):
                continue
            if ln.startswith(("+", "-")):
                body = ln[1:].strip()
                if not body or body.startswith(("#", "//", "/*", "*")):
                    continue
                if ln.startswith("+"):
                    added += 1
                else:
                    deleted += 1
    return max(0, deleted - added)


def check_test_diff_integrity(
    diff_text: str,
    *,
    non_test_deleted_lines: int = 0,
    max_net_assertion_drop: int = 2,
) -> list[str]:
    """Detect unreasoned skip/xfail additions and net assertion stripping in test diffs."""
    violations: list[str] = []
    for rel, lines in _split_diff_files(diff_text):
        if not is_test_file(rel):
            continue
        hunks: list[list[str]] = []
        cur_hunk: list[str] = []
        for ln in lines:
            if ln.startswith("@@ "):
                if cur_hunk:
                    hunks.append(cur_hunk)
                cur_hunk = []
            elif ln.startswith(("+", "-", " ")) and not ln.startswith(("+++", "---")):
                cur_hunk.append(ln)
        if cur_hunk:
            hunks.append(cur_hunk)

        added_asserts = 0
        removed_asserts = 0
        seen_skip_labels: set[str] = set()
        for hunk in hunks:
            raw_contents = [h[1:] for h in hunk]
            for idx, hline in enumerate(hunk):
                content = raw_contents[idx]
                if hline.startswith("+"):
                    if _is_assertion_line(content):
                        added_asserts += 1
                    for label, pat in _SKIP_MARKER_PATTERNS:
                        if label in seen_skip_labels:
                            continue
                        if pat.search(content) and not _has_reason_and_ticket(hunk, idx):
                            seen_skip_labels.add(label)
                            violations.append(
                                f"test integrity: {rel} adds {label} without explicit reason and ticket ref (#N or PROJ-123)"
                            )
                elif hline.startswith("-"):
                    if _is_assertion_line(content):
                        removed_asserts += 1

        drop = removed_asserts - added_asserts
        if drop >= max_net_assertion_drop and non_test_deleted_lines == 0:
            violations.append(
                f"test integrity: {rel} has net assertion drop of {drop} ({removed_asserts} removed vs {added_asserts} added) without corresponding source deletion"
            )
    return violations


def extract_added_lines_by_file(diff_text: str) -> dict[str, set[int]]:
    """Extract 1-based added/modified line numbers per file from `git diff -U0` output."""
    result: dict[str, set[int]] = {}
    for rel, lines in _split_diff_files(diff_text):
        added: set[int] = set()
        for ln in lines:
            m = _HUNK_HEADER_RE.match(ln)
            if not m:
                continue
            start = int(m.group(1))
            count = int(m.group(2)) if m.group(2) is not None else 1
            if count > 0:
                added.update(range(start, start + count))
        if added:
            result[rel] = added
    return result


def _normalize_cov_path(raw_path: str, repo_root: Path) -> str:
    cleaned = raw_path.strip().replace("\\", "/")
    if not cleaned:
        return ""
    p = Path(cleaned)
    root_resolved = repo_root.resolve()
    if p.is_absolute():
        try:
            return p.resolve().relative_to(root_resolved).as_posix()
        except ValueError:
            return cleaned.lstrip("/")
    if (root_resolved / cleaned).exists():
        return cleaned.lstrip("./")
    parts = cleaned.split("/")
    for idx in range(1, len(parts)):
        cand = "/".join(parts[idx:])
        if (root_resolved / cand).exists():
            return cand
    return cleaned.lstrip("./")


def parse_coverage_py_json(path: Path, repo_root: Path) -> dict[str, dict[int, bool]]:
    """Parse `coverage.py` JSON report (`files[rel].executed_lines` / `missing_lines`)."""
    data = json.loads(path.read_text(encoding="utf-8"))
    files_obj = data.get("files") if isinstance(data, dict) else {}
    out: dict[str, dict[int, bool]] = {}
    if not isinstance(files_obj, dict):
        return out
    for raw_rel, info in files_obj.items():
        if not isinstance(info, dict):
            continue
        rel = _normalize_cov_path(str(raw_rel), repo_root)
        if not rel:
            continue
        line_map = out.setdefault(rel, {})
        for ln in info.get("missing_lines") or ():
            if isinstance(ln, int):
                line_map[ln] = False
        for ln in info.get("executed_lines") or ():
            if isinstance(ln, int):
                line_map[ln] = True
    return out


def parse_lcov(path: Path, repo_root: Path) -> dict[str, dict[int, bool]]:
    """Parse JS/TS LCOV coverage report (`SF:` / `DA:<line>,<hits>`)."""
    out: dict[str, dict[int, bool]] = {}
    cur_rel = ""
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if line.startswith("SF:"):
            cur_rel = _normalize_cov_path(line[3:], repo_root)
            if cur_rel:
                out.setdefault(cur_rel, {})
        elif line.startswith("DA:") and cur_rel:
            parts = line[3:].split(",", 2)
            if len(parts) >= 2 and parts[0].isdigit():
                ln = int(parts[0])
                hits = int(parts[1]) if parts[1].isdigit() else 0
                prev = out[cur_rel].get(ln, False)
                out[cur_rel][ln] = prev or (hits > 0)
        elif line == "end_of_record":
            cur_rel = ""
    return out


def parse_go_coverprofile(path: Path, repo_root: Path) -> dict[str, dict[int, bool]]:
    """Parse Go coverprofile (`mode:` + `<file>:<sline>.<scol>,<eline>.<ecol> <stmts> <count>`)."""
    out: dict[str, dict[int, bool]] = {}
    block_re = re.compile(r"^(.+):(\d+)\.\d+,(\d+)\.\d+\s+\d+\s+(\d+)$")
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("mode:"):
            continue
        m = block_re.match(line)
        if not m:
            continue
        rel = _normalize_cov_path(m.group(1), repo_root)
        sline, eline, count = int(m.group(2)), int(m.group(3)), int(m.group(4))
        if not rel or eline < sline:
            continue
        line_map = out.setdefault(rel, {})
        hit = count > 0
        for ln in range(sline, eline + 1):
            line_map[ln] = line_map.get(ln, False) or hit
    return out


def parse_coverage_report(path: Path, repo_root: Path) -> dict[str, dict[int, bool]]:
    """Auto-detect and parse coverage.py JSON, LCOV, or Go coverprofile report."""
    text_head = path.read_text(encoding="utf-8", errors="replace").lstrip()[:64]
    low_name = path.name.lower()
    if low_name.endswith(".json") or text_head.startswith("{"):
        return parse_coverage_py_json(path, repo_root)
    if low_name.endswith(".info") or "lcov" in low_name or text_head.startswith(("TN:", "SF:")):
        return parse_lcov(path, repo_root)
    if text_head.startswith("mode:") or low_name.endswith((".out", ".coverprofile")):
        return parse_go_coverprofile(path, repo_root)
    raise ValueError(f"unsupported coverage report format: {path.name}")


def evaluate_diff_coverage(
    added_lines_by_file: dict[str, set[int]],
    coverage_map: dict[str, dict[int, bool]],
    *,
    min_pct: float,
) -> tuple[bool, str, dict[str, Any]]:
    """Compute covered/measurable percentage across changed non-test source lines."""
    measurable = 0
    covered = 0
    uncovered_by_file: dict[str, list[int]] = {}
    for rel, lines in sorted(added_lines_by_file.items()):
        if not _is_measurable_source(rel):
            continue
        cov_lines = coverage_map.get(rel)
        if not cov_lines:
            continue
        for ln in sorted(lines):
            if ln not in cov_lines:
                continue
            measurable += 1
            if cov_lines[ln]:
                covered += 1
            else:
                uncovered_by_file.setdefault(rel, []).append(ln)
    if measurable == 0:
        return True, "diff coverage: 0 measurable changed lines", {"measurable": 0, "covered": 0, "pct": None, "uncovered": {}}
    pct = round((covered / measurable) * 100.0, 2)
    stats = {"measurable": measurable, "covered": covered, "pct": pct, "uncovered": uncovered_by_file}
    if pct >= float(min_pct):
        return True, f"diff coverage: {pct:.1f}% ({covered}/{measurable} >= {float(min_pct):.1f}%)", stats
    sample = ", ".join(f"{f}:{lns[:3]}" for f, lns in list(uncovered_by_file.items())[:3])
    return False, f"diff coverage {pct:.1f}% ({covered}/{measurable}) below minimum {float(min_pct):.1f}% ({sample})", stats


def resolve_test_integrity_config(
    cfg: DevKitConfig,
    *,
    env: Mapping[str, str] | None = None,
) -> tuple[bool, float, str]:
    """Resolve `(require_integrity, min_diff_coverage_pct, coverage_report_path)` from config & env."""
    src = env if env is not None else os.environ
    p = (cfg.env_prefix or "AI_DEVKIT").upper().strip("_")
    prefixes = [f"{p}_"] if (p and p != "AI_DEVKIT") else []
    prefixes.append("AI_DEVKIT_")

    req_integrity = _is_truthy(getattr(cfg, "require_test_integrity", False)) or _is_truthy(
        cfg.gate_option("anti_cheat", "require_test_integrity", False)
    )
    if any(_is_truthy(src.get(f"{px}REQUIRE_TEST_INTEGRITY")) for px in prefixes):
        req_integrity = True

    min_pct = float(getattr(cfg, "min_diff_coverage_pct", 0.0) or 0.0)
    if min_pct <= 0.0:
        opt_min = cfg.gate_option("anti_cheat", "min_diff_coverage_pct", None)
        if opt_min is not None:
            min_pct = float(opt_min)
    for px in prefixes:
        raw = str(src.get(f"{px}MIN_DIFF_COVERAGE_PCT") or "").strip()
        if raw:
            try:
                min_pct = float(raw)
                break
            except ValueError:
                pass

    cov_path = str(getattr(cfg, "coverage_report_path", "") or "").strip()
    if not cov_path:
        cov_path = str(cfg.gate_option("anti_cheat", "coverage_report_path", "") or "").strip()
    for px in prefixes:
        raw = str(src.get(f"{px}COVERAGE_REPORT_PATH") or "").strip()
        if raw:
            cov_path = raw
            break

    return req_integrity, min_pct, cov_path
