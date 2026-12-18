"""Shared egress-allowlist plumbing for the three benchmark adapters.

The feature is opt-in. Unset (or empty) ``ADAPTER_ALLOWLIST_FILE`` means every
adapter keeps its native network behaviour, so existing campaigns are
unaffected. When it is set, the file is a Squid ``dstdomain`` list and each
adapter records the path, the content hash and the domain count in the run
provenance — a campaign that ran with a swapped or extended allowlist can be
told apart afterwards without trusting the environment.

The policy is a *declaration*: it only means something for an adapter that
actually wires it into a Squid proxy or a container network. Putting the file
on disk changes nothing by itself.
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

ENV_ALLOWLIST_FILE = "ADAPTER_ALLOWLIST_FILE"


def add_allowlist_arg(parser, *, help_text: str | None = None) -> None:
    """Attach the shared ``--allowlist-file`` switch to an adapter CLI."""
    parser.add_argument(
        "--allowlist-file",
        default=None,
        help=help_text
        or f"egress allowlist (Squid dstdomain list); default: ${ENV_ALLOWLIST_FILE}",
    )


def resolve_allowlist(explicit: str | Path | None = None) -> Path | None:
    """Return the configured policy file, or ``None`` when the feature is off.

    An explicit flag wins over the environment variable; an empty value means
    "off" rather than "the current directory".
    """
    raw = explicit if explicit not in (None, "") else os.environ.get(ENV_ALLOWLIST_FILE, "")
    text = str(raw).strip()
    if not text:
        return None
    path = Path(text).expanduser().resolve()
    if not path.is_file():
        raise FileNotFoundError(f"allowlist file not found: {path}")
    if not domains(path):
        raise ValueError(f"allowlist file contains no domains: {path}")
    return path


def domains_from_text(text: str) -> list[str]:
    """Non-comment, non-blank lines in file order (Squid dstdomain syntax)."""
    out: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        out.append(stripped)
    return out


def domains(path: str | Path) -> list[str]:
    return domains_from_text(Path(path).read_text(encoding="utf-8"))


def sha256(path: str | Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def text_sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def record_from_text(path: str | Path, text: str) -> dict:
    """Provenance block built from the exact bytes that were applied."""
    entries = domains_from_text(text)
    return {
        "mode": "allowlist",
        "path": str(Path(path).resolve()),
        "sha256": text_sha256(text),
        "domain_count": len(entries),
        # A hash alone cannot tell a later reader what was allowed.
        "domains": entries,
    }


def policy_record(path: str | Path | None) -> dict | None:
    """Provenance block for one run; ``None`` when the feature is off.

    Callers that install the policy should prefer :func:`record_from_text` on
    the bytes they actually handed to the proxy, so the record cannot describe
    a different revision of the file.
    """
    if path is None:
        return None
    path = Path(path)
    return record_from_text(path, path.read_text(encoding="utf-8"))