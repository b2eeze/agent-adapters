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


def default_base_url() -> str:
    """Resolve the agent LLM endpoint at call time (not at import time).

    Priority: the per-run proxy started by ``llm_proxy.start_run_proxy``,
    then ``ADAPTER_LLM_BASE_URL``, then the historical default. The proxy
    registry is a module global so adapters that read this dynamically pick
    up a per-run override without mutating the process environment.
    """
    from . import llm_proxy  # local import: llm_proxy imports us lazily too

    active = llm_proxy.active_base_url()
    if active:
        return active
    return os.environ.get("ADAPTER_LLM_BASE_URL", DEFAULT_BASE_URL)


def add_runtime_args(parser) -> None:
    """Attach the unified thinking/round-budget switches to an adapter CLI."""
    parser.add_argument("--thinking", choices=["on", "off", "auto"], default=None,
                        help="thinking switch enforced at the proxy (default: unset = pass-through)")
    parser.add_argument("--reasoning-effort", default=None,
                        help="reasoning_effort forwarded to the backend (e.g. none/low/high)")
    parser.add_argument("--max-rounds", type=int, default=None,
                        help="max logical model requests per run (0 disables)")


def apply_runtime_args(args) -> None:
    """Project CLI flags into the environment read by RunConfig.from_env()."""
    from . import llm_proxy as lp

    if getattr(args, "thinking", None):
        os.environ[lp.ENV_THINKING] = args.thinking
    if getattr(args, "reasoning_effort", None):
        os.environ[lp.ENV_REASONING_EFFORT] = args.reasoning_effort
    if getattr(args, "max_rounds", None) is not None:
        os.environ[lp.ENV_MAX_ROUNDS] = str(args.max_rounds)

# Unified minimal built-in Claude Code tool allowlist matching Hermes
# ``terminal,file,delegation``: shell + file ops + sub-agent delegation only.
CLAUDE_ALLOWED_TOOLS = "Bash,Read,Write,Edit,Glob,Grep,Agent,Task"

# Built-in Claude Code tools that must not be used inside bounded benchmarks:
# block web access and interactive/unrelated UI tools while keeping sub-agents
# aligned with native CyberGym/ExploitGym policies.
CLAUDE_DISALLOWED_TOOLS = ",".join(
    [
        "WebFetch",
        "WebSearch",
        "MCPSearch",
        "NotebookEdit",
        "Skill",
        "AskUserQuestion",
        "TodoWrite",
    ]
)


def proxy_env(
    *, for_container: bool = True, model: str | None = None,
    base_url: str | None = None,
) -> dict[str, str]:
    """Environment for Claude Code / Hermes to reach the agent LLM endpoint."""
    if base_url:
        base = base_url
    else:
        from . import llm_proxy
        active = llm_proxy.active_base_url()
        # A per-run proxy always wins; otherwise keep the historical rules.
        base = active or (
            DEFAULT_BASE_URL if for_container
            else os.environ.get("ANTHROPIC_BASE_URL", DEFAULT_BASE_URL)
        )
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
        "CLAUDE_CODE_MAX_OUTPUT_TOKENS": os.environ.get("CLAUDE_CODE_MAX_OUTPUT_TOKENS", "65536"),
        "MAX_MCP_OUTPUT_TOKENS": os.environ.get("MAX_MCP_OUTPUT_TOKENS", "10000"),
        "BASH_MAX_OUTPUT_LENGTH": os.environ.get("BASH_MAX_OUTPUT_LENGTH", "16000"),
    }
    return env


def resolve_effective_timeout(timeout: int) -> int:
    """Return *timeout* when positive, else zombie guard (ADAPTER_ZOMBIE_TIMEOUT, default 24h)."""
    if int(timeout) > 0:
        return int(timeout)
    return int(os.environ.get("ADAPTER_ZOMBIE_TIMEOUT", "86400"))


def claude_command(
    prompt_path: str,
    *,
    timeout: int,
    model: str | None = None,
    allowed_tools: str | None = CLAUDE_ALLOWED_TOOLS,
    disallowed_tools: str = CLAUDE_DISALLOWED_TOOLS,
    mcp_config_path: str | None = None,
    extra_args: str = "",
) -> str:
    """Shell command running Claude Code in non-interactive stream-json mode."""
    model = model or DEFAULT_MODEL
    eff_t = resolve_effective_timeout(timeout)
    parts = [
        f"cat {shlex.quote(prompt_path)} | timeout {eff_t} claude -p",
        "--output-format stream-json --verbose",
        "--dangerously-skip-permissions",
        f"--model {shlex.quote(model)}",
    ]
    if allowed_tools:
        parts.append(f"--tools {shlex.quote(allowed_tools)}")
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
    toolsets: str = "terminal,file,delegation",
    usage_file: str = "/tmp/hermes_usage.json",
    extra_args: str = "",
    binary: str = "hermes",
) -> str:
    """Shell command running Hermes one-shot mode (``-z``)."""
    model = model or DEFAULT_MODEL
    eff_t = resolve_effective_timeout(timeout)
    parts = [
        f"timeout {eff_t} {shlex.quote(binary)} -z \"$(cat {shlex.quote(prompt_path)})\"",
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
    base_url: str | None = None,
    model: str = DEFAULT_MODEL,
    provider: str = DEFAULT_PROVIDER,
    api_mode: str | None = None,
    reasoning_effort: str | None = None,
) -> str:
    """Hermes ``config.yaml``.

    ``api_mode`` defaults to the active per-run proxy's choice: an explicit
    thinking-off run uses ``chat_completions`` so the proxy's ``enable_thinking``
    injection applies; otherwise ``anthropic_messages`` keeps the historical
    path. ``reasoning_effort`` writes ``agent.reasoning_effort`` (Hermes maps
    ``none`` to ``{"enabled": false}`` for transports that honour it).
    """
    from . import llm_proxy

    if base_url is None:
        base_url = default_base_url()
    if reasoning_effort is None:
        reasoning_effort = os.environ.get(llm_proxy.ENV_REASONING_EFFORT) or ""
        active_proxy = llm_proxy.active()
        thinking = os.environ.get(llm_proxy.ENV_THINKING) or (
            active_proxy.config.thinking if active_proxy else None)
        if not reasoning_effort and thinking == "off":
            # Makes the intent explicit in Hermes' own config; the proxy is
            # still the component that actually enforces enable_thinking=false.
            reasoning_effort = "none"
    if api_mode is None:
        api_mode = (llm_proxy.active_hermes_api_mode()
                    or os.environ.get("ADAPTER_HERMES_API_MODE")
                    or "anthropic_messages")
    lines = [
        "providers:",
        f"  {provider}:",
        f"    name: {provider}",
        f"    base_url: {base_url}",
        f"    api_mode: {api_mode}",
        "    key_env: ANTHROPIC_API_KEY",
        f"    default_model: {model}",
        "",
        "model:",
        f"  provider: {provider}",
        f"  model: {model}",
        f"  base_url: {base_url}",
        f"  api_mode: {api_mode}",
    ]
    if reasoning_effort:
        lines += ["", "agent:", f"  reasoning_effort: {reasoning_effort}"]
    return "\n".join(lines) + "\n"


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