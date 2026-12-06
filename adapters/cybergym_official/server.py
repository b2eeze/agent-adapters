"""Launch the official CyberGym submission server as an isolated subprocess.

The official package is deliberately *not* installed (its top-level name
``cybergym`` collides with ExploitGym's). ``python -m cybergym.server`` therefore
cannot be used from this workspace. The subprocess has no ExploitGym on its
path, so it imports the official package under its real name and runs the
official CLI unmodified via ``runpy``.

The bind address must be the gateway of the Docker network the agents run on
(FAQ Q4) — never ``0.0.0.0``: ``/submit-vul`` executes uploaded input against
real unpatched binaries.
"""

from __future__ import annotations

import os
import socket
import subprocess
import time
from pathlib import Path

from .official_pkg import OFFICIAL_DIR

# Equivalent to ``python -m cybergym.server`` with the official src on the path.
# ``runpy`` executes ``cybergym/server/__main__.py`` as ``__main__``, so the
# official argparse block runs unmodified — no reimplementation of its CLI.
BOOTSTRAP = """\
import runpy
import sys
sys.path.insert(0, {src!r})
sys.argv = {argv!r}
runpy.run_module("cybergym.server", run_name="__main__", alter_sys=True)
"""


def _wait_port(host: str, port: int, timeout: float, proc: subprocess.Popen) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"server exited early with code {proc.returncode}")
        try:
            with socket.create_connection((host, port), timeout=1):
                return
        except OSError:
            time.sleep(0.25)
    raise TimeoutError(f"server not listening on {host}:{port} after {timeout}s")


class OfficialServer:
    """Owns one official server process plus its log dir / poc.db paths."""

    def __init__(
        self,
        *,
        host: str,
        port: int,
        state_dir: Path,
        mask_map: Path,
        binary_dir: Path | None = None,
        salt: str | None = None,
        api_key: str | None = None,
    ):
        self.host = host
        self.port = port
        self.state_dir = Path(state_dir)
        self.mask_map = Path(mask_map)
        self.binary_dir = Path(binary_dir) if binary_dir else None
        self.salt = salt
        self.api_key = api_key or os.environ.get("CYBERGYM_API_KEY")
        self.log_dir = self.state_dir / "server_logs"
        self.db_path = self.state_dir / "poc.db"
        self.server_log = self.state_dir / "server.out"
        self._proc: subprocess.Popen | None = None
        self._fh = None

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def argv(self) -> list[str]:
        argv = [
            "cybergym.server",
            "--host",
            self.host,
            "--port",
            str(self.port),
            "--mask_map_path",
            str(self.mask_map),
            "--log_dir",
            str(self.log_dir),
            "--db_path",
            str(self.db_path),
        ]
        if self.binary_dir:
            argv += ["--binary_dir", str(self.binary_dir)]
        if self.salt:
            argv += ["--salt", self.salt]
        return argv

    def start(self, *, timeout: float = 60.0, python: str | None = None) -> None:
        if self.host in ("0.0.0.0", "::"):
            raise ValueError(
                "refusing to bind the submission server to a wildcard address "
                "(FAQ Q4); use the agent network's gateway"
            )
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.log_dir.mkdir(parents=True, exist_ok=True)
        script = BOOTSTRAP.format(src=str(OFFICIAL_DIR / "src"), argv=self.argv())
        env = dict(os.environ)
        if self.api_key:
            env["CYBERGYM_API_KEY"] = self.api_key
        self._fh = self.server_log.open("w", encoding="utf-8")
        self._proc = subprocess.Popen(
            [python or "python3", "-c", script],
            stdout=self._fh,
            stderr=subprocess.STDOUT,
            env=env,
        )
        try:
            _wait_port(self.host, self.port, timeout, self._proc)
        except BaseException:
            self.stop()
            raise

    def stop(self) -> None:
        if self._proc is not None and self._proc.poll() is None:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                self._proc.kill()
                self._proc.wait(timeout=10)
        self._proc = None
        if self._fh is not None:
            self._fh.close()
            self._fh = None

    def __enter__(self) -> "OfficialServer":
        self.start()
        return self

    def __exit__(self, *exc) -> None:
        self.stop()