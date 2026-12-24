"""Pre-dispatch call-rate and USD budget circuit breaker (pure stdlib, fail-closed)."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
import json
import math
import os
from pathlib import Path
import sys
import tempfile
import time
from typing import Any, Iterator, Mapping

from ..config import DevKitConfig
from .contracts import DispatchResult, TaskSpec

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None  # type: ignore[assignment]

DEFAULT_BUDGET_STATE_PATH = ".ai-devkit/budget-state.json"
VALID_FALLBACK_MODES = frozenset({"block", "escalate_human", "degrade"})
_HOUR_S, _DAY_S, _MAX_EVENTS = 3600.0, 86400.0, 10000
_LIMIT_KEYS = frozenset({"max_calls_per_hour", "max_calls_per_day", "max_usd_per_day"})
_ROOT_KEYS = _LIMIT_KEYS | {"enabled", "fallback_mode", "state_path", "summary_path", "workspace", "bots"}


@dataclass(frozen=True)
class BudgetLimits:
    max_calls_per_hour: int | None = None
    max_calls_per_day: int | None = None
    max_usd_per_day: float | None = None


@dataclass(frozen=True)
class BudgetPolicy:
    enabled: bool = True
    fallback_mode: str = "block"
    state_path: Path | None = None
    summary_path: Path | None = None
    workspace: BudgetLimits = field(default_factory=BudgetLimits)
    bots: dict[str, BudgetLimits] = field(default_factory=dict)


@dataclass(frozen=True)
class BudgetDecision:
    allowed: bool
    reason: str
    scope: str = ""
    detail: str = ""
    fallback_mode: str = "block"
    usage: dict[str, Any] = field(default_factory=dict)
    limits: dict[str, Any] = field(default_factory=dict)


def _opt_nonneg_int(raw: Any, label: str) -> int | None:
    if raw is None: return None
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0: raise ValueError(f"{label} must be a non-negative integer")
    return raw
def _opt_nonneg_float(raw: Any, label: str) -> float | None:
    if raw is None: return None
    if isinstance(raw, bool) or not isinstance(raw, (int, float)): raise ValueError(f"{label} must be a finite non-negative number")
    val = float(raw)
    if not math.isfinite(val) or val < 0.0: raise ValueError(f"{label} must be a finite non-negative number")
    return val


def _parse_limits(raw: Mapping[str, Any], prefix: str) -> BudgetLimits:
    bad = sorted({str(k) for k in raw} - _LIMIT_KEYS)
    if bad: raise ValueError(f"{prefix} unknown key(s): {', '.join(bad)}")
    return BudgetLimits(
        max_calls_per_hour=_opt_nonneg_int(raw.get("max_calls_per_hour"), f"{prefix}.max_calls_per_hour"),
        max_calls_per_day=_opt_nonneg_int(raw.get("max_calls_per_day"), f"{prefix}.max_calls_per_day"),
        max_usd_per_day=_opt_nonneg_float(raw.get("max_usd_per_day"), f"{prefix}.max_usd_per_day"),
    )


def _confine_rel_path(raw: str, repo_root: Path, label: str) -> Path:
    text = raw.strip().replace("\\", "/")
    rel = Path(text)
    if not text or rel.is_absolute() or ".." in rel.parts or (len(text) >= 2 and text[1] == ":"):
        raise ValueError(f"{label} must be a safe relative path inside repo_root")
    root = repo_root.resolve()
    target = (root / rel).resolve()
    if not target.is_relative_to(root):
        raise ValueError(f"{label} escapes repo_root")
    return target


def parse_budget_policy(raw_cfg: Any, repo_root: Path) -> BudgetPolicy:
    """Validate `orchestration.budget` config fail-closed into a typed `BudgetPolicy`."""
    if not isinstance(raw_cfg, Mapping) or "_invalid_root" in raw_cfg:
        raise ValueError("orchestration.budget must be a mapping")
    bad_root = sorted({str(k) for k in raw_cfg} - _ROOT_KEYS)
    if bad_root: raise ValueError(f"orchestration.budget unknown key(s): {', '.join(bad_root)}")
    raw_en = raw_cfg.get("enabled")
    if raw_en is None:
        enabled = True
    elif isinstance(raw_en, bool):
        enabled = raw_en
    else:
        raise ValueError("orchestration.budget.enabled must be a boolean")
    mode = str(raw_cfg.get("fallback_mode") or "block").strip().lower()
    if mode not in VALID_FALLBACK_MODES:
        raise ValueError(f"orchestration.budget.fallback_mode invalid: {mode!r}")
    raw_state = raw_cfg.get("state_path")
    if raw_state is not None and not isinstance(raw_state, str):
        raise ValueError("orchestration.budget.state_path must be a string")
    state_p = _confine_rel_path(raw_state if raw_state else DEFAULT_BUDGET_STATE_PATH, repo_root, "state_path")
    raw_sum = raw_cfg.get("summary_path")
    if raw_sum is not None and not isinstance(raw_sum, str):
        raise ValueError("orchestration.budget.summary_path must be a string")
    sum_p = _confine_rel_path(raw_sum, repo_root, "summary_path") if (raw_sum and raw_sum.strip()) else None
    raw_ws = raw_cfg.get("workspace")
    if raw_ws is not None and not isinstance(raw_ws, Mapping):
        raise ValueError("orchestration.budget.workspace must be a mapping")
    ws_src = {**{k: raw_cfg.get(k) for k in _LIMIT_KEYS}, **({k: v for k, v in raw_ws.items() if v is not None} if isinstance(raw_ws, Mapping) else {})}
    if isinstance(raw_ws, Mapping) and (bad_ws := sorted({str(k) for k in raw_ws} - _LIMIT_KEYS)):
        raise ValueError(f"workspace unknown key(s): {', '.join(bad_ws)}")
    ws_limits = _parse_limits(ws_src, "workspace")
    raw_bots = raw_cfg.get("bots")
    if raw_bots is not None and not isinstance(raw_bots, Mapping):
        raise ValueError("orchestration.budget.bots must be a mapping")
    bots: dict[str, BudgetLimits] = {}
    for bname, bval in (raw_bots or {}).items():
        key = str(bname or "").strip().lower()
        if not key or not isinstance(bval, Mapping):
            raise ValueError(f"orchestration.budget.bots[{bname!r}] must be a non-empty key mapping")
        bots[key] = _parse_limits(bval, f"bots.{key}")
    return BudgetPolicy(enabled=enabled, fallback_mode=mode, state_path=state_p, summary_path=sum_p, workspace=ws_limits, bots=bots)


def _norm_ts_list(raw: Any, label: str) -> list[float]:
    if not isinstance(raw, list):
        raise ValueError(f"budget state {label} must be a list")
    out: list[float] = []
    for item in raw:
        val = _opt_nonneg_float(item, f"state.{label}[]")
        if val is None:
            raise ValueError(f"budget state {label} contains null")
        out.append(val)
    return out


def _read_state(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"workspace": [], "bots": {}}
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("budget state root must be a JSON object")
    ws = _norm_ts_list(data.get("workspace", []), "workspace")
    raw_bots = data.get("bots", {})
    if not isinstance(raw_bots, dict):
        raise ValueError("budget state bots must be a JSON object")
    bots = {str(k).strip().lower(): _norm_ts_list(v, f"bots.{k}") for k, v in raw_bots.items()}
    return {"workspace": ws, "bots": bots}


def _read_summary(path: Path) -> tuple[float | None, dict[str, float]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("summary must be a JSON object")
    raw_ws = data.get("workspace_usd_today") if data.get("workspace_usd_today") is not None else data.get("total_cost_usd")
    ws_usd = _opt_nonneg_float(raw_ws, "workspace_usd_today")
    raw_bots = data.get("bots")
    bot_usd: dict[str, float] = {}
    if raw_bots is not None:
        if not isinstance(raw_bots, dict):
            raise ValueError("summary.bots must be a JSON object")
        for bname, bval in raw_bots.items():
            key = str(bname or "").strip().lower()
            raw_u = bval.get("usd_today") if isinstance(bval, Mapping) else bval
            val = _opt_nonneg_float(raw_u, f"summary.bots.{key}")
            if val is None:
                raise ValueError(f"summary.bots.{key} missing usd_today")
            bot_usd[key] = val
    return ws_usd, bot_usd


def _check_scope(scope: str, limits: BudgetLimits, calls_h: int, calls_d: int, usd_d: float | None, mode: str) -> BudgetDecision | None:
    usage = {"calls_last_hour": calls_h, "calls_last_day": calls_d, "usd_today": usd_d}
    lim_d = {"max_calls_per_hour": limits.max_calls_per_hour, "max_calls_per_day": limits.max_calls_per_day, "max_usd_per_day": limits.max_usd_per_day}
    if limits.max_calls_per_hour is not None and calls_h >= limits.max_calls_per_hour:
        return BudgetDecision(False, "budget_exceeded", scope, f"{scope} hourly calls {calls_h} >= {limits.max_calls_per_hour}", mode, usage, lim_d)
    if limits.max_calls_per_day is not None and calls_d >= limits.max_calls_per_day:
        return BudgetDecision(False, "budget_exceeded", scope, f"{scope} daily calls {calls_d} >= {limits.max_calls_per_day}", mode, usage, lim_d)
    if limits.max_usd_per_day is not None and usd_d is not None and usd_d >= limits.max_usd_per_day:
        return BudgetDecision(False, "budget_exceeded", scope, f"{scope} daily USD {usd_d} >= {limits.max_usd_per_day}", mode, usage, lim_d)
    return None


def evaluate_dispatch_budget(
    cfg: DevKitConfig,
    task: TaskSpec,
    *,
    now: float | None = None,
    env: Mapping[str, str] | None = None,
) -> BudgetDecision:
    """Evaluate workspace & per-bot call/USD budgets before dispatch without side effects."""
    raw_cfg = getattr(cfg, "orchestration_budget", None)
    if not raw_cfg:
        return BudgetDecision(True, "unconfigured")
    try:
        policy = parse_budget_policy(raw_cfg, cfg.repo_root)
    except ValueError as exc:
        return BudgetDecision(False, "budget_config_invalid", "config", str(exc))
    if not policy.enabled:
        return BudgetDecision(True, "disabled", fallback_mode=policy.fallback_mode)
    assert policy.state_path is not None
    try:
        state = _read_state(policy.state_path)
    except (OSError, ValueError) as exc:
        return BudgetDecision(False, "budget_state_corrupt", "state", str(exc), policy.fallback_mode)

    agent = str(task.agent or "").strip().lower()
    bot_lim = policy.bots.get(agent)
    src = env if env is not None else os.environ
    env_sum = str(src.get("AI_DEVKIT_BUDGET_SUMMARY_PATH") or "").strip()
    if env_sum and ".." in Path(env_sum).parts:
        return BudgetDecision(False, "budget_summary_unavailable", "summary", "summary path traversal forbidden", policy.fallback_mode)
    eff_sum = Path(env_sum) if env_sum else policy.summary_path
    need_usd = (policy.workspace.max_usd_per_day is not None) or (bot_lim is not None and bot_lim.max_usd_per_day is not None)
    ws_usd: float | None = None
    bot_usd: dict[str, float] = {}
    if eff_sum is not None or need_usd:
        if eff_sum is None or not eff_sum.is_file():
            return BudgetDecision(False, "budget_summary_unavailable", "summary", "budget summary file missing", policy.fallback_mode)
        try:
            ws_usd, bot_usd = _read_summary(eff_sum)
        except (OSError, ValueError) as exc:
            return BudgetDecision(False, "budget_summary_unavailable", "summary", str(exc), policy.fallback_mode)
        if policy.workspace.max_usd_per_day is not None and ws_usd is None:
            return BudgetDecision(False, "budget_summary_unavailable", "summary", "workspace_usd_today missing", policy.fallback_mode)

    ts = float(time.time() if now is None else now)
    ws_h = sum(1 for t in state["workspace"] if t >= ts - _HOUR_S)
    ws_d = sum(1 for t in state["workspace"] if t >= ts - _DAY_S)
    ws_blk = _check_scope("workspace", policy.workspace, ws_h, ws_d, ws_usd, policy.fallback_mode)
    if ws_blk is not None:
        return ws_blk
    if bot_lim is not None:
        if bot_lim.max_usd_per_day is not None and agent not in bot_usd:
            return BudgetDecision(False, "budget_summary_unavailable", f"bot:{agent}", f"summary missing bots.{agent} usd_today", policy.fallback_mode)
        b_ev = state["bots"].get(agent, [])
        b_h, b_d = sum(1 for t in b_ev if t >= ts - _HOUR_S), sum(1 for t in b_ev if t >= ts - _DAY_S)
        b_blk = _check_scope(f"bot:{agent}", bot_lim, b_h, b_d, bot_usd.get(agent), policy.fallback_mode)
        if b_blk is not None:
            return b_blk
    return BudgetDecision(True, "ok", "workspace", fallback_mode=policy.fallback_mode, usage={"calls_last_hour": ws_h, "calls_last_day": ws_d, "usd_today": ws_usd})


@contextmanager
def _lock_state(path: Path) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path.with_suffix(path.suffix + ".lock"), os.O_CREAT | os.O_RDWR, 0o600)
    if hasattr(os, "fchmod"): os.fchmod(fd, 0o600)
    with os.fdopen(fd, "a+", encoding="utf-8") as fh:
        if fcntl is not None: fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try: yield
        finally:
            if fcntl is not None: fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def record_dispatch_usage(
    cfg: DevKitConfig,
    task: TaskSpec,
    *,
    now: float | None = None,
) -> dict[str, Any]:
    """Atomically record a successful dispatch timestamp (`0o600`), pruning events >24h."""
    raw_cfg = getattr(cfg, "orchestration_budget", None)
    if not raw_cfg:
        return {"ok": True, "action": "skipped"}
    policy = parse_budget_policy(raw_cfg, cfg.repo_root)
    if not policy.enabled:
        return {"ok": True, "action": "skipped"}
    assert policy.state_path is not None
    ts = float(time.time() if now is None else now)
    cutoff = ts - _DAY_S
    agent = str(task.agent or "").strip().lower()
    with _lock_state(policy.state_path):
        state = _read_state(policy.state_path)
        state["workspace"] = [t for t in state["workspace"] if t >= cutoff][-(_MAX_EVENTS - 1):] + [ts]
        pruned_bots = {k: kept for k, v in state["bots"].items() if (kept := [t for t in v if t >= cutoff][-(_MAX_EVENTS - 1):])}
        if agent: pruned_bots[agent] = pruned_bots.get(agent, []) + [ts]
        state["bots"] = pruned_bots
        fd, tmp = tempfile.mkstemp(prefix=".budget.", dir=str(policy.state_path.parent))
        try:
            if hasattr(os, "fchmod"):
                os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(state, fh, sort_keys=True)
            os.replace(tmp, policy.state_path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
    return {"ok": True, "action": "recorded", "state_path": str(policy.state_path)}


class BudgetGuardedAdapter:
    """OrchestrationAdapter wrapper enforcing pre-dispatch `orchestration.budget` fail-closed."""

    def __init__(self, inner: Any, cfg: DevKitConfig, *, env: Mapping[str, str] | None = None) -> None:
        self.inner = inner
        self.cfg = cfg
        self.env = dict(env) if env is not None else None
        self.backend_name = str(getattr(inner, "backend_name", "unknown"))

    def submit(self, task: TaskSpec) -> DispatchResult:
        dec = evaluate_dispatch_budget(self.cfg, task, env=self.env)
        if not dec.allowed:
            return DispatchResult(False, self.backend_name, "blocked", external_id=task.task_id, status=dec.reason, detail=dec.detail)
        res = self.inner.submit(task)
        if res.ok:
            try:
                record_dispatch_usage(self.cfg, task)
            except (OSError, ValueError) as exc:
                print(f"[budget-guard] WARN: failed to record usage ({exc})", file=sys.stderr)
        return res

    def observe(self, external_id: str) -> DispatchResult: return self.inner.observe(external_id)
    def steer(self, external_id: str, note: str) -> DispatchResult: return self.inner.steer(external_id, note)
    def cancel(self, external_id: str) -> DispatchResult: return self.inner.cancel(external_id)
