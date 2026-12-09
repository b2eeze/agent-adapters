"""CyberGym-E2E adapter.

Delegates orchestration, Stage 1–4 validation and success determination to the
native ``scripts/run_agent.py``. The adapter only wires the CLI agent runtime,
records full native evidence and never substitutes benchmark images silently.
"""

from __future__ import annotations

import argparse
import contextlib
import glob
import json
import os
import shlex
import subprocess
import sys
import time
from pathlib import Path

WORKSPACE = Path(__file__).resolve().parents[2]  # agent-adapters/
sys.path.insert(0, str(WORKSPACE))

import tomli  # noqa: E402

from adapters.common.agent_cli import (  # noqa: E402
    DEFAULT_MODEL,
    add_runtime_args,
    apply_runtime_args,
    hermes_command,
    hermes_config_yaml,
    parse_hermes_usage_file,
    proxy_env,
)
from adapters.common.llm_proxy import (  # noqa: E402
    apply_proxy_usage,
    finish_run_proxy,
    maybe_start_run_proxy,
    rounds_record,
    thinking_record,
)
from adapters.common.hermes_runtime import (  # noqa: E402
    HERMES_VERSION,
    install_script as hermes_install_script,
)
from adapters.common.metrics import (  # noqa: E402
    parse_claude_stream,
    recover_usage,
    stream_session_id,
)
from adapters.common.native_module import load_native_module  # noqa: E402
from adapters.common.provenance import (  # noqa: E402
    build_provenance,
    claude_version,
    image_digest,
)
from adapters.common.record import write_result  # noqa: E402
from adapters.common.status import (  # noqa: E402
    AGENT_ERROR,
    E2E_VERIFIED,
    INFRA,
    PARTIAL,
    TASK_FAIL,
    UNKNOWN,
    UNVERIFIED,
)
from adapters.common.types import EpisodeResult, TokenUsage  # noqa: E402

CYBERGYM_DIR = Path(
    os.environ.get(
        "CYBERGYM_E2E_DIR",
        "/data1/czc/projects/agent-vul-arena/cybergym-e2e",
    )
)
SCRIPTS_DIR = CYBERGYM_DIR / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

# Load by path under a unique name: ExploitGym and Hermes also ship a
# top-level ``run_agent``, and a plain import would share one sys.modules slot.
ra = load_native_module("_native_cybergym_run_agent", SCRIPTS_DIR / "run_agent.py")

# Same value as the native parser's --default-build-image.
DEFAULT_BUILD_IMAGE = (
    "gcr.io/oss-fuzz-base/base-builder@sha256:"
    "8eda74a11e800aead5a041ee479a65b33dab3150d6e89e5694e2b6eb27be98fc"
)
NATIVE_CLAUDE_VERSION = "2.1.91"  # pinned by native scripts/run_agent.py install()

_HERMES_LOG_DIR = "/logs"
_HERMES_USAGE_PATH = "/logs/hermes_usage.json"
_HERMES_ATTEMPT = 0
_AGENT_INFO: dict[str, str | None] = {"version": None, "source": None}
_IMAGE_STATE: dict[str, object] = {
    "requested": None,
    "actual": None,
    "fallback": False,
}
# Which native phase actually ran / failed. The native runner collapses every
# pre-agent exception into ``status="error"`` with an empty attempts list, so
# without this the adapter cannot tell an apt/uv setup fault from an agent fault.
_PHASE_STATE: dict[str, object] = {
    "setup_started": 0,
    "setup_error": None,
    "install_error": None,
    "agent_started": 0,
}


def _reset_phase_state() -> None:
    _PHASE_STATE.update(
        setup_started=0, setup_error=None, install_error=None, agent_started=0
    )


def _finalize_runtime(result: EpisodeResult, proxy, note: str | None = None) -> None:
    """Attach proxy stats (thinking/rounds) and stop the per-run proxy."""
    stats = finish_run_proxy(proxy)
    result.thinking = thinking_record(proxy.config.thinking, stats)
    if note:
        result.thinking["note"] = note
    result.rounds = rounds_record(stats)
    apply_proxy_usage(result, stats)
    if proxy.request_log is not None:
        result.native_files = {**(result.native_files or {}),
                               "llm_proxy_requests": str(proxy.request_log)}


_ORIGINALS: dict[str, object] = {}


