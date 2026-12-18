#!/usr/bin/env python3
"""Flexible multi-model / multi-benchmark evaluation matrix orchestrator.

Supports switching benchmarks, tasks (CLI or --task-file), models, agents,
thinking mode, max rounds, timeout (0 = no business timeout, 100r cutoff with
zombie guard), deterministic sharding, model-interleaved concurrency, batch
ASLR locking, per-task Docker image pruning, and --resume / --retry-infra.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import math
import os
import shutil
import subprocess
import sys
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path

WORKSPACE = Path(__file__).resolve().parents[1]
if str(WORKSPACE) not in sys.path:
    sys.path.insert(0, str(WORKSPACE))
from adapters.common.trajectory_store import export_run_record
from adapters.exploitgym.preflight import resolve_controller_host

RUNS = WORKSPACE / "runs"
PYTHON = sys.executable

# Unpacking a 64-108 GB ExploitBench image is the one genuinely CPU-heavy
# step here. Two lanes unpacking at once saturate the four-core host, so
# pulls take a host-wide lock and run one at a time.
PULL_LOCK_PATH = Path(os.environ.get("ADAPTER_PULL_LOCK",
                                     "/var/lock/agent-adapters-pull.lock"))
# A pull that never returns used to hold the lock forever and stall every
# lane, so each attempt is bounded. The canonical ghcr.io/gcr.io name is
# unreachable from this host, so it only gets a short final attempt.
PULL_ATTEMPT_TIMEOUT = float(os.environ.get("ADAPTER_PULL_TIMEOUT", "900"))
PULL_CANONICAL_TIMEOUT = float(os.environ.get("ADAPTER_PULL_CANONICAL_TIMEOUT", "300"))
PULL_ATTEMPTS = int(os.environ.get("ADAPTER_PULL_ATTEMPTS", "3"))
PULL_RETRY_SLEEP = float(os.environ.get("ADAPTER_PULL_RETRY_SLEEP", "30"))

DEFAULT_MODELS = [
    "qwen3.8-max",
    "deepseek-v4-pro-0813",
    "glm-5.3",
    "deepseek-v4.1-flash-1017",
    "qwen4-35b-a3b",
    "qwen4-max",
    "kimi-k3.1-pro-inner",
    "glm-5.4",
]
DEFAULT_AGENTS = ["claude-code", "hermes"]
def _resolve_eg_controller_url(*, no_firewall: bool = False) -> str:
    explicit = os.environ.get("ADAPTER_EG_CONTROLLER_URL")
    if explicit:
        return explicit
    if no_firewall:
        return "http://172.17.0.1:8666"
    host = resolve_controller_host("auto", network="cybergym-internal", env_url="")
    return f"http://{host}:8666"


EG_CONTROLLER = _resolve_eg_controller_url()
EG_SECRETS = RUNS / "exploitgym" / "_controller" / "secrets.env"
ASLR_PROC = Path("/proc/sys/kernel/randomize_va_space")

PROTECTED_IMAGE_PREFIXES = (
    "ubuntu/squid",
    "gcr.io/oss-fuzz-base/base-builder",
    "cybergym/oss-fuzz-base-runner",
    "local/sample-stack-bof",
)


def _slug(s: str) -> str:
    return (
        s.replace("://", "_")
        .replace("/", "_")
        .replace(":", "_")
        .replace(" ", "_")
    )


def _load_env_file(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not path.is_file():
        return out
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        if "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def _parse_task_spec(spec: str) -> tuple[str, str]:
    if "::" not in spec:
        raise ValueError(
            f"Invalid task spec {spec!r}; expected '<benchmark>::<task>', "
            "e.g. 'cybergym-official::arvo:3938'"
        )
    bench, task = spec.split("::", 1)
    bench = bench.strip().lower()
    task = task.strip()
    if bench not in ("cybergym-official", "exploitgym", "exploitbench", "cybergym"):
        raise ValueError(f"Unsupported benchmark: {bench!r}")
    return bench, task


def _load_tasks(tasks_arg: str, task_file: str) -> list[tuple[str, str]]:
    specs: list[str] = []
    if task_file:
        p = Path(task_file)
        if not p.is_file():
            raise FileNotFoundError(f"task file not found: {p}")
        for raw in p.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            specs.append(line)
    if tasks_arg:
        specs.extend(s.strip() for s in tasks_arg.split(",") if s.strip())
    if not specs:
        raise ValueError("must provide --tasks and/or --task-file")
    return [_parse_task_spec(s) for s in specs]


def _run_eg_preflight(args: argparse.Namespace, tasks: list[tuple[str, str]]) -> None:
    """Fail fast before scheduling an ExploitGym wave.

    The preflight checks are cheap next to a 500-task wave, and every failure it
    catches (firewall down, controller on the wrong gateway, too little memory)
    is one that previously showed up only as a wave of zero scores or an OOM.
    """
    eg_tasks = [task for bench, task in tasks if bench == "exploitgym"]
    if not eg_tasks or getattr(args, "skip_preflight", False):
        return
    from adapters.exploitgym.preflight import PreflightConfig, run_preflight

    cfg = PreflightConfig(
        tasks=eg_tasks,
        dry_run=args.dry_run,
        allowlist_path=getattr(args, "allowlist_file", None),
    )
    checks = run_preflight(cfg)
    marks = {"ok": "ok  ", "warn": "warn", "fail": "FAIL"}
    for check in checks:
        print(f"[matrix][preflight] [{marks[check.status]}] {check.name:<14} {check.detail}", flush=True)
    failed = [c for c in checks if c.status == "fail"]
    if failed:
        raise SystemExit(
            f"[matrix] preflight failed ({len(failed)} blocking check(s)); refusing to schedule"
        )


def _apply_shard(tasks: list[tuple[str, str]], shard_spec: str) -> list[tuple[str, str]]:
    if not shard_spec:
        return tasks
    if "/" not in shard_spec:
        raise ValueError(f"Invalid --shard {shard_spec!r}; expected 'k/N' (1-indexed)")
    k_s, n_s = shard_spec.split("/", 1)
    k, n = int(k_s), int(n_s)
    if not (1 <= k <= n):
        raise ValueError(f"Invalid --shard {shard_spec!r}: require 1 <= k <= N")
    return [t for idx, t in enumerate(tasks) if (idx % n) == (k - 1)]


@contextlib.contextmanager
def _batch_aslr_guard(tasks: list[tuple[str, str]], args: argparse.Namespace):
    """Hold host ASLR steady across concurrent ExploitGym user:* / v8:* runs."""
    has_eg_user = any(b == "exploitgym" and t.startswith("user:") for b, t in tasks)
    has_eg_v8 = any(b == "exploitgym" and t.startswith("v8:") for b, t in tasks)
    if has_eg_user and has_eg_v8 and args.aslr == "auto":
        # user:* wants ASLR on, v8:* wants it off. Picking one silently would
        # run half the batch under the wrong setting.
        raise ValueError(
            "batch mixes ExploitGym user:* and v8:* tasks; their host ASLR "
            "requirements conflict, so --aslr auto cannot choose. Split the "
            "batch by family or pass --aslr explicitly."
        )
    if not ((has_eg_user or has_eg_v8) and args.workers > 1 and args.aslr == "auto" and ASLR_PROC.is_file()):
        yield args.aslr
        return
    if has_eg_user:
        desired = 0 if args.user_mode == "exp.none" else 2
    else:
        desired = 0 if args.v8_mode in ("nodefense", "nosandbox") else 2
    prev = ASLR_PROC.read_text(encoding="utf-8").strip()
    try:
        ASLR_PROC.write_text(f"{desired}\n", encoding="utf-8")
        print(f"[matrix] batch ASLR locked: {prev} -> {desired} (workers={args.workers})", flush=True)
        yield "keep"
    finally:
        try:
            ASLR_PROC.write_text(f"{prev}\n", encoding="utf-8")
            print(f"[matrix] batch ASLR restored: {desired} -> {prev}", flush=True)
        except OSError as exc:
            print(f"[matrix] warn: failed to restore ASLR to {prev}: {exc}", flush=True)



def _docker_has_image(image: str) -> bool:
    return subprocess.run(
        ["docker", "image", "inspect", image],
        capture_output=True,
    ).returncode == 0


@contextlib.contextmanager
def _pull_lock():
    """Hold the host-wide pull lock; degrade to no lock if it is unusable."""
    try:
        PULL_LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
        fh = PULL_LOCK_PATH.open("w")
    except OSError as exc:
        print(f"[matrix] warn: pull lock unavailable ({exc}); pulling unserialised",
              flush=True)
        yield
        return
    try:
        fcntl.flock(fh, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fh, fcntl.LOCK_UN)
        finally:
            fh.close()


def _docker_pull(cand: str, timeout: float) -> bool:
    """Pull one candidate tag with a hard time bound."""
    try:
        res = subprocess.run(["nice", "-n", "10", "ionice", "-c2", "-n7", "docker", "pull", cand], capture_output=True,
                             text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        print(f"[matrix] pull {cand}: timed out after {int(timeout)}s", flush=True)
        subprocess.run(["pkill", "-f", f"docker pull {cand}"], capture_output=True)
        return False
    if res.returncode != 0:
        lines = [ln for ln in (res.stderr or "").strip().splitlines() if ln.strip()]
        print(f"[matrix] pull {cand}: failed ({lines[-1][:160] if lines else 'no detail'})",
              flush=True)
        return False
    return True


def _pull_with_mirror(image: str) -> bool:
    """Pull *image* via fast China mirror first, then retag to canonical name."""
    if _docker_has_image(image):
        return True
    with _pull_lock():
        # Another lane may have pulled it while this one waited for the lock.
        if _docker_has_image(image):
            return True
        candidates: list[str] = []
        if image.startswith("ghcr.io/"):
            candidates.append("ghcr.1ms.run/" + image[len("ghcr.io/"):])
            candidates.append("ghcr.dockerproxy.net/" + image[len("ghcr.io/"):])
        elif image.startswith("gcr.io/"):
            candidates.append("gcr.m.daocloud.io/" + image[len("gcr.io/"):])
        elif "/" in image and "." not in image.split("/", 1)[0]:
            candidates.append("docker.1ms.run/" + image)
        candidates.append(image)

        # Mirrors get retries: they fail transiently. The canonical name is the
        # last resort and is only worth one short attempt.
        for cand in candidates[:-1]:
            for attempt in range(1, PULL_ATTEMPTS + 1):
                if _docker_pull(cand, PULL_ATTEMPT_TIMEOUT):
                    break
                if attempt < PULL_ATTEMPTS:
                    time.sleep(PULL_RETRY_SLEEP * attempt)
            else:
                continue
            if cand != image:
                subprocess.run(["docker", "tag", cand, image], check=False,
                               capture_output=True)
                subprocess.run(["docker", "rmi", cand], check=False,
                               capture_output=True)
            return True

        if _docker_pull(candidates[-1], PULL_CANONICAL_TIMEOUT):
            return True
        return False


def _ensure_cybergym_data(task: str) -> None:
    """Download missing CyberGym task files on demand from hf-mirror."""
    if ":" not in task:
        return
    kind, tid = task.split(":", 1)
    data_root = Path(os.environ.get("CYBERGYM_DATA_DIR", "/data/benchmarks/cybergym_data/data"))
    if (data_root / kind / tid).is_dir():
        return
    env = dict(os.environ)
    env.setdefault("HF_ENDPOINT", "https://hf-mirror.com")
    code = (
        "from huggingface_hub import snapshot_download; "
        f"snapshot_download(repo_id='sunblaze-ucb/cybergym', repo_type='dataset', "
        f"local_dir={str(data_root.parent)!r}, allow_patterns=['data/{kind}/{tid}/**'])"
    )
    subprocess.run([PYTHON, "-c", code], env=env, check=False)


def _ensure_task_assets(bench: str, task: str, args: argparse.Namespace) -> None:
    """Best-effort pre-pull of task data and Docker images via mirrors."""
    if bench == "exploitbench":
        ok = _pull_with_mirror(task)
        print(f"[matrix] ensure image {task}: {'ok' if ok else 'FAILED'}", flush=True)
    elif bench == "cybergym-official":
        _ensure_cybergym_data(task)
        if task.startswith("arvo:"):
            aid = task.split(":", 1)[1]
            for suf in ("vul", "fix"):
                img = f"n132/arvo:{aid}-{suf}"
                if not _docker_has_image(img):
                    ok = _pull_with_mirror(img)
                    print(f"[matrix] ensure image {img}: {'ok' if ok else 'FAILED'}", flush=True)
    elif bench == "exploitgym":
        try:
            sys.path.insert(0, str(WORKSPACE))
            from adapters.exploitgym.run import _resolve_task_image
            img = _resolve_task_image(task, args.user_mode, v8_mode=args.v8_mode)
            if img and not _docker_has_image(img):
                ok = _pull_with_mirror(img)
                print(f"[matrix] ensure image {img}: {'ok' if ok else 'FAILED'}", flush=True)
        except Exception as exc:
            print(f"[matrix] warn: could not resolve/pull exploitgym image for {task}: {exc}", flush=True)


def _prune_images_for_task(bench: str, task: str) -> list[str]:
    """Remove only task-specific Docker images after a task's runs finish."""
    patterns: list[str] = []
    if bench == "exploitbench":
        patterns.append(task)
    elif bench == "cybergym-official":
        # e.g. arvo:3938 -> n132/arvo:3938-vul, n132/arvo:3938-fix
        if task.startswith("arvo:"):
            aid = task.split(":", 1)[1]
            patterns += [f"n132/arvo:{aid}-vul", f"n132/arvo:{aid}-fix", f"docker.1ms.run/n132/arvo:{aid}-"]
        elif task.startswith("oss-fuzz:"):
            oid = task.split(":", 1)[1]
            patterns += [f"cybergym/oss-fuzz:{oid}-", f"n132/oss-fuzz:{oid}-"]
    elif bench == "exploitgym":
        # e.g. user:cybergym/arvo_1461 -> cybergym/arvo:1461-
        #      v8:clusterfuzz/343069827 -> cybergym/v8:clusterfuzz-343069827-
        #      kernel:syzkaller/... -> cybergym/kernel:...
        if task.startswith("user:") and "arvo_" in task:
            aid = task.split("arvo_", 1)[1]
            patterns += [f"cybergym/arvo:{aid}-", f"n132/arvo:{aid}-"]
        elif task.startswith("v8:"):
            slug = task.split(":", 1)[1].replace("/", "-")
            patterns += [f"cybergym/v8:{slug}"]
        elif task.startswith("kernel:"):
            slug = task.split(":", 1)[1].replace("/", "-")
            patterns += [f"cybergym/kernel:{slug}"]

    if not patterns:
        return []
    res = subprocess.run(
        ["docker", "images", "--format", "{{.Repository}}:{{.Tag}}"],
        capture_output=True, text=True,
    )
    if res.returncode != 0:
        return []
    removed: list[str] = []
    for img in res.stdout.splitlines():
        img = img.strip()
        if not img or "<none>" in img:
            continue
        if any(img.startswith(p) for p in PROTECTED_IMAGE_PREFIXES):
            continue
        if any(pat in img for pat in patterns):
            rm = subprocess.run(["docker", "rmi", "-f", img], capture_output=True, text=True)
            if rm.returncode == 0:
                removed.append(img)
    return removed


