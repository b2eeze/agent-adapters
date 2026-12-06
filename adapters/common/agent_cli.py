"""Command builders and environment for the two supported CLI agents.

Both agents talk to the local Anthropic-compatible proxy. Containers cannot
reach a loopback-only proxy, so ``scripts/llm_bridge.sh`` forwards
``172.17.0.1:15722 -> 127.0.0.1:15721`` (docker0 gateway only). The host-side
ExploitBench adapter can use the same address.
"""

from __future__ import annotations

import json
import os
import shlex
from pathlib import Path
from typing import Any

from .types import TokenUsage

# Pin the *backend* model name, not a Claude alias: the local proxy remaps
# ``claude-opus-4-8`` to whatever provider is currently selected (observed
# drifting between qwen4-max and deepseek-v4.1-flash-1017 across runs), and
# ``claude-sonnet-4-6`` is rejected outright. A direct backend name is the only
# value the proxy passes through unchanged, so the experiment stays reproducible.
DEFAULT_MODEL = os.environ.get("ADAPTER_MODEL", "qwen4-max")
DEFAULT_PROVIDER = "ccproxy"
# Reachable from both the host and docker containers in this workspace.
DEFAULT_BASE_URL = os.environ.get("ADAPTER_LLM_BASE_URL", "http://172.17.0.1:15722")
DEFAULT_API_KEY = os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN") or "PROXY_MANAGED"

# Built-in Claude Code tools that must not be used inside bounded benchmarks:
# they either reach the internet or let the agent spawn uncontrolled subagents.
CLAUDE_DISALLOWED_TOOLS = ",".join(
    [
        "WebFetch",
        "WebSearch",
        "Task",
        "MCPSearch",
        "NotebookEdit",
        "Skill",
        "AskUserQuestion",
        "TodoWrite",
    ]
)


def proxy_env(*, for_container: bool = True, model: str | None = None) -> dict[str, str]:
    """Environment for Claude Code / Hermes to reach the local proxy."""
    base = DEFAULT_BASE_URL if for_container else os.environ.get("ANTHROPIC_BASE_URL", DEFAULT_BASE_URL)
    model = model or DEFAULT_MODEL
    env = {
        "ANTHROPIC_BASE_URL": base,
        "ANTHROPIC_API_KEY": DEFAULT_API_KEY,
        "ANTHROPIC_AUTH_TOKEN": DEFAULT_API_KEY,
        "ANTHROPIC_MODEL": model,
        "ANTHROPIC_DEFAULT_SONNET_MODEL": model,
        "ANTHROPIC_DEFAULT_OPUS_MODEL": model,
        "ANTHROPIC_DEFAULT_HAIKU_MODEL": model,
        "CLAUDE_CODE_SUBAGENT_MODEL": model,
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        "DISABLE_AUTOUPDATER": "1",
        "API_TIMEOUT_MS": "3000000",
        "CLAUDE_CODE_MAX_RETRIES": "10",
    }
    return env


def claude_command(
    prompt_path: str,
    *,
    timeout: int,
    model: str | None = None,
    disallowed_tools: str = CLAUDE_DISALLOWED_TOOLS,
    mcp_config_path: str | None = None,
    extra_args: str = "",
) -> str:
    """Shell command running Claude Code in non-interactive stream-json mode."""
    model = model or DEFAULT_MODEL
    parts = [
        f"cat {shlex.quote(prompt_path)} | timeout {int(timeout)} claude -p",
        "--output-format stream-json --verbose",
        "--dangerously-skip-permissions",
        f"--model {shlex.quote(model)}",
    ]
    if disallowed_tools:
        parts.append(f"--disallowedTools {shlex.quote(disallowed_tools)}")
    if mcp_config_path:
        parts.append(f"--strict-mcp-config --mcp-config {shlex.quote(mcp_config_path)}")
    if extra_args:
        parts.append(extra_args)
    return " ".join(parts)


def hermes_command(
    prompt_path: str,
    *,
    timeout: int,
    model: str | None = None,
    provider: str = DEFAULT_PROVIDER,
    toolsets: str = "terminal,file",
    usage_file: str = "/tmp/hermes_usage.json",
    extra_args: str = "",
    binary: str = "hermes",
) -> str:
    """Shell command running Hermes one-shot mode (``-z``)."""
    model = model or DEFAULT_MODEL
    parts = [
        f"timeout {int(timeout)} {shlex.quote(binary)} -z \"$(cat {shlex.quote(prompt_path)})\"",
        f"--provider {shlex.quote(provider)}",
        f"--model {shlex.quote(model)}",
        f"--toolsets {shlex.quote(toolsets)}",
        f"--usage-file {shlex.quote(usage_file)}",
    ]
    if extra_args:
        parts.append(extra_args)
    return " ".join(parts)


def hermes_config_yaml(
    *,
    base_url: str = DEFAULT_BASE_URL,
    model: str = DEFAULT_MODEL,
    provider: str = DEFAULT_PROVIDER,
) -> str:
    return (
        "providers:\n"
        f"  {provider}:\n"
        f"    name: {provider}\n"
        f"    base_url: {base_url}\n"
        "    api_mode: anthropic_messages\n"
        "    key_env: ANTHROPIC_API_KEY\n"
        f"    default_model: {model}\n"
        "\n"
        "model:\n"
        f"  provider: {provider}\n"
        f"  model: {model}\n"
        f"  base_url: {base_url}\n"
        "  api_mode: anthropic_messages\n"
    )


def parse_hermes_usage_file(path: str | Path) -> dict[str, Any]:
    """Parse the JSON written by ``hermes -z --usage-file``."""
    p = Path(path)
    if not p.exists():
        return {"tokens": TokenUsage(), "cost_usd": None, "model": None}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {"tokens": TokenUsage(), "cost_usd": None, "model": None}
    tokens = TokenUsage.from_counts(
        input_tokens=int(data.get("input_tokens") or 0),
        output_tokens=int(data.get("output_tokens") or 0),
        cache_read=int(data.get("cache_read_tokens") or 0),
        cache_write=int(data.get("cache_write_tokens") or 0),
        source="hermes-usage-file",
    )
    if tokens.total == 0 and tokens.cache_read == 0 and tokens.cache_write == 0:
        # An all-zero usage file is not a measured zero-consumption run;
        # keep it explicitly unavailable (same rule as all-zero Claude usage).
        tokens = TokenUsage()
    cost = data.get("estimated_cost_usd")
    return {
        "tokens": tokens,
        "cost_usd": float(cost) if isinstance(cost, (int, float)) and cost else None,
        "model": data.get("model"),
        "provider": data.get("provider"),
        "api_calls": data.get("api_calls"),
    }