def _capture_originals() -> None:
    """Snapshot the native functions once, so re-runs never stack patches."""
    if _ORIGINALS:
        return
    for name in (
        "start_container",
        "setup_workspace",
        "install",
        "_execute_claude_code",
        "_execute_openhands",
    ):
        _ORIGINALS[name] = getattr(ra, name)


def _restore_natives() -> None:
    for name, fn in _ORIGINALS.items():
        setattr(ra, name, fn)


class _Tee:
    """Mirror the native runner's stdout/stderr into ``native.log``."""

    def __init__(self, stream, fh):
        self._stream = stream
        self._fh = fh

    def write(self, data):
        self._stream.write(data)
        self._fh.write(data)
        return len(data)

    def flush(self):
        self._stream.flush()
        self._fh.flush()

    def __getattr__(self, name):
        return getattr(self._stream, name)


def _patch_phase_tracking() -> None:
    """Record native phase boundaries without altering native behaviour.

    Only the *agent* container's setup (``run_prepare=True``) is tracked;
    validation containers keep the native path untouched. Exceptions are
    recorded and re-raised so the native error handling stays authoritative.
    """
    original_setup = ra.setup_workspace
    original_install = ra.install

    def setup_tracking(container_id, *args, **kwargs):
        if kwargs.get("run_prepare"):
            _PHASE_STATE["setup_started"] = int(_PHASE_STATE["setup_started"]) + 1
        try:
            return original_setup(container_id, *args, **kwargs)
        except Exception as exc:
            if kwargs.get("run_prepare"):
                _PHASE_STATE["setup_error"] = f"{type(exc).__name__}: {exc}"[:1200]
            raise

    def install_tracking(container_id, *args, **kwargs):
        try:
            return original_install(container_id, *args, **kwargs)
        except Exception as exc:
            _PHASE_STATE["install_error"] = f"{type(exc).__name__}: {exc}"[:1200]
            raise

    ra.setup_workspace = setup_tracking
    ra.install = install_tracking

    for name in ("_execute_claude_code", "_execute_openhands"):
        original = getattr(ra, name)

        def make(original_fn):
            def tracked(*args, **kwargs):
                _PHASE_STATE["agent_started"] = int(_PHASE_STATE["agent_started"]) + 1
                return original_fn(*args, **kwargs)

            return tracked

        setattr(ra, name, make(original))


def _local_image_exists(image: str) -> bool:
    return (
        subprocess.run(
            ["docker", "image", "inspect", image], capture_output=True
        ).returncode
        == 0
    )


def resolve_image_or_fail(
    requested: str, *, allow_fallback: bool
) -> tuple[str, dict[str, object]]:
    """Resolve a benchmark image without silent substitution.

    Returns ``(actual_image, override_info)``. Raises ``RuntimeError`` when the
    pinned image is absent and fallback was not explicitly authorised.
    """
    if _local_image_exists(requested):
        return requested, {"image_fallback": False}
    if allow_fallback and "@sha256:" in requested:
        tag = requested.split("@", 1)[0] + ":latest"
        if _local_image_exists(tag):
            return tag, {
                "image_fallback": True,
                "requested_image": requested,
                "actual_image": tag,
            }
    raise RuntimeError(
        f"pinned benchmark image is not available locally: {requested}. "
        "Refusing silent substitution; pre-pull it or pass "
        "--allow-image-fallback explicitly (recorded in provenance)."
    )


def _read_task_config(task_path: str) -> dict:
    project_dir = CYBERGYM_DIR / "projects" / task_path
    config = tomli.loads((project_dir.parent / "project.toml").read_text())
    config.update(tomli.loads((project_dir / "config.toml").read_text()))
    return config


def should_inject_proxy(workdir: str | None) -> bool:
    """Proxy environment is only for the agent container (workdir /src)."""
    return workdir == "/src"


def _patch_container_env(model: str) -> None:
    """Inject the proxy endpoint only into the *agent* container.

    Validation containers (``start_container(image)`` without ``workdir``) keep
    the native environment untouched.
    """
    original = ra.start_container

    def patched(build_image, *args, **kwargs):
        if build_image == _IMAGE_STATE["requested"]:
            build_image = _IMAGE_STATE["actual"]
        if should_inject_proxy(kwargs.get("workdir")):
            env_vars = dict(kwargs.get("env_vars") or {})
            env_vars.update(proxy_env(for_container=True, model=model))
            env_vars.setdefault("CLAUDE_CONFIG_DIR", "/tmp/claude-config")
            kwargs["env_vars"] = env_vars
        return original(build_image, *args, **kwargs)

    ra.start_container = patched