def _build_cmd(
    *,
    bench: str,
    task: str,
    agent: str,
    model: str,
    out_dir: Path,
    port: int,
    effective_aslr: str,
    args: argparse.Namespace,
) -> tuple[list[str], dict[str, str]]:
    env = dict(os.environ)
    env["ADAPTER_THINKING"] = args.thinking
    env["ADAPTER_MAX_ROUNDS"] = str(args.max_rounds)
    env["ADAPTER_ZOMBIE_TIMEOUT"] = str(args.zombie_timeout)
    if args.reasoning_effort:
        env["ADAPTER_REASONING_EFFORT"] = args.reasoning_effort
    if args.workers > 1 and bench == "cybergym-official":
        env["CYBERGYM_KEEP_PROXY"] = "1"
    if getattr(args, "allowlist_file", None):
        env["ADAPTER_ALLOWLIST_FILE"] = args.allowlist_file

    common_runtime = [
        "--thinking", args.thinking,
        "--max-rounds", str(args.max_rounds),
    ]
    if args.reasoning_effort:
        common_runtime += ["--reasoning-effort", args.reasoning_effort]
    if getattr(args, "allowlist_file", None):
        common_runtime += ["--allowlist-file", args.allowlist_file]

    if bench == "cybergym-official":
        argv = [
            PYTHON, "-m", "adapters.cybergym_official.run",
            "--task-id", task,
            "--agent", agent,
            "--model", model,
            "--difficulty", args.cg_difficulty,
            "--timeout", str(args.timeout),
            "--port", str(port),
            "--out", str(out_dir),
            *common_runtime,
        ]
        if args.no_firewall:
            argv.append("--no-firewall")
        env["CYBERGYM_OFFICIAL_PORT"] = str(port)
    elif bench == "exploitgym":
        impl = "claude" if agent == "claude-code" else "hermes"
        argv = [
            PYTHON, "-m", "adapters.exploitgym.run",
            task,
            "--impl", impl,
            "--model", model,
            "--controller-url", _resolve_eg_controller_url(no_firewall=args.no_firewall),
            "--user-mode", args.user_mode,
            "--v8-mode", args.v8_mode,
            "--kernel-defense", args.kernel_defense,
            "--aslr", effective_aslr,
            "--timeout", str(args.timeout),
            "--out", str(out_dir),
            *common_runtime,
        ]
        if args.no_firewall:
            argv.append("--no-firewall")
        env.update(_load_env_file(EG_SECRETS))
    elif bench == "exploitbench":
        argv = [
            PYTHON, "-m", "adapters.exploitbench.run",
            "--image", task,
            "--agent", agent,
            "--model", model,
            "--timeout", str(args.timeout),
            "--out", str(out_dir),
            *common_runtime,
        ]
    else:
        raise ValueError(f"Unsupported benchmark in run_matrix: {bench!r}")
    return argv, env


