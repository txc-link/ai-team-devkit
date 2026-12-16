"""Gate: Evolution ledger (`tools/evolution/ledger.jsonl`), AGENTS.md hierarchy & SSOT sync ratchet."""
from __future__ import annotations

import json
from pathlib import Path

from ..config import DevKitConfig

PRIVATE_PATH_MARKERS = ("~/.gemini/", "~/.agents/", "~/.claude/")


def check(cfg: DevKitConfig, *, write_baseline: bool = False) -> tuple[bool, str]:
    del write_baseline
    root = cfg.repo_root
    failures: list[str] = []

    root_agents = root / "AGENTS.md"
    agents_text = ""
    if not root_agents.is_file():
        failures.append("missing root AGENTS.md")
    else:
        agents_text = root_agents.read_text(encoding="utf-8", errors="ignore")
        lines = agents_text.splitlines()
        if len(lines) > cfg.max_root_agents_lines:
            failures.append(f"AGENTS.md has {len(lines)} lines (limit <= {cfg.max_root_agents_lines})")

    for rel in cfg.required_agents:
        fp = root / rel
        if not fp.is_file():
            failures.append(f"missing required agents contract: {rel}")
        else:
            txt = fp.read_text(encoding="utf-8", errors="ignore")
            for marker in PRIVATE_PATH_MARKERS:
                if marker in txt:
                    failures.append(f"{rel} leaks private home path {marker!r}")

    for rel in cfg.required_skills:
        fp = root / rel
        if not fp.is_file():
            failures.append(f"missing required skill: {rel}")
        else:
            txt = fp.read_text(encoding="utf-8", errors="ignore")
            for marker in PRIVATE_PATH_MARKERS:
                if marker in txt:
                    failures.append(f"{rel} leaks private home path {marker!r}")

    ledger = root / cfg.ledger_path
    if ledger.is_file():
        for lineno, raw in enumerate(ledger.read_text(encoding="utf-8").splitlines(), start=1):
            stripped = raw.strip()
            if not stripped:
                continue
            try:
                entry = json.loads(stripped)
            except json.JSONDecodeError as exc:
                failures.append(f"{cfg.ledger_path}:{lineno} invalid JSON: {exc}")
                continue
            defect_class = str(entry.get("defect_class") or "").strip()
            if not defect_class:
                failures.append(f"{cfg.ledger_path}:{lineno} missing defect_class")
            elif agents_text and f"`{defect_class}`" not in agents_text and defect_class not in agents_text:
                failures.append(f"{cfg.ledger_path}:{lineno} defect_class '{defect_class}' missing from AGENTS.md")
            for gp in entry.get("gate_paths") or []:
                if not (root / str(gp)).exists():
                    failures.append(f"{cfg.ledger_path}:{lineno} missing gate_path '{gp}'")

    if failures:
        return False, "; ".join(failures[:8])
    return True, "PASS: AGENTS.md hierarchy, skills & evolution ledger synchronized"
