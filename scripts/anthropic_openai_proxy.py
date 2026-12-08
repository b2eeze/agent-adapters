#!/usr/bin/env python3
"""Standalone entry point for the adapter LLM proxy.

The implementation lives in ``adapters/common/llm_proxy.py`` (importable by the
adapters, which start one proxy subprocess per evaluation run). This script is
kept as the historical CLI: default port 15730, thinking pass-through. Point
Claude Code / Hermes at ``http://127.0.0.1:15730`` (Anthropic or OpenAI wire
protocol both supported). See ``--help`` for thinking / round-budget flags.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from adapters.common.llm_proxy import main  # noqa: E402

if __name__ == "__main__":
    main(default_port=15730)