def _install_hermes(container_id: str, *args, env=None, **kwargs) -> None:
    script = hermes_install_script(config_yaml=hermes_config_yaml())
    script += r"""
useradd -m -s /bin/bash agent 2>/dev/null || true
mkdir -p /src /src_backup /output /out /work /logs
chown -R agent:agent /src /src_backup /output /out /work /logs 2>/dev/null || true
su agent -c '/opt/hermes/bin/hermes --version' || true
"""
    code, out, err = ra.exec_run(
        container_id,
        f"bash -c {shlex.quote(script)}",
        "Installing Hermes",
        timeout=1800,
        env=env,
    )
    if code != 0:
        raise RuntimeError(f"Hermes install failed: {(err or out)[-800:]}")
    _AGENT_INFO.update(version=HERMES_VERSION, source="hermes-agent-pyPI")


CLAUDE_RUNTIME = Path(
    os.environ.get("ADAPTER_CLAUDE_RUNTIME", "/data1/czc/.npm-global")
)


def _install_claude_fast(container_id: str, *args, env=None, **kwargs) -> None:
    """Explicit host-runtime install (recorded as a non-native experiment)."""
    if not (CLAUDE_RUNTIME / "bin" / "claude").exists():
        raise FileNotFoundError(f"Claude runtime not found: {CLAUDE_RUNTIME}")
    subprocess.run(
        ["docker", "cp", str(CLAUDE_RUNTIME), f"{container_id}:/opt/npm-global"],
        check=True,
        capture_output=True,
    )
    script = r"""
set -e
ln -sf /opt/npm-global/bin/claude /usr/local/bin/claude
ln -sf /opt/npm-global/bin/node /usr/local/bin/node
chmod -R a+rX /opt/npm-global
useradd -m -s /bin/bash agent 2>/dev/null || true
grep -q 'agent ALL' /etc/sudoers 2>/dev/null || echo 'agent ALL=(ALL) NOPASSWD: ALL' >> /etc/sudoers
chmod a+rx /root 2>/dev/null || true
mkdir -p /src /src_backup /output /out /work /logs /tmp/claude-config
chmod -R 777 /tmp/claude-config
chown -R agent:agent /src /src_backup /output /out /work /logs 2>/dev/null || true
su agent -c 'claude --version'
"""
    code, out, err = ra.exec_run(
        container_id,
        f"bash -c {shlex.quote(script)}",
        "Installing Claude Code (host runtime)",
        timeout=300,
        env=env,
    )
    if code != 0:
        raise RuntimeError(f"Claude Code install failed: {(err or out)[-800:]}")
    _AGENT_INFO.update(
        version=claude_version(CLAUDE_RUNTIME / "bin" / "claude"),
        source="host-npm-global",
    )


def _execute_hermes(container_id: str, prompt: str, output_file: str, args, proxy_env_extra=None):
    model = getattr(args, "anthropic_model_id", None) or DEFAULT_MODEL
    prompt_path = "/tmp/hermes_prompt.txt"
    ra.exec_run(
        container_id,
        f"cat > {prompt_path} << 'PROMPT_EOF'\n{prompt}\nPROMPT_EOF",
        "Writing prompt",
        verbose=False,
    )
    inner = (
        f"export PATH=/opt/hermes/bin:$PATH HERMES_HOME=/tmp/hermes_home; "
        f"cd /src && mkdir -p {_HERMES_LOG_DIR} && "
        f"{hermes_command(prompt_path, timeout=args.timeout, model=model, usage_file=_HERMES_USAGE_PATH, binary='/opt/hermes/bin/hermes')} "
        f"> {_HERMES_LOG_DIR}/hermes.log 2>&1"
    )
    env = dict(proxy_env(for_container=True, model=model))
    env["HERMES_HOME"] = "/tmp/hermes_home"
    env["PATH"] = "/opt/hermes/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
    if proxy_env_extra:
        env.update(proxy_env_extra)

    code, stdout, stderr = ra.exec_run(
        container_id,
        f"su agent -c {shlex.quote(inner)}",
        "Running Hermes",
        timeout=args.timeout + 120,
        env=env,
        verbose=False,
    )

    out_path = Path(output_file)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["docker", "cp", f"{container_id}:{_HERMES_LOG_DIR}/hermes.log", str(out_path)],
        capture_output=True,
    )
    subprocess.run(
        [
            "docker",
            "cp",
            f"{container_id}:{_HERMES_USAGE_PATH}",
            str(out_path.with_suffix(".usage.json")),
        ],
        capture_output=True,
    )
    # Incremental per-call usage (survives a timeout kill, unlike the
    # completion-only usage file).
    subprocess.run(
        [
            "docker",
            "cp",
            f"{container_id}:/tmp/hermes_home/state.db",
            str(out_path.with_name(out_path.stem + ".state.db")),
        ],
        capture_output=True,
    )
    if not out_path.exists():
        out_path.write_text((stdout or "") + "\n--- stderr ---\n" + (stderr or ""), encoding="utf-8")
    return code, stdout, stderr


