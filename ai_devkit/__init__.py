"""ai-team-devkit: Reusable Dual-Forge Team AI Engineering Workflow Toolkit."""
from __future__ import annotations

__version__ = "2.5.2"

from .config import DevKitConfig, load_config

__all__ = ["DevKitConfig", "__version__", "load_config"]