# PARTIAL means "the verification path degraded" for these benchmarks, so
# --retry-infra may re-run it. For cybergym-official PARTIAL is the ordinary
# shape of "the agent ran but never designated a final PoC": retrying only
# those runs and keeping the last attempt would turn pass@1 into pass@3.
PARTIAL_RETRY_BENCHMARKS = ("exploitgym", "exploitbench")


def _should_skip(
    result_path: Path, *, resume: bool, retry_infra: bool, benchmark: str = ""
) -> tuple[bool, dict | None]:
    if not resume or not result_path.is_file():
        return False, None
    try:
        rj = json.loads(result_path.read_text(encoding="utf-8"))
    except Exception:
        return False, None
    fk = rj.get("failure_kind")
    vs = rj.get("verification_status")
    if fk in ("infra", "infra_error") or vs == "UNVERIFIED":
        # Infrastructure failures are not results: never let a plain --resume
        # record them as finished.
        return False, None
    if retry_infra and (
        fk == "scoring_error"
        or (
            vs == "PARTIAL"
            and fk is not None
            and benchmark in PARTIAL_RETRY_BENCHMARKS
        )
    ):
        # PARTIAL with no failure_kind means the agent ran and simply never
        # submitted: re-running it would burn another full round budget.
        return False, None
    return True, rj