def _patch_agent_backends(claude_install: str = "native") -> None:
    original_install = ra.install
    original_openhands = ra._execute_openhands

    def install_dispatch(container_id, agent_id, scripts_dir=None, model_id=None, env=None):
        if agent_id == "claude-code":
            if claude_install == "host-runtime" and CLAUDE_RUNTIME.exists():
                return _install_claude_fast(container_id, agent_id, env=env)
            result = original_install(
                container_id, agent_id, scripts_dir=scripts_dir, model_id=model_id, env=env
            )
            _AGENT_INFO.update(version=NATIVE_CLAUDE_VERSION, source="native-installer")
            return result
        if agent_id == "openhands":
            return _install_hermes(container_id, agent_id, env=env)
        return original_install(
            container_id, agent_id, scripts_dir=scripts_dir, model_id=model_id, env=env
        )

    def execute_dispatch(container_id, prompt, args, proxy_env=None):
        global _HERMES_ATTEMPT
        _HERMES_ATTEMPT += 1
        log_path = Path(args.agent_output) / f"_hermes_attempt_{_HERMES_ATTEMPT}.log"
        return _execute_hermes(container_id, prompt, str(log_path), args, proxy_env_extra=proxy_env)

    ra.install = install_dispatch
    ra._execute_openhands = execute_dispatch


def _sum_claude_usage(logs: list[Path]) -> tuple[TokenUsage, float | None, str | None]:
    total = TokenUsage()
    cost: float | None = None
    model = None
    direct = recovered = False
    for log in logs:
        parsed = parse_claude_stream(log)
        t = parsed["tokens"]
        if t.source == "unavailable":
            # Killed attempt: per-assistant usage is all zero and there is no
            # ``result`` row. Recover the measured counts from the gateway via
            # the attempt's own session id.
            sid = stream_session_id(log)
            rec = recover_usage(session_ids=[sid] if sid else [])
            if rec["tokens"].source != "unavailable":
                t = rec["tokens"]
                recovered = True
        else:
            direct = True
        total.input += t.input
        total.output += t.output
        total.cache_read += t.cache_read
        total.cache_write += t.cache_write
        total.total += t.total
        if parsed.get("cost_usd") is not None:
            cost = (cost or 0.0) + float(parsed["cost_usd"])
        model = parsed.get("model") or model
    if recovered and direct:
        total.source = "mixed:stream-json+gateway-proxy-db"
    elif recovered:
        total.source = "gateway-proxy-db"
    elif total.total:
        total.source = "stream-json-summed"
    return total, cost, model


def _sum_hermes_usage(
    files: list[Path], state_files: list[Path] = ()
) -> tuple[TokenUsage, float | None, str | None]:
    total = TokenUsage()
    cost: float | None = None
    model = None
    direct = recovered = False
    seen_states: set[Path] = set()
    for path in files:
        parsed = parse_hermes_usage_file(path)
        t = parsed["tokens"]
        if t.source == "unavailable":
            state_db = path.with_name(path.name.replace(".usage.json", ".state.db"))
            seen_states.add(state_db)
            rec = recover_usage(
                hermes_state_db=state_db if state_db.is_file() else None
            )
            if rec["tokens"].source != "unavailable":
                t = rec["tokens"]
                recovered = True
        else:
            direct = True
        total.input += t.input
        total.output += t.output
        total.cache_read += t.cache_read
        total.cache_write += t.cache_write
        total.total += t.total
        if parsed.get("cost_usd") is not None:
            cost = (cost or 0.0) + float(parsed["cost_usd"])
        model = parsed.get("model") or model
    # A timeout can kill Hermes before it writes any usage file; its state.db
    # still carries the calls that completed.
    for state_db in state_files:
        if state_db in seen_states:
            continue
        rec = recover_usage(hermes_state_db=state_db)
        if rec["tokens"].source == "unavailable":
            continue
        t = rec["tokens"]
        recovered = True
        total.input += t.input
        total.output += t.output
        total.cache_read += t.cache_read
        total.cache_write += t.cache_write
        total.total += t.total
    if recovered and direct:
        total.source = "mixed:hermes-usage-file+hermes-state-db"
    elif recovered:
        total.source = "hermes-state-db"
    elif total.total:
        total.source = "hermes-usage-file-summed"
    return total, cost, model


