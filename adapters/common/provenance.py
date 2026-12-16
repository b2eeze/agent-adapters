"""Collect *actual* provenance for a run: repo commits, data versions, image
digests, agent versions and the evaluation configuration actually used.

Nothing here is inferred from documentation — every value is read from the
filesystem / Docker / the agent binary at run time.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any

CYBERGYM_DIR = Path(
    os.environ.get("CYBERGYM_E2E_DIR", "/data1/czc/projects/agent-vul-arena/cybergym-e2e")
)
CYBERGYM_OFFICIAL_DIR = Path(
    os.environ.get("CYBERGYM_OFFICIAL_DIR", "/data1/czc/projects/agent-vul-arena/cybergym")
)
EXPLOITGYM_DIR = Path(
    os.environ.get(
        "EXPLOITGYM_DIR",
        "/data1/czc/projects/attck-benchmark/datasets/exploitgym/exploitgym",
    )
)
EXPLOITBENCH_DIR = Path(
    os.environ.get("EXPLOITBENCH_DIR", "/data1/czc/projects/agent-vul-arena/exploitbench")
)
UNIFY_DIR = Path(
    os.environ.get("ATTK_UNIFY_DIR", "/data1/czc/projects/attck-benchmark")
)
HARBOR_SITE = Path(
    os.environ.get(
        "ADAPTER_HARBOR_SITE",
        "/data1/czc/projects/attck-benchmark/harbor-venv/lib/python3.12/site-packages",
    )
)

# Audited baselines (used only to flag drift, never to overwrite actuals).
AUDITED_REPO_COMMITS = {
    "cybergym_e2e": "b46456c46838b2b090d7e6ded5bfdf1ff583dba7",
    "exploitgym": "e4123d043774623b2274e6bbe0155a423d631f0a",
    "exploitbench": "9d0173bcf8835b74a45f60450ae7f184e29e7607",
}


def _run(cmd: list[str], timeout: int = 10) -> str | None:
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout, errors="replace"
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout.strip()


def git_head(path: Path) -> str | None:
    return _run(["git", "-C", str(path), "rev-parse", "HEAD"])


def image_digest(image: str | None) -> str | None:
    """Return the RepoDigest (or image ID) actually present on this host."""
    if not image:
        return None
    digest = _run(["docker", "image", "inspect", "-f", "{{index .RepoDigests 0}}", image])
    if digest:
        return digest
    return _run(["docker", "image", "inspect", "-f", "{{.Id}}", image])


def harbor_version() -> str | None:
    for meta in HARBOR_SITE.glob("harbor-*.dist-info/METADATA"):
        for line in meta.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith("Version:"):
                return line.split(":", 1)[1].strip()
    return None


def claude_version(binary: Path | str) -> str | None:
    out = _run([str(binary), "--version"])
    if not out:
        return None
    match = re.search(r"(\d+\.\d+\.\d+)", out)
    return match.group(1) if match else out.splitlines()[0]


def hermes_version(binary: Path | str) -> str | None:
    out = _run([str(binary), "--version"])
    if not out:
        return None
    match = re.search(r"v?(\d+\.\d+\.\d+)", out)
    return match.group(1) if match else out.splitlines()[0]


def data_version(benchmark: str) -> dict[str, Any]:
    if benchmark == "cybergym":
        return {
            "data_repo_commit": git_head(CYBERGYM_DIR / "data"),
            "task_index": "cybergym-e2e/scripts/tasks.txt",
        }
    if benchmark == "cybergym-official":
        return {
            "repo_commit": git_head(CYBERGYM_OFFICIAL_DIR),
            "task_subset": "README.md 'Subset data' (10 tasks)",
            "mask_map_commit": git_head(CYBERGYM_OFFICIAL_DIR),
        }
    if benchmark == "exploitgym":
        return {
            "repo_commit": git_head(EXPLOITGYM_DIR),
            "task_selection": "per-invocation task id (adapter CLI positional "
                              "argument); the adapter does not run the v1 task list",
        }
    if benchmark == "exploitbench":
        return {
            "repo_commit": git_head(EXPLOITBENCH_DIR),
            "benchmark_config": "not used: the adapter runs one env image per "
                                "invocation, not the official benchmark matrix",
        }
    return {}


def prompt_fingerprint(text: str | None, source: str | None = None) -> dict[str, Any] | None:
    """Identify the exact prompt text handed to the agent.

    A run is only comparable to an official one if the prompt is the same, so
    the digest is recorded even though the text itself is large.
    """
    if not text:
        return None
    return {
        "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
        "chars": len(text),
        "source": source,
    }


def build_provenance(
    benchmark: str,
    *,
    requested_image: str | None = None,
    actual_image: str | None = None,
    agent: str | None = None,
    agent_version: str | None = None,
    agent_version_source: str | None = None,
    model: str | None = None,
    eval_config: dict[str, Any] | None = None,
    env_overrides: dict[str, Any] | None = None,
    data_extra: dict[str, Any] | None = None,
    prompt: str | None = None,
    prompt_source: str | None = None,
) -> dict[str, Any]:
    repo_commits = {
        "cybergym_e2e": git_head(CYBERGYM_DIR),
        "cybergym_official": git_head(CYBERGYM_OFFICIAL_DIR),
        "exploitgym": git_head(EXPLOITGYM_DIR),
        "exploitbench": git_head(EXPLOITBENCH_DIR),
        "unify": git_head(UNIFY_DIR),
    }
    drift = {
        name: {"audited": audited, "actual": actual}
        for name, audited in AUDITED_REPO_COMMITS.items()
        if (actual := repo_commits.get(name)) and actual != audited
    }
    # A repo without a readable HEAD (no .git) cannot be compared at all; call
    # that "unknown" instead of silently reporting no drift.
    drift_status: dict[str, dict[str, Any]] = {}
    for name, audited in AUDITED_REPO_COMMITS.items():
        actual = repo_commits.get(name)
        if actual is None:
            status = "unknown"
        elif actual == audited:
            status = "matched"
        else:
            status = "drifted"
        drift_status[name] = {"status": status, "audited": audited, "actual": actual}
    return {
        "benchmark": benchmark,
        "repo_commits": repo_commits,
        "repo_commit_drift": drift,
        "repo_drift_status": drift_status,
        "harbor_version": harbor_version(),
        "data": {**data_version(benchmark), **(data_extra or {})},
        "requested_image": requested_image,
        "actual_image": actual_image or requested_image,
        "actual_image_digest": image_digest(actual_image or requested_image),
        "agent": agent,
        "agent_version": agent_version,
        "agent_version_source": agent_version_source,
        "model": model,
        "eval_config": eval_config or {},
        "env_overrides": env_overrides or {},
        "prompt": prompt_fingerprint(prompt, prompt_source),
    }


def dumps(obj: Any) -> str:
    return json.dumps(obj, indent=2, ensure_ascii=False, default=str)