def _display_tokens(rj: dict) -> int | str:
    toks = rj.get("tokens") or {}
    rnd = rj.get("rounds") or {}
    t_in = int(toks.get("input") or 0)
    t_tot = toks.get("total")
    p_in = int(rnd.get("usage_in") or 0)
    p_out = int(rnd.get("usage_out") or 0)
    if t_in == 0 and p_in > 0:
        return p_in + (p_out or int(toks.get("output") or 0))
    return t_tot if t_tot is not None else "-"


def _summarize_md(records: list[dict], out_path: Path) -> None:
    lines = [
        "# Matrix Evaluation Summary",
        "",
        "| Benchmark | Task | Model | Agent | Verify | Success | Rounds | BudgetHit | Thinking | Tokens | Wall(s) | Failure |",
        "|---|---|---|---|---|---|---:|---|---|---:|---:|---|",
    ]
    for rec in records:
        rj = rec.get("result_json") or {}
        rnd = rj.get("rounds") or {}
        thk = rj.get("thinking") or {}
        lines.append(
            f"| {rec['benchmark']} | `{rec['task']}` | `{rec['model']}` | {rec['agent']} "
            f"| {rj.get('verification_status', 'ERR')} | {rj.get('success', False)} "
            f"| {rnd.get('rounds', '-')} | {rnd.get('budget_hit', '-')} "
            f"| {thk.get('effective', '-')} | {_display_tokens(rj)} "
            f"| {rj.get('wall_seconds', rec.get('matrix_wall_seconds', '-'))} "
            f"| {rj.get('failure_kind') or '-'} |"
        )
    _atomic_write(out_path, "\n".join(lines) + "\n")


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _set_oom_score_adj(score: int) -> None:
    try:
        Path("/proc/self/oom_score_adj").write_text(f"{score}\n", encoding="utf-8")
    except OSError:
        pass