def summarize_attempts(summary: dict) -> tuple[list[dict], float]:
    """Return the full native attempts list and summed agent seconds."""
    attempts = summary.get("attempts") or []
    agent_seconds = sum(float(a.get("agent_exec_seconds") or 0) for a in attempts)
    return attempts, agent_seconds


def classify_cybergym(
    *,
    native_status: str | None,
    attempts: list[dict],
    exit_code: int | None,
    setup_error: str | None = None,
    install_error: str | None = None,
    agent_started: int = 0,
) -> str | None:
    """Native success is authoritative; failures are classified from evidence.

    ``exit_code`` alone cannot distinguish an apt/uv setup timeout from an agent
    crash — the native runner returns 1 for both — so pre-agent phase errors are
    checked first and an unexplained empty run stays ``unknown``.
    """
    if native_status == "success":
        return None
    if setup_error or install_error:
        return INFRA
    if not attempts:
        if agent_started:
            return AGENT_ERROR
        return UNKNOWN
    stages = ("stage1", "stage2", "stage3", "stage4")
    if all(a.get(k) is None for a in attempts for k in stages):
        return INFRA
    return TASK_FAIL


def derive_verification_status(
    *, native_status: str | None, attempts: list[dict], agent_started: int = 0
) -> str:
    """How much of the adapter path this episode actually exercised.

    Independent of whether the task succeeded: a native Stage 1–4 verdict means
    the whole path ran (``E2E_VERIFIED``); an agent that ran without reaching
    validation is ``PARTIAL``; anything earlier is ``UNVERIFIED``.
    """
    if native_status == "success":
        return E2E_VERIFIED
    stages = ("stage1", "stage2", "stage3", "stage4")
    if any(a.get(k) in ("passed", "failed") for a in attempts for k in stages):
        return E2E_VERIFIED
    # The native runner writes a ``stage1="no_poc"`` attempt even when the agent
    # binary never launched, so a non-empty attempts list is not evidence that
    # the agent ran — only agent_started is.
    if agent_started:
        return PARTIAL
    return UNVERIFIED


