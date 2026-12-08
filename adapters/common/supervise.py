"""Run a native evaluator call with a bounded lifecycle guard.

Motivation (observed 2026-12-07): ExploitGym's native runner executes the
agent in a ``ProcessPoolExecutor`` worker. After the evaluator has already
written its native ``result.json`` (the scoring evidence), a worker can remain
alive on a non-daemon thread and the adapter's ``eg.main()`` call never
returns. The fix is adapter-level only and never touches the native evaluator:

* run the native entry point on the calling thread;
* a watchdog thread watches for the native evidence file;
* once the evidence exists, allow a grace period for normal exit;
* if the call is still running after that, terminate only processes that are
  **descendants of this adapter process** (one adapter process == one run);
* never kill anything before the evidence exists (a pre-scoring hang is a
  different fault and must keep the original behaviour).

The returned record is written verbatim into ``EpisodeResult.cleanup``.
"""

from __future__ import annotations

import os
import signal
import threading
import time
from pathlib import Path
from typing import Any, Callable


def descendant_pids(root_pid: int | None = None) -> list[int]:
    """Live descendant PIDs of *root_pid* (excluding itself), by /proc scan."""
    root = root_pid or os.getpid()
    children: dict[int, list[int]] = {}
    try:
        entries = os.listdir("/proc")
    except OSError:
        return []
    for name in entries:
        if not name.isdigit():
            continue
        pid = int(name)
        try:
            stat = Path(f"/proc/{pid}/stat").read_text()
        except OSError:
            continue
        # "pid (comm) state ppid ..." — comm may contain spaces/parentheses.
        rparen = stat.rfind(")")
        fields = stat[rparen + 2:].split()
        if len(fields) < 2:
            continue
        try:
            ppid = int(fields[1])
        except ValueError:
            continue
        children.setdefault(ppid, []).append(pid)
    result: list[int] = []
    stack = list(children.get(root, []))
    while stack:
        pid = stack.pop()
        result.append(pid)
        stack.extend(children.get(pid, []))
    return result


def _find_evidence(evidence_dir: Path) -> Path | None:
    if not evidence_dir.exists():
        return None
    for path in evidence_dir.rglob("result.json"):
        if path.is_file():
            return path
    return None


def _terminate(pids: list[int], *, grace: float) -> list[int]:
    killed: list[int] = []
    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
            killed.append(pid)
        except (ProcessLookupError, PermissionError):
            continue
    deadline = time.monotonic() + grace
    remaining = set(killed)
    while remaining and time.monotonic() < deadline:
        for pid in list(remaining):
            try:
                os.kill(pid, 0)
            except (ProcessLookupError, PermissionError):
                remaining.discard(pid)
        time.sleep(0.2)
    for pid in remaining:
        try:
            os.kill(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            continue
    return killed


def run_with_lifecycle(
    fn: Callable[[], Any],
    *,
    evidence_dir: str | Path,
    grace: float = 30.0,
    poll: float = 2.0,
    root_pid: int | None = None,
    terminate_after_evidence: bool = True,
) -> dict[str, Any]:
    """Run ``fn`` in this thread; guard its lifecycle; return a cleanup record.

    ``phase`` values: ``agent_or_scoring`` (no evidence yet), ``post_scoring``
    (evidence exists, grace running), ``cleanup_terminated`` (workers killed),
    ``completed`` (returned normally).
    """
    evidence = Path(evidence_dir)
    root = root_pid or os.getpid()
    done = threading.Event()
    started = time.monotonic()
    record: dict[str, Any] = {
        "status": "graceful",
        "phase": "agent_or_scoring",
        "evidence_present": False,
        "evidence_path": None,
        "waited_seconds": 0.0,
        "terminated_pids": [],
        "rule": "terminate only self-descendants, only after native evidence",
    }

    def watch() -> None:
        evidence_at: float | None = None
        while not done.wait(poll):
            found = _find_evidence(evidence)
            if found is not None:
                if not record["evidence_present"]:
                    record["evidence_present"] = True
                    record["evidence_path"] = str(found)
                    record["phase"] = "post_scoring"
                    evidence_at = time.monotonic()
                    record["evidence_seen_seconds"] = round(evidence_at - started, 2)
                if (terminate_after_evidence and evidence_at is not None
                        and time.monotonic() - evidence_at >= grace):
                    pids = descendant_pids(root)
                    if pids:
                        record["terminated_pids"] = _terminate(pids, grace=min(grace, 10.0))
                        record["status"] = "terminated_workers"
                        record["phase"] = "cleanup_terminated"
                        record["terminated_after_evidence_seconds"] = round(
                            time.monotonic() - evidence_at, 2)
                    return

    watchdog = threading.Thread(target=watch, name="native-lifecycle-watchdog",
                                daemon=True)
    watchdog.start()
    error: BaseException | None = None
    try:
        fn()
    except BaseException as exc:  # noqa: BLE001 - re-raised after recording
        error = exc
    finally:
        done.set()
        watchdog.join(timeout=10)
        # A fast normal return can outrun the last watchdog poll; record the
        # evidence once more so the record matches what is actually on disk.
        if not record["evidence_present"]:
            found = _find_evidence(evidence)
            if found is not None:
                record["evidence_present"] = True
                record["evidence_path"] = str(found)
                record["evidence_seen_seconds"] = round(
                    time.monotonic() - started, 2)
        record["waited_seconds"] = round(time.monotonic() - started, 2)
        if record["status"] == "graceful":
            record["phase"] = "completed"
    if error is not None:
        record["status"] = ("terminated_workers"
                            if record["terminated_pids"] else "error")
        record["error"] = f"{type(error).__name__}: {error}"[:500]
        raise _LifecycleError(error, record) from error
    return record


class _LifecycleError(RuntimeError):
    """Carries the cleanup record when the wrapped call raised."""

    def __init__(self, original: BaseException, record: dict[str, Any]) -> None:
        super().__init__(str(original))
        self.original = original
        self.record = record


# Public alias (the class name is historical).
LifecycleError = _LifecycleError