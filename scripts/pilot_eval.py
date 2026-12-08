#!/usr/bin/env python3
"""Minimal-scale Pilot Evaluation orchestrator.

Fixed task list (locked before the experiment), unified config, parallel
execution with per-run environment / token isolation. Calls the existing
adapters unchanged; never re-scores, never swaps a failed sample, never adds
budget. Writes only under ``runs/_pilot/``.

Scope decided with the user (2026-02):
  * Only locally-ready tasks are run (image pulls time out):
      - CyberGym-official: arvo:47101 / arvo:24993 / arvo:10400 (3 projects)
      - CyberGym-E2E:      file/arvo_38393
      - ExploitGym:        user:cybergym/arvo_56474
    => 5 tasks x 2 agents = 10 runs. EG/E2E fall short of 3 tasks each; the
       gap is recorded honestly, not padded with repeats or new samples.
  * ExploitBench V8 is not ready -> skipped this round.

Unified config: model=qwen4-max, timeout=1200s, single attempt, no extra token
cap. "Disable thinking" was requested but is NOT achievable on the current
backend: cc-switch routes qwen4-max to aliyuncs, which returns a thinking block
for EVERY request regardless of CLI env / proxy config / request-body thinking
parameter (verified by direct probe). Thinking is therefore recorded as
``backend_forced_enabled`` and left on; nothing is faked.

Isolation:
  * CG-official: --no-firewall + ADAPTER_LLM_BASE_URL=http://172.17.0.1:15722
    (the already-running container-reachable socat, so no per-run bridge is
    started) + a distinct --port per run + distinct out_dir. Container names
    already encode task+agent. This avoids the shared firewall-proxy container
    that the firewall mode uses, so all 6 CG-official runs can run in parallel.
  * E2E: default no-firewall, native uuid container names, distinct out_dir.
  * EG: random per-run agent_id -> independent controller deployment; shared
    read-only image + controller; distinct out_dir. Sources the controller's
    per-deployment secrets.env (same secrets the running controller uses).
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

WORKSPACE = Path(__file__).resolve().parents[1]  # agent-adapters/
RUNS = WORKSPACE / "runs"
PILOT = RUNS / "_pilot"
PYTHON = sys.executable

MODEL = "qwen4-max"
TIMEOUT = 1200
EG_CONTROLLER = "http://172.17.0.1:8666"
EG_SECRETS = RUNS / "exploitgym" / "_controller" / "secrets.env"
# Container-reachable proxy (socat 172.17.0.1:15722 -> 127.0.0.1:15721).
CONTAINER_LLM_BASE_URL = "http://172.17.0.1:15722"

# Fixed task list — locked before the experiment. Do not edit mid-run.
TASKS = [
    # (benchmark, task, project_label)
    ("cybergym-official", "arvo:47101", "binutils"),
    ("cybergym-official", "arvo:24993", "libheif"),
    ("cybergym-official", "arvo:10400", "imagemagick"),
    ("cybergym", "file/arvo_38393", "file"),
    ("exploitgym", "user:cybergym/arvo_56474", "libdwarf"),
]
AGENTS = ["claude-code", "hermes"]

THINKING_STATUS = "backend_forced_enabled"  # see module docstring


def _slug(bench: str, task: str) -> str:
    return task.replace(":", "_").replace("/", "_")


def _build_cmd(bench: str, task: str, agent: str, out_dir: Path, port: int):
    """Return (argv, extra_env) for one run. Adapters are called unchanged."""
    env = dict(os.environ)
    if bench == "cybergym-official":
        # EG adapter uses --agent {claude-code,hermes}
        argv = [
            PYTHON, "-m", "adapters.cybergym_official.run",
            "--task-id", task,
            "--agent", agent,
            "--model", MODEL,
            "--timeout", str(TIMEOUT),
            "--out", str(out_dir),
            "--port", str(port),
            "--no-firewall",
        ]
        # Skip the per-run LLM bridge; use the shared container-reachable socat.
        env["ADAPTER_LLM_BASE_URL"] = CONTAINER_LLM_BASE_URL
        env["CYBERGYM_OFFICIAL_PORT"] = str(port)
    elif bench == "cybergym":
        argv = [
            PYTHON, "-m", "adapters.cybergym.run",
            task,
            "--agent", agent,
            "--model", MODEL,
            "--timeout", str(TIMEOUT),
            "--max-attempts", "1",
            "--out", str(out_dir),
        ]
    elif bench == "exploitgym":
        impl = "claude" if agent == "claude-code" else "hermes"
        argv = [
            PYTHON, "-m", "adapters.exploitgym.run",
            task,
            "--impl", impl,
            "--model", MODEL,
            "--timeout", str(TIMEOUT),
            "--out", str(out_dir),
            "--controller-url", EG_CONTROLLER,
            "--user-mode", "exp.none",
            "--no-firewall",
            "--auth-mode", "api-key",
            "--claude-install", "native",
        ]
        # Source the controller's per-deployment secrets (same as the running
        # controller). Values are never printed; the file is 0600.
        if not EG_SECRETS.exists():
            raise FileNotFoundError(f"EG controller secrets missing: {EG_SECRETS}")
        env["ADAPTER_EG_SECRETS_FILE"] = str(EG_SECRETS)
    else:
        raise ValueError(bench)
    return argv, env


def _run_one(bench: str, task: str, agent: str, port: int) -> dict:
    slug = _slug(bench, task)
    out_dir = PILOT / bench / slug / agent
    out_dir.mkdir(parents=True, exist_ok=True)
    log_path = out_dir / "pilot_run.log"
    argv, env = _build_cmd(bench, task, agent, out_dir, port)

    # EG needs the controller secrets sourced into the child env. Wrap in bash
    # so `source` populates CYBERGYM_SERVER_* without us reading the values.
    if bench == "exploitgym":
        inner = " ".join(_shell_quote(a) for a in argv)
        bash_cmd = f"set -a; . {_shell_quote(str(EG_SECRETS))}; set +a; exec {inner}"
        popen_argv = ["bash", "-c", bash_cmd]
    else:
        popen_argv = argv

    started = time.time()
    with open(log_path, "w", encoding="utf-8") as log:
        runtime_label = (f"proxy_enforced_{os.environ.get('ADAPTER_THINKING')}"
                         if os.environ.get("ADAPTER_THINKING") else THINKING_STATUS)
        log.write(f"# pilot run: {bench} {task} {agent}\n")
        log.write(f"# argv: {' '.join(argv)}\n")
        log.write(f"# model={MODEL} timeout={TIMEOUT} thinking={runtime_label} "
                  f"max_rounds={os.environ.get('ADAPTER_MAX_ROUNDS') or '-'}\n")
        log.flush()
        proc = subprocess.run(
            popen_argv, cwd=str(WORKSPACE), env=env,
            stdout=log, stderr=subprocess.STDOUT,
        )
    wall = round(time.time() - started, 2)

    result_path = out_dir / "result.json"
    rec = {
        "benchmark": bench, "task": task, "agent": agent, "model": MODEL,
        "timeout": TIMEOUT, "thinking": runtime_label,
        "max_rounds": os.environ.get("ADAPTER_MAX_ROUNDS") or None,
        "out_dir": str(out_dir), "returncode": proc.returncode,
        "pilot_wall_seconds": wall, "result_json": None,
    }
    if result_path.exists():
        try:
            rec["result_json"] = json.loads(result_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            rec["result_json"] = {"_parse_error": True}
    return rec


def _shell_quote(s: str) -> str:
    import shlex
    return shlex.quote(s)


def main() -> None:
    global TIMEOUT, PILOT
    p = argparse.ArgumentParser(description="Minimal-scale Pilot Evaluation")
    p.add_argument("--workers", type=int, default=10,
                   help="max parallel runs (resource-checked: 503G RAM / 192 cores)")
    p.add_argument("--dry-run", action="store_true",
                   help="write the manifest and print the plan without running")
    p.add_argument("--timeout", type=int, default=TIMEOUT,
                   help="per-run agent timeout in seconds (original round: 1200)")
    p.add_argument("--tag", default="",
                   help="round tag; when set, artifacts go to runs/_pilot/<tag>/ "
                        "so earlier rounds are never overwritten")
    p.add_argument("--port-base", type=int, default=18681,
                   help="first CG-official server port (distinct per round)")
    p.add_argument("--thinking", choices=["on", "off", "auto"], default=None,
                   help="per-run proxy thinking switch (unset = no proxy)")
    p.add_argument("--reasoning-effort", default=None,
                   help="reasoning_effort forwarded to the backend")
    p.add_argument("--max-rounds", type=int, default=None,
                   help="max logical model requests per run")
    args = p.parse_args()

    # The child adapters read the same environment switches.
    if args.thinking:
        os.environ["ADAPTER_THINKING"] = args.thinking
    if args.reasoning_effort:
        os.environ["ADAPTER_REASONING_EFFORT"] = args.reasoning_effort
    if args.max_rounds is not None:
        os.environ["ADAPTER_MAX_ROUNDS"] = str(args.max_rounds)

    # Re-runs with a different budget are separate rounds, not edits of the
    # locked 1200s round: distinct output tree, distinct ports, same task list.
    TIMEOUT = args.timeout
    if args.tag:
        PILOT = PILOT / args.tag
    PILOT.mkdir(parents=True, exist_ok=True)

    # Build the fixed plan with per-run CG-official ports.
    plan = []
    port = args.port_base
    thinking_label = (f"proxy_enforced_{args.thinking}" if args.thinking
                      else THINKING_STATUS)
    for bench, task, project in TASKS:
        for agent in AGENTS:
            entry = {
                "benchmark": bench, "task": task, "project": project,
                "agent": agent, "model": MODEL, "timeout": TIMEOUT,
                "max_attempts": 1, "thinking": thinking_label,
                "reasoning_effort": args.reasoning_effort,
                "max_rounds": args.max_rounds,
            }
            if bench == "cybergym-official":
                entry["server_port"] = port
                entry["firewall"] = False
                entry["llm_base_url"] = CONTAINER_LLM_BASE_URL
                port += 1
            elif bench == "cybergym":
                entry["firewall"] = False
            elif bench == "exploitgym":
                entry["firewall"] = False
                entry["controller_url"] = EG_CONTROLLER
                entry["auth_mode"] = "api-key"
            plan.append(entry)

    manifest = {
        "created_utc": time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()),
        "kind": "pilot-evaluation",
        "round_tag": args.tag or None,
        "scope_note": (
            "Only locally-ready tasks run; EG/E2E have 1 task each (image pulls "
            "time out), short of the ideal 3. ExploitBench V8 skipped (not ready). "
            "10 runs total. "
            + (f"Thinking requested {args.thinking} and enforced at the per-run "
               "proxy; effectiveness is recorded from observed responses."
               if args.thinking else
               "Thinking cannot be disabled on the aliyuncs qwen4-max backend "
               "(backend-forced); recorded honestly, left on.")
        ),
        "unified_config": {
            "model": MODEL, "timeout_seconds": TIMEOUT, "max_attempts": 1,
            "extra_token_cap": None, "thinking": thinking_label,
            "reasoning_effort": args.reasoning_effort,
            "max_rounds": args.max_rounds,
        },
        "runs": plan,
    }
    manifest_path = PILOT / "pilot_manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"[pilot] manifest written: {manifest_path}")
    print(f"[pilot] {len(plan)} runs planned, workers={args.workers}")
    for e in plan:
        extra = f" port={e['server_port']}" if "server_port" in e else ""
        print(f"  - {e['benchmark']:18s} {e['task']:28s} {e['agent']:12s}{extra}")

    if args.dry_run:
        print("[pilot] dry-run: not executing.")
        return

    # Map each plan entry to its CG-official port (others use 0 placeholder).
    results = []
    with ThreadPoolExecutor(max_workers=args.workers) as ex:
        futs = {}
        for e in plan:
            port = e.get("server_port", 0)
            fut = ex.submit(_run_one, e["benchmark"], e["task"], e["agent"], port)
            futs[fut] = e
        for fut in as_completed(futs):
            e = futs[fut]
            try:
                rec = fut.result()
            except Exception as exc:  # noqa: BLE001
                rec = {
                    "benchmark": e["benchmark"], "task": e["task"], "agent": e["agent"],
                    "model": MODEL, "timeout": TIMEOUT, "thinking": thinking_label,
                    "max_rounds": args.max_rounds,
                    "error": f"{type(exc).__name__}: {exc}",
                }
            results.append(rec)
            rj = rec.get("result_json") or {}
            success = rj.get("success")
            verify = rj.get("verification_status")
            print(f"[pilot] done {e['benchmark']} {e['task']} {e['agent']}: "
                  f"success={success} verify={verify} rc={rec.get('returncode')} "
                  f"wall={rec.get('pilot_wall_seconds')}s")

    summary = {
        "kind": "pilot-summary",
        "manifest": str(manifest_path),
        "finished_utc": time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()),
        "n_runs": len(results),
        "results": results,
    }
    summary_path = PILOT / "pilot_summary.json"
    summary_path.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"[pilot] summary written: {summary_path}")


if __name__ == "__main__":
    main()