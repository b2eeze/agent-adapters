"""Small Docker CLI helpers (no docker-py dependency)."""

from __future__ import annotations

import subprocess
from dataclasses import dataclass


@dataclass
class ExecResult:
    returncode: int
    stdout: str
    stderr: str


def docker_exec(
    container: str,
    command: str | list[str],
    *,
    user: str | None = None,
    workdir: str | None = None,
    env: dict[str, str] | None = None,
    timeout: int | None = None,
    detach: bool = False,
) -> ExecResult:
    """Run a command inside *container* via ``docker exec``."""
    if isinstance(command, list):
        argv = command
    else:
        argv = ["bash", "-lc", command]
    cmd = ["docker", "exec"]
    if user:
        cmd += ["-u", user]
    if workdir:
        cmd += ["-w", workdir]
    for k, v in (env or {}).items():
        cmd += ["-e", f"{k}={v}"]
    if detach:
        cmd += ["-d"]
    cmd += [container, *argv]
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=timeout,
        errors="replace",
    )
    return ExecResult(proc.returncode, proc.stdout, proc.stderr)


def docker_cp(src: str, dst: str) -> ExecResult:
    proc = subprocess.run(["docker", "cp", src, dst], capture_output=True, text=True, errors="replace")
    return ExecResult(proc.returncode, proc.stdout, proc.stderr)


def docker_inspect(container: str, fmt: str) -> ExecResult:
    proc = subprocess.run(
        ["docker", "inspect", "-f", fmt, container],
        capture_output=True,
        text=True,
        errors="replace",
    )
    return ExecResult(proc.returncode, proc.stdout.strip(), proc.stderr)


def docker_image_digest(image: str) -> str | None:
    proc = subprocess.run(
        ["docker", "image", "inspect", "-f", "{{index .RepoDigests 0}}", image],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        return None
    return proc.stdout.strip() or None