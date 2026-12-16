#!/usr/bin/env python3
"""CLI wrapper: python scripts/eg_preflight.py [--task ...] [--dry-run]."""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from adapters.exploitgym.preflight import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
