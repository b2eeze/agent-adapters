"""Install a self-contained Hermes runtime inside a benchmark container.

Hermes requires Python >=3.11, while several target images (OSS-Fuzz
base-builder, Ubuntu 20.04) ship Python 3.10. Instead of using ``uv`` (whose
managed-Python download is fetched from github.com and blocked here), we fetch
a python-build-standalone archive from the NJU GitHub mirror and install Hermes
into a venv under ``/opt/hermes``.
"""

from __future__ import annotations

import os

# python-build-standalone `install_only_stripped` archive from the NJU mirror.
# `+` must stay percent-encoded in the URL.
HERMES_PY_URL = os.environ.get(
    "ADAPTER_HERMES_PY_URL",
    "https://mirror.nju.edu.cn/github-release/astral-sh/python-build-standalone/"
    "20261009/cpython-3.12.15%2B20261009-x86_64-unknown-linux-gnu-install_only_stripped.tar.gz",
)
HERMES_VERSION = os.environ.get("ADAPTER_HERMES_VERSION", "0.19.0")


def install_script(
    *,
    py_url: str = HERMES_PY_URL,
    version: str = HERMES_VERSION,
    hermes_home: str = "/tmp/hermes_home",
    config_yaml: str | None = None,
) -> str:
    """Bash script installing Python 3.12 + Hermes under ``/opt/hermes``."""
    lines = [
        "set -euo pipefail",
        "mkdir -p /opt/hermes/python /opt/hermes/bin",
        "if [ ! -x /opt/hermes/venv/bin/hermes ]; then",
        f"  curl -m 300 -sSL -o /tmp/hermes-python.tar.gz '{py_url}'",
        "  tar -C /opt/hermes/python -xzf /tmp/hermes-python.tar.gz",
        "  /opt/hermes/python/python/bin/python3 -m venv /opt/hermes/venv",
        "  /opt/hermes/venv/bin/pip -q install --upgrade pip >/dev/null 2>&1 || true",
        f"  /opt/hermes/venv/bin/pip -q install 'hermes-agent[anthropic]=={version}' 'mcp>=1.0'",
        "  ln -sf /opt/hermes/venv/bin/hermes /opt/hermes/bin/hermes",
        "fi",
        "chmod -R a+rX /opt/hermes",
    ]
    if config_yaml:
        lines += [
            f"mkdir -p {hermes_home}",
            f"cat > {hermes_home}/config.yaml <<'HERMES_CONFIG_EOF'",
            config_yaml.strip(),
            "HERMES_CONFIG_EOF",
            f"chmod -R 777 {hermes_home}",
        ]
    return "\n".join(lines)