"""Launcher for ``hermes -z`` that waits for MCP discovery before the snapshot.

Hermes starts MCP discovery on a *background* thread. The interactive CLI joins
it inside ``cli.get_tool_definitions`` before the first tool snapshot, but the
one-shot path (``hermes_cli.oneshot``) calls ``model_tools.get_tool_definitions``
directly and never joins. With a stdio MCP server that takes a moment to spawn
(a Docker container, here), the agent's first — and only — turn is built with an
empty tool list, so the model truthfully reports it has no tools.

This launcher adds exactly the join the interactive path already performs. It
does not patch Hermes, change the tool surface, or alter any scoring semantics:
``--toolsets`` still decides what the agent may use.

Usage (same argv as the ``hermes`` console script)::

    python -m adapters.common.hermes_oneshot -z "<prompt>" --toolsets benchv8 ...
"""

from __future__ import annotations

import os
import sys


def _install_discovery_join() -> None:
    import model_tools
    from hermes_cli.mcp_startup import wait_for_mcp_discovery

    bound = float(os.environ.get("ADAPTER_HERMES_MCP_WAIT", "120"))
    original = model_tools.get_tool_definitions

    def get_tool_definitions(*args, **kwargs):
        # Mirrors cli.py:get_tool_definitions — no-op when nothing is pending.
        wait_for_mcp_discovery(timeout=bound)
        return original(*args, **kwargs)

    model_tools.get_tool_definitions = get_tool_definitions


def main() -> None:
    _install_discovery_join()
    from hermes_cli.main import main as hermes_main

    hermes_main()


if __name__ == "__main__":
    sys.exit(main())