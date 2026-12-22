"""Structured, deduplicated Evolution Ledger CLI helper (`ai-devkit evolution record/list`).

Keeps `tools/evolution/ledger.jsonl` and `AGENTS.md`'s Rule-to-Enforcement Table atomically
synchronized so `evolution_sync` passes immediately after recording review-intercepted defects.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
from pathlib import Path
import re
from typing import Any, Iterable, Mapping

from .config import DevKitConfig

VALID_ENFORCEMENT_LEVELS: tuple[str, ...] = ("E1", "E2", "E3", "E4", "E5")
RULE_TABLE_HEADER = "## Rule-to-Enforcement Table"
_DEFECT_CLASS_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*$")
_EVO_ID_RE = re.compile(r"^EVO-(\d+)$", re.I)


def normalize_defect_class(raw: str) -> str:
    """Normalize a defect class label into lowercase kebab-case and validate it."""
    norm = re.sub(r"[\s_]+", "-", str(raw or "").strip().lower())
    norm = re.sub(r"-{2,}", "-", norm).strip("-")
    if not norm or not _DEFECT_CLASS_RE.fullmatch(norm):
        raise ValueError(
            f"Invalid defect_class {raw!r}; expected lowercase alphanumeric/dot/underscore/hyphen token"
        )
    return norm


def _norm_text(raw: str) -> str:
    return " ".join(str(raw or "").strip().lower().split())


def _normalize_gate_paths(gate_paths: Iterable[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for raw in gate_paths:
        cleaned = str(raw or "").strip().replace("\\", "/")
        if not cleaned or cleaned in seen:
            continue
        seen.add(cleaned)
        out.append(cleaned)
    return out


def compute_defect_fingerprint(
    *,
    defect_class: str,
    summary: str,
    gate_paths: Iterable[str] = (),
    pr_ref: str = "",
    work_item: str = "",
) -> str:
    """Return deterministic 16-char SHA-256 fingerprint for structured defect deduplication."""
    payload = {
        "defect_class": normalize_defect_class(defect_class),
        "summary": _norm_text(summary),
        "gate_paths": sorted(_normalize_gate_paths(gate_paths)),
        "pr_ref": str(pr_ref or "").strip().lower(),
        "work_item": str(work_item or "").strip().upper(),
    }
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def load_ledger_entries(ledger_path: Path) -> list[dict[str, Any]]:
    """Load all non-empty JSONL objects from `ledger_path`."""
    if not ledger_path.is_file():
        return []
    entries: list[dict[str, Any]] = []
    for lineno, raw in enumerate(ledger_path.read_text(encoding="utf-8").splitlines(), start=1):
        stripped = raw.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{ledger_path}:{lineno} invalid JSON: {exc}") from exc
        if not isinstance(obj, dict):
            raise ValueError(f"{ledger_path}:{lineno} expected JSON object")
        entries.append(obj)
    return entries


def next_evolution_id(entries: Iterable[Mapping[str, Any]], prefix: str = "EVO") -> str:
    """Compute the next sequential `<PREFIX>-NNN` ID from existing ledger entries."""
    max_num = 0
    for entry in entries:
        match = _EVO_ID_RE.match(str(entry.get("id") or "").strip())
        if match:
            max_num = max(max_num, int(match.group(1)))
    return f"{prefix}-{max_num + 1:03d}"


def _escape_md_cell(text: str) -> str:
    collapsed = " ".join(str(text or "").replace("\r", " ").replace("\n", " ").split())
    return collapsed.replace("|", r"\|")


def sync_agents_rule_table(
    cfg: DevKitConfig,
    *,
    defect_class: str,
    rule_text: str,
    gate_paths: list[str],
    level: str,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Ensure `defect_class` is registered in `AGENTS.md` Rule-to-Enforcement Table."""
    agents_file = cfg.repo_root / "AGENTS.md"
    if not agents_file.is_file():
        return {"ok": False, "status": "missing_agents_md", "error": "AGENTS.md not found"}
    original = agents_file.read_text(encoding="utf-8")
    if f"`{defect_class}`" in original or defect_class in original:
        return {"ok": True, "status": "already_present"}

    enforced_by = ", ".join(f"`{p}`" for p in gate_paths) if gate_paths else "`.ai-devkit.yml`"
    row = f"| `{defect_class}` | {_escape_md_cell(rule_text)} | {enforced_by} | `{level}` |"
    lines = original.splitlines()

    hdr_idx = next((idx for idx, ln in enumerate(lines) if ln.strip() == RULE_TABLE_HEADER), -1)
    if hdr_idx >= 0:
        section_end = len(lines)
        for idx in range(hdr_idx + 1, len(lines)):
            if lines[idx].startswith("## "):
                section_end = idx
                break
        last_table_idx = -1
        for idx in range(hdr_idx + 1, section_end):
            if lines[idx].strip().startswith("|"):
                last_table_idx = idx
        if last_table_idx >= 0:
            new_lines = [*lines[: last_table_idx + 1], row, *lines[last_table_idx + 1 :]]
        else:
            table_block = [
                "",
                "| Defect Class | Invariant / Rule | Enforced By | Level |",
                "| :--- | :--- | :--- | :--- |",
                row,
            ]
            new_lines = [*lines[: hdr_idx + 1], *table_block, *lines[hdr_idx + 1 :]]
    else:
        new_lines = [
            *lines,
            "",
            RULE_TABLE_HEADER,
            "",
            f"Keep synchronized with `{cfg.ledger_path}`.",
            "",
            "| Defect Class | Invariant / Rule | Enforced By | Level |",
            "| :--- | :--- | :--- | :--- |",
            row,
        ]

    if len(new_lines) > cfg.max_root_agents_lines:
        return {
            "ok": False,
            "status": "exceeds_line_limit",
            "lines": len(new_lines),
            "limit": cfg.max_root_agents_lines,
            "error": f"AGENTS.md would reach {len(new_lines)} lines (limit <= {cfg.max_root_agents_lines})",
        }
    if dry_run:
        return {"ok": True, "status": "would_sync", "row": row, "lines": len(new_lines)}
    agents_file.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
    return {"ok": True, "status": "synced", "row": row, "lines": len(new_lines)}