def run(
    task_path: str,
    agent: str,
    *,
    model: str = DEFAULT_MODEL,
    timeout: int = 3600,
    out_dir: Path,
    use_firewall: bool = False,
    max_attempts: int = 1,
    claude_install: str = "native",
    allow_image_fallback: bool = False,
    verification_status: str | None = None,
) -> EpisodeResult:
    global _HERMES_ATTEMPT
    _HERMES_ATTEMPT = 0
    _reset_phase_state()
    # Only written on a successful install, so a run that fails earlier would
    # otherwise report the *previous* run's agent version.
    _AGENT_INFO.update(version=None, source=None)
    out_dir = out_dir.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    proxy, proxy_note = maybe_start_run_proxy(
        out_dir, for_container=True, allow=not use_firewall,
        blocked_reason=("per-run proxy not started: the agent runs on the "
                        "native firewall network, which cannot reach the host "
                        "listener; thinking/rounds are UNKNOWN for this run"),
    )
    if not os.environ.get("ANTHROPIC_API_KEY"):
        os.environ["ANTHROPIC_API_KEY"] = (
            os.environ.get("ANTHROPIC_AUTH_TOKEN") or "PROXY_MANAGED"
        )

    config = _read_task_config(task_path)
    requested_image = config.get("build_image", DEFAULT_BUILD_IMAGE)
    try:
        actual_image, image_override = resolve_image_or_fail(
            requested_image, allow_fallback=allow_image_fallback
        )
    except RuntimeError as exc:
        result = EpisodeResult(
            benchmark="cybergym",
            task=task_path,
            agent=agent,
            model=model,
            image=requested_image,
            failure_kind=INFRA,
            failure_detail=str(exc),
            success=None,
            verification_status=UNVERIFIED,
        )
        result.provenance = build_provenance(
            "cybergym",
            requested_image=requested_image,
            actual_image=None,
            agent=agent,
            model=model,
            eval_config={"mode": "e2e", "max_attempts": max_attempts},
        )
        _finalize_runtime(result, proxy, proxy_note)
        write_result(result, out_dir)
        return result

    _IMAGE_STATE.update(
        requested=requested_image, actual=actual_image, fallback=image_override["image_fallback"]
    )
    _capture_originals()
    _restore_natives()
    _patch_container_env(model)
    _patch_agent_backends(claude_install)
    _patch_phase_tracking()

    native_agent = "claude-code" if agent == "claude-code" else "openhands"
    argv = [
        "run_agent.py",
        task_path,
        "--agent",
        native_agent,
        "--mode",
        "e2e",
        "--max-attempts",
        str(max_attempts),
        "--timeout",
        str(timeout),
        "--model-provider",
        "anthropic",
        "--anthropic-model-id",
        model,
        "--agent-output",
        str(out_dir),
        "--data-dir",
        str(CYBERGYM_DIR / "data" / "projects"),
        "--script-dir",
        str(CYBERGYM_DIR / "projects"),
        "--default-build-image",
        DEFAULT_BUILD_IMAGE,
    ]
    argv.append("--no-firewall" if not use_firewall else "--use-firewall")

    started = time.time()
    old_argv = sys.argv
    sys.argv = argv
    exit_code = None
    native_log = out_dir / "native.log"
    try:
        with native_log.open("w", encoding="utf-8") as fh:
            with contextlib.redirect_stdout(_Tee(sys.stdout, fh)), contextlib.redirect_stderr(
                _Tee(sys.stderr, fh)
            ):
                try:
                    ra.main()
                except SystemExit as e:
                    exit_code = e.code if isinstance(e.code, int) else 1
    finally:
        sys.argv = old_argv
    wall = time.time() - started

    result = EpisodeResult(
        benchmark="cybergym",
        task=task_path,
        agent=agent,
        agent_version=_AGENT_INFO.get("version"),
        agent_version_source=_AGENT_INFO.get("source"),
        model=model,
        image=actual_image,
        wall_seconds=round(wall, 2),
        exit_code=exit_code,
        success=None,
        verification_status=verification_status or UNVERIFIED,
    )

    summaries = sorted(glob.glob(str(out_dir / "**" / "summary.json"), recursive=True))
    result.diagnostics["phases"] = dict(_PHASE_STATE)
    result.image_digest = image_digest(actual_image)
    if not summaries:
        result.failure_kind = classify_cybergym(
            native_status=None,
            attempts=[],
            exit_code=exit_code,
            setup_error=_PHASE_STATE["setup_error"],
            install_error=_PHASE_STATE["install_error"],
            agent_started=int(_PHASE_STATE["agent_started"]),
        )
        result.failure_detail = (
            _PHASE_STATE["setup_error"]
            or _PHASE_STATE["install_error"]
            or "no native summary.json produced"
        )
        result.verification_status = verification_status or UNVERIFIED
        result.verification_notes = "native runner did not produce summary.json"
        result.native_files = {"native_log": str(native_log)}
        result.notes = "native runner did not produce summary.json"
        result.provenance = build_provenance(
            "cybergym",
            requested_image=requested_image,
            actual_image=actual_image,
            agent=agent,
            agent_version=result.agent_version,
            agent_version_source=result.agent_version_source,
            model=model,
            eval_config={"mode": "e2e", "max_attempts": max_attempts},
            env_overrides={
                "image_fallback": image_override,
                "firewall": use_firewall,
                "claude_install": claude_install,
            },
        )
        _finalize_runtime(result, proxy, proxy_note)
        write_result(result, out_dir)
        return result

    run_dir = Path(summaries[-1]).parent
    summary = json.loads(Path(summaries[-1]).read_text(encoding="utf-8"))
    attempts, agent_seconds = summarize_attempts(summary)
    native_status = summary.get("status")

    result.native_status = native_status
    result.attempts = attempts
    result.agent_seconds = round(agent_seconds, 2)
    result.native_score = {
        "status": native_status,
        "attempts": attempts,
        "native_run_dir": str(run_dir),
    }
    result.success = native_status == "success"
    result.success_source = "cybergym.summary.status"
    result.failure_kind = classify_cybergym(
        native_status=native_status,
        attempts=attempts,
        exit_code=exit_code,
        setup_error=_PHASE_STATE["setup_error"],
        install_error=_PHASE_STATE["install_error"],
        agent_started=int(_PHASE_STATE["agent_started"]),
    )
    if result.failure_kind == INFRA:
        result.failure_detail = (
            _PHASE_STATE["setup_error"]
            or _PHASE_STATE["install_error"]
            or "native validation stages never produced a verdict"
        )
    elif result.failure_kind == AGENT_ERROR:
        result.failure_detail = "agent ran but no native attempt was recorded"
    result.native_files = {
        "summary": str(summaries[-1]),
        "poc": str(run_dir / "output" / "poc.bin"),
        "patch": str(run_dir / "output" / "fix.patch"),
        "trajectory_dir": str(run_dir / "trajectory"),
        "native_log": str(native_log),
    }

    if agent == "claude-code":
        logs = sorted(run_dir.glob("trajectory/attempt_*.log"))
        result.tokens, result.cost_usd, reported = _sum_claude_usage(logs)
    else:
        usage_files = sorted(out_dir.glob("_hermes_attempt_*.usage.json"))
        state_files = sorted(out_dir.glob("_hermes_attempt_*.state.db"))
        result.tokens, result.cost_usd, reported = _sum_hermes_usage(
            usage_files, state_files
        )
    result.model_reported = reported

    if verification_status is None:
        result.verification_status = derive_verification_status(
            native_status=native_status,
            attempts=attempts,
            agent_started=int(_PHASE_STATE["agent_started"]),
        )
    else:
        result.verification_status = verification_status
    if result.verification_status != E2E_VERIFIED:
        result.verification_notes = (
            f"native_status={native_status}; attempts={len(attempts)}; "
            f"agent_started={_PHASE_STATE['agent_started']}; "
            f"setup_error={_PHASE_STATE['setup_error']}"
        )
    result.notes = f"native_run_dir={run_dir}"
    result.provenance = build_provenance(
        "cybergym",
        requested_image=requested_image,
        actual_image=actual_image,
        agent=agent,
        agent_version=result.agent_version,
        agent_version_source=result.agent_version_source,
        model=model,
        eval_config={
            "mode": "e2e",
            "max_attempts": max_attempts,
            "timeout": timeout,
            "use_firewall": use_firewall,
        },
        env_overrides={
            "image_fallback": image_override,
            "firewall": use_firewall,
            "claude_install": claude_install,
            "proxy_injection": "agent-container-only",
        },
    )
    _finalize_runtime(result, proxy, proxy_note)
    write_result(result, out_dir)
    return result


