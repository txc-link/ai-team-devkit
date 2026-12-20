"""Gate: Evolution ledger (`tools/evolution/ledger.jsonl`), AGENTS.md hierarchy & SSOT sync ratchet."""
from __future__ import annotations

import json

from ..config import DevKitConfig

PRIVATE_PATH_MARKERS = ("~/.gemini/", "~/.agents/", "~/.claude/")


def check(cfg: DevKitConfig, *, write_baseline: bool = False) -> tuple[bool, str]:
    del write_baseline
    root = cfg.repo_root
    critical_failures: list[str] = []
    other_failures: list[str] = []

    root_agents = root / "AGENTS.md"
    agents_text = ""
    if not root_agents.is_file():
        critical_failures.append("missing root AGENTS.md")
    else:
        agents_text = root_agents.read_text(encoding="utf-8", errors="ignore")
        lines = agents_text.splitlines()
        if len(lines) > cfg.max_root_agents_lines:
            critical_failures.append(f"AGENTS.md has {len(lines)} lines (limit <= {cfg.max_root_agents_lines})")
        for marker in PRIVATE_PATH_MARKERS:
            if marker in agents_text:
                critical_failures.append(f"AGENTS.md leaks private home path {marker!r}")

    for rel in cfg.required_agents:
        if rel == "AGENTS.md":
            continue
        fp = root / rel
        if not fp.is_file():
            other_failures.append(f"missing required agents contract: {rel}")
        else:
            txt = fp.read_text(encoding="utf-8", errors="ignore")
            for marker in PRIVATE_PATH_MARKERS:
                if marker in txt:
                    other_failures.append(f"{rel} leaks private home path {marker!r}")

    for rel in cfg.required_skills:
        fp = root / rel
        if not fp.is_file():
            other_failures.append(f"missing required skill: {rel}")
        else:
            txt = fp.read_text(encoding="utf-8", errors="ignore")
            for marker in PRIVATE_PATH_MARKERS:
                if marker in txt:
                    other_failures.append(f"{rel} leaks private home path {marker!r}")

    raw_gi = cfg.gate_option("evolution_sync", "required_gitignore", [])
    req_gi = [str(x).strip() for x in raw_gi if str(x).strip()] if isinstance(raw_gi, (list, tuple)) else []
    if req_gi:
        gitignore = root / ".gitignore"
        gi_lines = (
            {ln.strip() for ln in gitignore.read_text(encoding="utf-8", errors="ignore").splitlines()}
            if gitignore.is_file()
            else set()
        )
        for entry in req_gi:
            if entry not in gi_lines:
                other_failures.append(f".gitignore missing required entry: {entry}")

    require_non_empty = bool(cfg.gate_option("evolution_sync", "require_non_empty_ledger", False))
    ledger = root / cfg.ledger_path
    if not ledger.is_file():
        if require_non_empty:
            critical_failures.append(f"missing required ledger: {cfg.ledger_path}")
    else:
        entries = 0
        for lineno, raw in enumerate(ledger.read_text(encoding="utf-8").splitlines(), start=1):
            stripped = raw.strip()
            if not stripped:
                continue
            entries += 1
            try:
                entry = json.loads(stripped)
            except json.JSONDecodeError as exc:
                critical_failures.append(f"{cfg.ledger_path}:{lineno} invalid JSON: {exc}")
                continue
            defect_class = str(entry.get("defect_class") or "").strip()
            if not defect_class:
                critical_failures.append(f"{cfg.ledger_path}:{lineno} missing defect_class")
            elif agents_text and f"`{defect_class}`" not in agents_text and defect_class not in agents_text:
                critical_failures.append(f"{cfg.ledger_path}:{lineno} defect_class '{defect_class}' missing from AGENTS.md")
            for gp in entry.get("gate_paths") or []:
                if not (root / str(gp)).exists():
                    critical_failures.append(f"{cfg.ledger_path}:{lineno} missing gate_path '{gp}'")
        if require_non_empty and entries == 0:
            critical_failures.append(f"{cfg.ledger_path} contains 0 entries")

    failures = [*critical_failures, *other_failures]
    if failures:
        limit = 16
        shown = failures[:limit]
        summary = "; ".join(shown)
        if len(failures) > limit:
            summary += f" (+{len(failures) - limit} more)"
        return False, summary
    return True, "PASS: AGENTS.md hierarchy, skills & evolution ledger synchronized"
