"""Allow running `python -m ai_devkit` directly without installing console scripts."""
from __future__ import annotations

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