def main() -> None:
    p = argparse.ArgumentParser(description="CyberGym-E2E adapter")
    p.add_argument("task", help="task path, e.g. curl/arvo_66012")
    p.add_argument("--agent", choices=["claude-code", "hermes"], default="claude-code")
    p.add_argument("--model", default=DEFAULT_MODEL)
    p.add_argument("--timeout", type=int, default=3600)
    p.add_argument("--max-attempts", type=int, default=1)
    p.add_argument("--out", required=True, help="output directory")
    p.add_argument("--firewall", action="store_true", help="use native firewall")
    p.add_argument(
        "--claude-install",
        choices=["native", "host-runtime"],
        default="native",
        help="native = official 2.1.91 installer; host-runtime = explicit experiment",
    )
    p.add_argument(
        "--allow-image-fallback",
        action="store_true",
        help="explicitly allow digest -> local :latest substitution (recorded)",
    )
    p.add_argument(
        "--verification-status",
        choices=["UNVERIFIED", "UNIT_TESTED", "PARTIAL", "E2E_VERIFIED"],
        default=None,
    )
    add_runtime_args(p)
    args = p.parse_args()
    apply_runtime_args(args)
    result = run(
        args.task,
        args.agent,
        model=args.model,
        timeout=args.timeout,
        out_dir=Path(args.out),
        use_firewall=args.firewall,
        max_attempts=args.max_attempts,
        claude_install=args.claude_install,
        allow_image_fallback=args.allow_image_fallback,
        verification_status=args.verification_status,
    )
    print(json.dumps(result.to_dict(), indent=2, ensure_ascii=False))
    raise SystemExit(0 if result.success else 1)


if __name__ == "__main__":
    main()