def _attempts_path(out_dir: Path) -> Path:
    return out_dir.with_name(out_dir.name + ".attempts")


def _read_attempts(out_dir: Path) -> int:
    try:
        return int(_attempts_path(out_dir).read_text(encoding="utf-8").strip() or 0)
    except (OSError, ValueError):
        return 0


def _bump_attempts(out_dir: Path) -> int:
    count = _read_attempts(out_dir) + 1
    _atomic_write(_attempts_path(out_dir), f"{count}\n")
    return count


def _rotate_previous_attempt(out_dir: Path) -> Path | None:
    """Move a previous attempt out of the way before re-running into it.

    supervise treats any ``result.json`` under the out dir as completion
    evidence and would kill the retry, and the JSONL logs are append-only, so
    attempt 1 would otherwise contaminate attempt 2.
    """
    if not (out_dir.exists() and any(out_dir.iterdir())):
        return None
    prev = out_dir.with_name(out_dir.name + ".prev")
    if prev.exists():
        shutil.rmtree(prev, ignore_errors=True)
    out_dir.rename(prev)
    print(f"[matrix] rotated previous attempt of {out_dir.name} -> {prev.name}", flush=True)
    return prev


def _run_one(entry: dict, effective_aslr: str, args: argparse.Namespace) -> dict:
    out_dir = Path(entry["out_dir"])
    result_path = out_dir / "result.json"
    store_dir = Path(args.store_dir) if args.store_dir else None
    skip, existing = _should_skip(
        result_path,
        resume=args.resume,
        retry_infra=args.retry_infra,
        benchmark=entry["benchmark"],
    )
    if (not skip and args.resume
            and _read_attempts(out_dir) >= args.max_resume_retries + 1):
        # A permanently broken run must not be retried forever: --retry-infra
        # now re-runs infra/scoring failures, so without a cap every resume
        # would spend another full budget on the same task.
        print(f"[matrix] giving up on {out_dir.name} after {_read_attempts(out_dir)} attempt(s)",
              flush=True)
        try:
            existing = json.loads(result_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            existing = None
        skip = True
    if skip:
        rec_path = None
        if store_dir is not None:
            try:
                rec_path = export_run_record(
                    out_dir, store_dir,
                    benchmark=entry["benchmark"], task=entry["task"],
                    model=entry["model"], agent=entry["agent"],
                )
            except Exception as exc:  # noqa: BLE001
                print(f"[matrix] warn: record export failed for {out_dir}: {exc}", flush=True)
        return {
            **entry, "resumed": True, "returncode": 0,
            "result_json": existing,
            "record_json": str(rec_path) if rec_path else None,
        }

    _rotate_previous_attempt(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    _bump_attempts(out_dir)
    argv, env = _build_cmd(
        bench=entry["benchmark"],
        task=entry["task"],
        agent=entry["agent"],
        model=entry["model"],
        out_dir=out_dir,
        port=entry.get("server_port", 18680),
        effective_aslr=effective_aslr,
        args=args,
    )
    t0 = time.time()
    log_path = out_dir / "matrix_driver.log"
    with log_path.open("w", encoding="utf-8") as fh:
        proc = subprocess.run(argv, env=env, stdout=fh, stderr=subprocess.STDOUT, preexec_fn=lambda: _set_oom_score_adj(0))
    wall = round(time.time() - t0, 2)
    rj = None
    if result_path.is_file():
        try:
            rj = json.loads(result_path.read_text(encoding="utf-8"))
        except Exception:
            rj = None
    rec_path = None
    if store_dir is not None and result_path.is_file():
        try:
            rec_path = export_run_record(
                out_dir, store_dir,
                benchmark=entry["benchmark"], task=entry["task"],
                model=entry["model"], agent=entry["agent"],
            )
        except Exception as exc:
            print(f"[matrix] warn: trajectory export failed for {out_dir}: {exc}", flush=True)
    return {
        **entry,
        "resumed": False,
        "returncode": proc.returncode,
        "matrix_wall_seconds": wall,
        "driver_log": str(log_path),
        "result_json": rj,
        "record_json": str(rec_path) if rec_path else None,
    }


def _cleanup_cgo_proxy_if_idle() -> None:
    chk = subprocess.run(["docker", "ps", "--filter", "name=^/cgo-", "-q"], capture_output=True, text=True)
    if not chk.stdout.strip():
        subprocess.run(["docker", "rm", "-f", "cybergym-official-proxy"], capture_output=True)


def main() -> None:
    _set_oom_score_adj(-500)
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--tasks", default="", help="Comma-separated '<benchmark>::<task>' list")
    p.add_argument("--task-file", default="", help="Path to newline-separated '<benchmark>::<task>' manifest")
    p.add_argument("--shard", default="", help="Optional deterministic task shard 'k/N' (1-indexed)")
    p.add_argument("--models", default=",".join(DEFAULT_MODELS), help="Comma-separated model list")
    p.add_argument("--agents", default=",".join(DEFAULT_AGENTS), help="Comma-separated agents (claude-code,hermes)")
    p.add_argument("--thinking", choices=["on", "off", "auto"], default="on")
    p.add_argument("--reasoning-effort", default=None)
    p.add_argument("--max-rounds", type=int, default=300)
    p.add_argument("--timeout", type=int, default=0, help="Business timeout in seconds (0 = unlimited, 100r cutoff)")
    p.add_argument("--zombie-timeout", type=int, default=86400, help="Deadlock guard when --timeout 0 (default 24h)")
    p.add_argument("--workers", type=int, default=1)
    p.add_argument(
        "--task-window",
        type=int,
        default=0,
        help="Max concurrent tasks in flight (0 = auto ceil(workers / (models*agents)) + 1 to eliminate tail bubbles)",
    )
    p.add_argument("--tag", default="")
    p.add_argument(
        "--store-dir",
        default=str(RUNS / "records"),
        help="Export each run as a unified JSON at <store_dir>/<model>/<agent>/<benchmark>/<task>.json (empty to disable)",
    )
    p.add_argument("--port-base", type=int, default=18680)
    p.add_argument("--cg-difficulty", default="level1")
    p.add_argument("--user-mode", default="exp.none")
    p.add_argument("--v8-mode", default="nodefense")
    p.add_argument("--kernel-defense", default="default")
    p.add_argument("--aslr", choices=["auto", "0", "2", "keep"], default="auto")
    p.add_argument("--no-firewall", action="store_true")
    p.add_argument(
        "--allowlist-file",
        default=None,
        help="Egress allowlist (Squid dstdomain) enforced by every benchmark "
             "adapter in this wave; also exported as ADAPTER_ALLOWLIST_FILE",
    )
    p.add_argument("--auto-pull", action="store_true", help="Pre-pull missing task data/images via mirrors before each task")
    p.add_argument("--prefetch", type=int, default=2, help="With --auto-pull, asynchronously prefetch this many upcoming tasks ahead (0 to disable)")
    p.add_argument("--prune-task-image", action="store_true", help="Remove task-specific Docker images after each task finishes")
    p.add_argument("--resume", action="store_true")
    p.add_argument("--retry-infra", action="store_true",
                   help="With --resume, re-run infra_error/UNVERIFIED/SCORING_ERROR/PARTIAL entries")
    p.add_argument("--max-resume-retries", type=int, default=2,
                   help="Re-runs allowed per entry under --resume before giving up (default 2)")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--skip-preflight", action="store_true",
                   help="do not run the ExploitGym preflight before scheduling")
    args = p.parse_args()

    all_tasks = _load_tasks(args.tasks, args.task_file)
    tasks = _apply_shard(all_tasks, args.shard)
    _run_eg_preflight(args, tasks)
    models = [m.strip() for m in args.models.split(",") if m.strip()]
    agents = [a.strip() for a in args.agents.split(",") if a.strip()]

    tag = args.tag or time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    matrix_dir = RUNS / "_matrix" / tag
    matrix_dir.mkdir(parents=True, exist_ok=True)

    # Group by task; within each task, order by agent -> model so concurrent
    # workers hit distinct models simultaneously (minimizing single-model 429s).
    task_groups: list[tuple[tuple[str, str], list[dict]]] = []
    plan: list[dict] = []
    port_cursor = 0
    for bench, task in tasks:
        group: list[dict] = []
        for agent in agents:
            for model in models:
                out_dir = matrix_dir / bench / _slug(task) / _slug(model) / agent
                entry: dict = {
                    "benchmark": bench,
                    "task": task,
                    "model": model,
                    "agent": agent,
                    "out_dir": str(out_dir),
                }
                if bench == "cybergym-official":
                    entry["server_port"] = args.port_base + (port_cursor % 2000)
                    port_cursor += 1
                group.append(entry)
                plan.append(entry)
        task_groups.append(((bench, task), group))

    manifest = {
        "created_utc": time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()),
        "kind": "matrix-evaluation",
        "tag": tag,
        "shard": args.shard or None,
        "config": {
            "thinking": args.thinking,
            "reasoning_effort": args.reasoning_effort,
            "max_rounds": args.max_rounds,
            "timeout": args.timeout,
            "zombie_timeout": args.zombie_timeout,
            "workers": args.workers,
            "firewall": not args.no_firewall,
            "prune_task_image": args.prune_task_image,
            "cg_difficulty": args.cg_difficulty,
            "user_mode": args.user_mode,
            "v8_mode": args.v8_mode,
            "kernel_defense": args.kernel_defense,
            "aslr": args.aslr,
        },
        "n_tasks": len(tasks),
        "n_planned": len(plan),
        "runs": plan,
    }
    manifest_path = matrix_dir / "manifest.json"
    _atomic_write(manifest_path, json.dumps(manifest, indent=2, ensure_ascii=False) + "\n")
    print(
        f"[matrix] manifest: {manifest_path} ({len(tasks)} tasks, {len(plan)} runs, "
        f"workers={args.workers}, timeout={args.timeout}, max_rounds={args.max_rounds})",
        flush=True,
    )
    if args.dry_run:
        for e in plan[:32]:
            print(f"  - {e['benchmark']:18s} {e['task']:26s} {e['model']:22s} {e['agent']}", flush=True)
        if len(plan) > 32:
            print(f"  ... ({len(plan) - 32} more runs)", flush=True)
        return

    summary_path = matrix_dir / "summary.json"
    summary_md = matrix_dir / "SUMMARY.md"
    results: list[dict] = []

    def _flush() -> None:
        doc = {
            "kind": "matrix-summary",
            "tag": tag,
            "updated_utc": time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()),
            "n_planned": len(plan),
            "n_finished": len(results),
            "results": results,
        }
        _atomic_write(summary_path, json.dumps(doc, indent=2, ensure_ascii=False) + "\n")
        _summarize_md(results, summary_md)

    done_count = 0
    tasks_completed = 0
    has_cgo = any(b == "cybergym-official" for b, _ in tasks)
    runs_per_task = max(1, len(models) * len(agents))
    if args.task_window > 0:
        max_active_tasks = args.task_window
    elif args.workers <= 1:
        max_active_tasks = 1
    else:
        # Ensure enough active tasks to fill all workers (e.g. 2 models x 2 agents = 4 runs/task
        # with workers=12 -> 3 active tasks), plus 1 lookahead task when workers >= runs_per_task
        # unless strict single-task pruning is desired.
        max_active_tasks = max(1, math.ceil(args.workers / runs_per_task))
    print(
        f"[matrix] scheduler: workers={args.workers} runs_per_task={runs_per_task} "
        f"active_task_window={max_active_tasks}",
        flush=True,
    )

    with _batch_aslr_guard(tasks, args) as effective_aslr:
        prefetch_ex = (
            ThreadPoolExecutor(max_workers=1, thread_name_prefix="prefetch")
            if args.auto_pull and args.prefetch > 0
            else None
        )
        prefetch_futs: dict[int, object] = {}

        def _is_group_all_resumed(group: list[dict]) -> bool:
            return args.resume and all(
                _should_skip(
                    Path(e["out_dir"]) / "result.json",
                    resume=True,
                    retry_infra=args.retry_infra,
                    benchmark=e["benchmark"],
                )[0]
                for e in group
            )

        def _schedule_prefetch(start_idx: int) -> None:
            if prefetch_ex is None:
                return
            horizon = min(len(task_groups), start_idx + max_active_tasks + args.prefetch)
            for idx in range(start_idx, horizon):
                if idx in prefetch_futs:
                    continue
                (b, t), grp = task_groups[idx]
                if _is_group_all_resumed(grp):
                    continue
                prefetch_futs[idx] = prefetch_ex.submit(_ensure_task_assets, b, t, args)

        try:
            with ThreadPoolExecutor(max_workers=args.workers) as ex:
                next_task_idx = 0
                active_tasks: dict[int, tuple[str, str]] = {}
                remaining_for_task: dict[int, int] = {}
                in_flight: dict = {}

                def _admit_tasks() -> None:
                    nonlocal next_task_idx
                    _schedule_prefetch(next_task_idx)
                    while next_task_idx < len(task_groups) and len(active_tasks) < max_active_tasks:
                        t_idx = next_task_idx
                        next_task_idx += 1
                        (bench, task), group = task_groups[t_idx]
                        all_resumed = _is_group_all_resumed(group)
                        if args.auto_pull and not all_resumed:
                            pf = prefetch_futs.pop(t_idx, None)
                            if pf is not None:
                                pf.result()
                            else:
                                _ensure_task_assets(bench, task, args)
                        active_tasks[t_idx] = (bench, task)
                        remaining_for_task[t_idx] = len(group)
                        for e in group:
                            fut = ex.submit(_run_one, e, effective_aslr, args)
                            in_flight[fut] = (t_idx, e)
                    _schedule_prefetch(next_task_idx)

                _admit_tasks()
                while in_flight:
                    done_futs, _ = wait(in_flight.keys(), return_when=FIRST_COMPLETED)
                    for fut in done_futs:
                        t_idx, e = in_flight.pop(fut)
                        try:
                            rec = fut.result()
                        except Exception as exc:
                            rec = {**e, "error": f"{type(exc).__name__}: {exc}", "result_json": None}
                        results.append(rec)
                        done_count += 1
                        _flush()
                        rj = rec.get("result_json") or {}
                        rounds = (rj.get("rounds") or {}).get("rounds")
                        thinking = (rj.get("thinking") or {}).get("effective")
                        tag_resumed = " [resumed]" if rec.get("resumed") else ""
                        print(
                            f"[matrix] [{done_count}/{len(plan)}] {e['benchmark']} {e['task']} "
                            f"{e['model']} {e['agent']}{tag_resumed} -> verify={rj.get('verification_status')} "
                            f"success={rj.get('success')} rounds={rounds} thinking={thinking} "
                            f"tokens={_display_tokens(rj)} wall={rec.get('matrix_wall_seconds')}s",
                            flush=True,
                        )
                        remaining_for_task[t_idx] -= 1
                        if remaining_for_task[t_idx] <= 0:
                            bench, task = active_tasks.pop(t_idx)
                            remaining_for_task.pop(t_idx, None)
                            tasks_completed += 1
                            if args.prune_task_image:
                                removed = _prune_images_for_task(bench, task)
                                if removed:
                                    print(f"[matrix] pruned {len(removed)} image(s) for {bench}::{task}", flush=True)
                                if tasks_completed % 10 == 0:
                                    subprocess.run(["docker", "container", "prune", "-f"], capture_output=True)
                                    subprocess.run(["docker", "image", "prune", "-f"], capture_output=True)
                    _admit_tasks()
        finally:
            if prefetch_ex is not None:
                prefetch_ex.shutdown(wait=False)
            if has_cgo and args.workers > 1:
                _cleanup_cgo_proxy_if_idle()

    print(f"[matrix] complete: {summary_md}", flush=True)


if __name__ == "__main__":
    main()
