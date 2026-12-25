#!/usr/bin/env python3
"""Cross-platform CLI entry point for read-only PA Research documentation validation."""

from __future__ import annotations

from pathlib import Path
import sys

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from pa_research_backtest.docs_validator import main  # noqa: E402


if __name__ == "__main__":
    raise SystemExit(main())