def _find_duplicate_entry(
    entries: list[dict[str, Any]],
    *,
    entry_id: str,
    defect_class: str,
    summary: str,
    fingerprint: str,
    pr_ref: str,
    dedup_by: str,
) -> dict[str, Any] | None:
    id_low = entry_id.strip().lower()
    norm_sum = _norm_text(summary)
    pr_low = pr_ref.strip().lower()
    for existing in entries:
        ex_id = str(existing.get("id") or "").strip().lower()
        ex_cls = str(existing.get("defect_class") or "").strip().lower()
        if id_low and ex_id == id_low:
            return existing
        if dedup_by == "class" and ex_cls == defect_class:
            return existing
        if fingerprint and str(existing.get("fingerprint") or "").strip() == fingerprint:
            return existing
        if ex_cls == defect_class and _norm_text(str(existing.get("summary") or "")) == norm_sum:
            return existing
        if pr_low and ex_cls == defect_class and str(existing.get("pr_ref") or "").strip().lower() == pr_low:
            return existing
    return None


def record_evolution_entry(
    cfg: DevKitConfig,
    *,
    defect_class: str,
    summary: str,
    level: str = "E2",
    gate_paths: Iterable[str] = (),
    rule_text: str = "",
    source: str = "review-intercept",
    pr_ref: str = "",
    work_item: str = "",
    author_model: str = "",
    reviewer: str = "",
    entry_id: str = "",
    dedup_by: str = "defect",
    sync_agents: bool = True,
    allow_missing_paths: bool = False,
    dry_run: bool = False,
    timestamp: str = "",
) -> dict[str, Any]:
    """Deduplicate and append a structured evolution record to `ledger.jsonl` (+ `AGENTS.md`)."""
    norm_class = normalize_defect_class(defect_class)
    clean_summary = str(summary or "").strip()
    if not clean_summary:
        return {"ok": False, "error": "summary cannot be empty"}
    norm_level = str(level or "E2").strip().upper()
    if norm_level not in VALID_ENFORCEMENT_LEVELS:
        return {"ok": False, "error": f"invalid level {level!r}; expected one of {VALID_ENFORCEMENT_LEVELS}"}
    if dedup_by not in ("defect", "class"):
        return {"ok": False, "error": f"invalid dedup_by {dedup_by!r}; expected 'defect' or 'class'"}

    clean_paths = _normalize_gate_paths(gate_paths)
    if not allow_missing_paths:
        missing = [gp for gp in clean_paths if not (cfg.repo_root / gp).exists()]
        if missing:
            return {"ok": False, "error": f"missing gate_path(s): {', '.join(missing)}"}

    ledger_file = cfg.repo_root / cfg.ledger_path
    try:
        entries = load_ledger_entries(ledger_file)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}

    fp = compute_defect_fingerprint(
        defect_class=norm_class,
        summary=clean_summary,
        gate_paths=clean_paths,
        pr_ref=pr_ref,
        work_item=work_item,
    )
    eff_rule = str(rule_text or clean_summary).strip()
    dup = _find_duplicate_entry(
        entries,
        entry_id=entry_id,
        defect_class=norm_class,
        summary=clean_summary,
        fingerprint=fp,
        pr_ref=pr_ref,
        dedup_by=dedup_by,
    )
    if dup is not None:
        agents_res: dict[str, Any] = {"ok": True, "status": "skipped"}
        if sync_agents:
            agents_res = sync_agents_rule_table(
                cfg,
                defect_class=norm_class,
                rule_text=eff_rule,
                gate_paths=clean_paths or list(dup.get("gate_paths") or []),
                level=norm_level,
                dry_run=dry_run,
            )
        return {
            "ok": bool(agents_res.get("ok", True)),
            "action": "deduplicated",
            "dry_run": dry_run,
            "ledger_path": cfg.ledger_path,
            "entry": dup,
            "agents_sync": agents_res,
        }

    entry: dict[str, Any] = {
        "id": str(entry_id or "").strip() or next_evolution_id(entries),
        "date": str(timestamp or "").strip() or dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "defect_class": norm_class,
        "level": norm_level,
        "gate_paths": clean_paths,
        "summary": clean_summary,
        "source": str(source or "review-intercept").strip() or "review-intercept",
        "fingerprint": fp,
    }
    for key, val in (
        ("pr_ref", pr_ref),
        ("work_item", work_item),
        ("author_model", author_model),
        ("reviewer", reviewer),
    ):
        cleaned = str(val or "").strip()
        if cleaned:
            entry[key] = cleaned

    # Pre-validate AGENTS.md update before appending to ledger.jsonl so failures remain atomic.
    agents_res = {"ok": True, "status": "skipped"}
    if sync_agents:
        precheck = sync_agents_rule_table(
            cfg,
            defect_class=norm_class,
            rule_text=eff_rule,
            gate_paths=clean_paths,
            level=norm_level,
            dry_run=True,
        )
        if not precheck.get("ok"):
            return {
                "ok": False,
                "action": "aborted",
                "dry_run": dry_run,
                "ledger_path": cfg.ledger_path,
                "error": str(precheck.get("error") or precheck.get("status") or "AGENTS.md sync failed"),
                "agents_sync": precheck,
            }
        agents_res = precheck

    if not dry_run:
        ledger_file.parent.mkdir(parents=True, exist_ok=True)
        existing_bytes = ledger_file.read_text(encoding="utf-8") if ledger_file.is_file() else ""
        prefix_nl = "\n" if (existing_bytes and not existing_bytes.endswith("\n")) else ""
        with ledger_file.open("a", encoding="utf-8") as fh:
            fh.write(prefix_nl + json.dumps(entry, ensure_ascii=False) + "\n")
        if sync_agents:
            agents_res = sync_agents_rule_table(
                cfg,
                defect_class=norm_class,
                rule_text=eff_rule,
                gate_paths=clean_paths,
                level=norm_level,
                dry_run=False,
            )

    return {
        "ok": True,
        "action": "would_record" if dry_run else "recorded",
        "dry_run": dry_run,
        "ledger_path": cfg.ledger_path,
        "entry": entry,
        "agents_sync": agents_res,
    }


def list_evolution_entries(cfg: DevKitConfig) -> dict[str, Any]:
    """Return all recorded evolution entries for `cfg`."""
    entries = load_ledger_entries(cfg.repo_root / cfg.ledger_path)
    return {"ledger_path": cfg.ledger_path, "count": len(entries), "entries": entries}
