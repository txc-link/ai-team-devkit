"""Pluggable shrink-only mechanical ratchet gates with `[AGENT_REPAIR]` output."""
from __future__ import annotations

from .engine import GATE_REGISTRY, format_gate_output, run_gates

__all__ = ["GATE_REGISTRY", "format_gate_output", "run_gates"]
