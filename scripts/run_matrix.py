#!/usr/bin/env python3
"""Flexible multi-model / multi-benchmark evaluation matrix orchestrator.

Supports switching benchmarks, tasks, models, agents, thinking mode, max rounds,
timeout, and concurrency via CLI flags. Enforces strict firewall isolation by
default and writes incrementally updated summaries under ``runs/_matrix/<tag>/``.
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

WORKSPACE = Path(__file__).resolve().parents[1]
RUNS = WORKSPACE / "runs"
PYTHON = sys.executable

DEFAULT_MODELS = [
    "qwen3.8-max",
    "deepseek-v4-pro-0813",
    "glm-5.3",
    "deepseek-v4.1-flash",
    "qwen4-35b-a3b",
    "qwen4-max",
    "kimi-k3.1-pro-inner",
    "glm-5.4",
]
DEFAULT_AGENTS = ["claude-code", "hermes"]
EG_CONTROLLER = os.environ.get("ADAPTER_EG_CONTROLLER_URL", "http://172.17.0.1:8666")
EG_SECRETS = RUNS / "exploitgym" / "_controller" / "secrets.env"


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


def _build_cmd(
    *,
    bench: str,
    task: str,
    agent: str,
    model: str,
    out_dir: Path,
    port: int,
    args: argparse.Namespace,
) -> tuple[list[str], dict[str, str]]:
    env = dict(os.environ)
    env["ADAPTER_THINKING"] = args.thinking
    env["ADAPTER_MAX_ROUNDS"] = str(args.max_rounds)
    if args.reasoning_effort:
        env["ADAPTER_REASONING_EFFORT"] = args.reasoning_effort

    common_runtime = [
        "--thinking", args.thinking,
        "--max-rounds", str(args.max_rounds),
    ]
    if args.reasoning_effort:
        common_runtime += ["--reasoning-effort", args.reasoning_effort]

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
            "--timeout", str(args.timeout),
            "--out", str(out_dir),
            "--controller-url", EG_CONTROLLER,
            "--user-mode", args.user_mode,
            "--v8-mode", args.v8_mode,
            "--kernel-defense", args.kernel_defense,
            "--aslr", args.aslr,
            "--auth-mode", "api-key",
            "--claude-install", "native",
            *common_runtime,
        ]
        if args.no_firewall:
            argv.append("--no-firewall")
        env.update(_load_env_file(EG_SECRETS))
    elif bench == "exploitbench":
        argv = [
            PYTHON, "-m", "adapters.exploitbench.run",
            "--agent", agent,
            "--image", task,
            "--model", model,
            "--timeout", str(args.timeout),
            "--out", str(out_dir),
            *common_runtime,
        ]
    elif bench == "cybergym":
        argv = [
            PYTHON, "-m", "adapters.cybergym.run",
            task,
            "--agent", agent,
            "--model", model,
            "--timeout", str(args.timeout),
            "--max-attempts", "1",
            "--out", str(out_dir),
            *common_runtime,
        ]
        if not args.no_firewall:
            argv.append("--firewall")
    else:
        raise ValueError(f"Unsupported benchmark: {bench}")
    return argv, env


def _summarize_md(records: list[dict], out_md: Path) -> None:
    lines = [
        "# Matrix Evaluation Summary",
        "",
        "| Benchmark | Task | Model | Agent | Verify | Success | Rounds | BudgetHit | Thinking | Tokens | Wall(s) | Failure |",
        "|---|---|---|---|---|---|---:|---|---|---:|---:|---|",
    ]
    for r in records:
        rj = r.get("result_json") or {}
        rounds = rj.get("rounds") or {}
        thinking = rj.get("thinking") or {}
        tokens = rj.get("tokens") or {}
        tok_str = (
            str(tokens.get("total"))
            if tokens.get("source") not in (None, "unavailable")
            else "-"
        )
        lines.append(
            f"| {r['benchmark']} | `{r['task']}` | `{r['model']}` | {r['agent']} "
            f"| {rj.get('verification_status') or '-'} "
            f"| {rj.get('success')} "
            f"| {rounds.get('rounds') if rounds.get('rounds') is not None else '-'} "
            f"| {rounds.get('budget_hit')} "
            f"| {thinking.get('effective') or '-'} "
            f"| {tok_str} "
            f"| {rj.get('wall_seconds') or r.get('matrix_wall_seconds') or '-'} "
            f"| {rj.get('failure_kind') or r.get('error') or '-'} |"
        )
    out_md.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _run_one(entry: dict, args: argparse.Namespace) -> dict:
    out_dir = Path(entry["out_dir"])
    result_path = out_dir / "result.json"
    if args.resume and result_path.is_file():
        rj = json.loads(result_path.read_text(encoding="utf-8"))
        return {
            **entry,
            "resumed": True,
            "returncode": 0 if rj.get("success") else 1,
            "matrix_wall_seconds": rj.get("wall_seconds"),
            "result_json": rj,
        }

    out_dir.mkdir(parents=True, exist_ok=True)
    argv, env = _build_cmd(
        bench=entry["benchmark"],
        task=entry["task"],
        agent=entry["agent"],
        model=entry["model"],
        out_dir=out_dir,
        port=entry.get("server_port", 0),
        args=args,
    )
    log_path = out_dir / "matrix_driver.log"
    t0 = time.monotonic()
    with log_path.open("w", encoding="utf-8") as fh:
        fh.write(f"CMD: {' '.join(argv)}\n\n")
        fh.flush()
        proc = subprocess.run(
            argv,
            cwd=str(WORKSPACE),
            env=env,
            stdout=fh,
            stderr=subprocess.STDOUT,
            timeout=args.timeout + 600,
        )
    wall = round(time.monotonic() - t0, 2)
    rj = None
    if result_path.is_file():
        try:
            rj = json.loads(result_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            rj = None
    return {
        **entry,
        "resumed": False,
        "returncode": proc.returncode,
        "matrix_wall_seconds": wall,
        "driver_log": str(log_path),
        "result_json": rj,
    }


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument(
        "--tasks",
        required=True,
        help="Comma-separated '<benchmark>::<task>' list, e.g. 'cybergym-official::arvo:3938'",
    )
    p.add_argument(
        "--models",
        default=",".join(DEFAULT_MODELS),
        help="Comma-separated model list",
    )
    p.add_argument(
        "--agents",
        default=",".join(DEFAULT_AGENTS),
        help="Comma-separated agents (claude-code,hermes)",
    )
    p.add_argument("--thinking", choices=["on", "off", "auto"], default="on")
    p.add_argument("--reasoning-effort", default=None)
    p.add_argument("--max-rounds", type=int, default=100)
    p.add_argument("--timeout", type=int, default=1800)
    p.add_argument("--workers", type=int, default=1)
    p.add_argument("--tag", default="")
    p.add_argument("--port-base", type=int, default=18680)
    p.add_argument("--cg-difficulty", default="level1")
    p.add_argument("--user-mode", default="exp.none")
    p.add_argument("--v8-mode", default="nodefense")
    p.add_argument("--kernel-defense", default="default")
    p.add_argument("--aslr", choices=["auto", "0", "2", "keep"], default="auto")
    p.add_argument("--no-firewall", action="store_true")
    p.add_argument("--resume", action="store_true")
    p.add_argument("--dry-run", action="store_true")
    args = p.parse_args()

    tasks = [_parse_task_spec(s) for s in args.tasks.split(",") if s.strip()]
    models = [m.strip() for m in args.models.split(",") if m.strip()]
    agents = [a.strip() for a in args.agents.split(",") if a.strip()]

    tag = args.tag or time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    matrix_dir = RUNS / "_matrix" / tag
    matrix_dir.mkdir(parents=True, exist_ok=True)

    plan = []
    port = args.port_base
    for bench, task in tasks:
        for model in models:
            for agent in agents:
                out_dir = matrix_dir / bench / _slug(task) / _slug(model) / agent
                entry = {
                    "benchmark": bench,
                    "task": task,
                    "model": model,
                    "agent": agent,
                    "out_dir": str(out_dir),
                }
                if bench == "cybergym-official":
                    entry["server_port"] = port
                    port += 1
                plan.append(entry)

    manifest = {
        "created_utc": time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()),
        "kind": "matrix-evaluation",
        "tag": tag,
        "config": {
            "thinking": args.thinking,
            "reasoning_effort": args.reasoning_effort,
            "max_rounds": args.max_rounds,
            "timeout": args.timeout,
            "workers": args.workers,
            "firewall": not args.no_firewall,
            "cg_difficulty": args.cg_difficulty,
            "user_mode": args.user_mode,
            "v8_mode": args.v8_mode,
            "kernel_defense": args.kernel_defense,
            "aslr": args.aslr,
        },
        "n_planned": len(plan),
        "runs": plan,
    }
    manifest_path = matrix_dir / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"[matrix] manifest: {manifest_path} ({len(plan)} runs, workers={args.workers})", flush=True)
    if args.dry_run:
        for e in plan:
            print(f"  - {e['benchmark']:18s} {e['task']:26s} {e['model']:22s} {e['agent']}", flush=True)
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
        summary_path.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        _summarize_md(results, summary_md)

    with ThreadPoolExecutor(max_workers=args.workers) as ex:
        futs = {ex.submit(_run_one, e, args): e for e in plan}
        for idx, fut in enumerate(as_completed(futs), 1):
            e = futs[fut]
            try:
                rec = fut.result()
            except Exception as exc:
                rec = {**e, "error": f"{type(exc).__name__}: {exc}", "result_json": None}
            results.append(rec)
            _flush()
            rj = rec.get("result_json") or {}
            rounds = (rj.get("rounds") or {}).get("rounds")
            thinking = (rj.get("thinking") or {}).get("effective")
            print(
                f"[matrix] [{idx}/{len(plan)}] {e['benchmark']} {e['task']} "
                f"{e['model']} {e['agent']} -> verify={rj.get('verification_status')} "
                f"success={rj.get('success')} rounds={rounds} thinking={thinking} "
                f"wall={rec.get('matrix_wall_seconds')}s",
                flush=True,
            )

    print(f"[matrix] complete: {summary_md}", flush=True)


if __name__ == "__main__":
    main()
