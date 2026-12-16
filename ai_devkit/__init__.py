"""ai-team-devkit: Reusable Team AI Engineering Workflow Toolkit."""
from __future__ import annotations

__version__ = "1.0.0"

from .config import DevKitConfig, load_config

__all__ = ["DevKitConfig", "__version__", "load_config"]
