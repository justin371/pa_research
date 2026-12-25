#!/usr/bin/env python3
"""CLI wrapper for read-only comparison of two frozen external-human PA H/L records."""

from __future__ import annotations

from pathlib import Path
import sys

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from pa_research_expert.comparator import *  # noqa: E402, F401, F403
from pa_research_expert.comparator import main  # noqa: E402


if __name__ == "__main__":
    sys.exit(main())
