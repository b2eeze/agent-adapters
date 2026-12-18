#!/usr/bin/env python3
"""Per-task shared-image 4-worker orchestrator for the ExploitBench 1214 campaign.

Instead of running 6 independent per-lane queues (which pull and delete each
64-108 GB task image 6 separate times = 246 pulls), this orchestrator groups
all 6 (rounds x model x agent) runs under each task image:

  1. Pulls each task image ONCE via ``run_matrix._pull_with_mirror``
     (ghcr.1ms.run -> ghcr.dockerproxy.net -> ghcr.io).
  2. Executes all pending combinations for that task with up to MAX_PARALLEL=4
     concurrent workers against the single local image.
  3. Uses a sliding window of TASK_WINDOW=2 tasks (gated by DISK_FLOOR_GB) so
     the next image can be prefetched and started as the tail of the current
     task finishes, keeping all 4 workers saturated without disk pressure.
  4. Prunes each task image ONCE after all 6 runs for that task finish.
  5. Writes into the exact same per-lane ``/data/eval_matrix/<tag>/...`` output
     directories and ``/data/eval_records_eb_{300r,100r_1214}`` stores so every
     previously completed run is seamlessly resumed and skipped.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path
from types import SimpleNamespace

WORKSPACE = Path(__file__).resolve().parents[1]
if str(WORKSPACE) not in sys.path:
    sys.path.insert(0, str(WORKSPACE))

from adapters.common.trajectory_store import export_run_record, record_path_for  # noqa: E402
import scripts.run_matrix as rm  # noqa: E402

MATRIX_ROOT = Path(os.environ.get("ADAPTER_MATRIX_ROOT", "/data/eval_matrix"))
STORE_300 = Path(os.environ.get("STORE_300", "/data/eval_records_eb_300r"))
STORE_100 = Path(os.environ.get("STORE_100", "/data/eval_records_eb_100r_1214"))
STATUS_PATH = MATRIX_ROOT / "eb_shared_1214" / "status.json"

DS = "deepseek-v4.1-flash-1214"
QW = "qwen4-max"

# Longest-first within each task: the 4 300r runs fill all 4 slots first;
# as soon as qwen/hermes finishes (~1.5h), that slot runs both 100r runs
# (~1.4h + ~1.1h) so all 6 runs complete together right around the ~4h mark.
COMBOS: list[dict] = [
    {"rounds": 300, "store": STORE_300, "model": DS, "agent": "claude-code", "tag": "eb300r_ds1214_claude"},
    {"rounds": 300, "store": STORE_300, "model": QW, "agent": "claude-code", "tag": "eb300r_qwen_claude"},
    {"rounds": 300, "store": STORE_300, "model": DS, "agent": "hermes", "tag": "eb300r_ds1214_hermes"},
    {"rounds": 300, "store": STORE_300, "model": QW, "agent": "hermes", "tag": "eb300r_qwen_hermes"},
    {"rounds": 100, "store": STORE_100, "model": DS, "agent": "claude-code", "tag": "eb100r_ds1214_claude"},
    {"rounds": 100, "store": STORE_100, "model": DS, "agent": "hermes", "tag": "eb100r_ds1214_hermes"},
]


def free_gb(path: Path = Path("/data")) -> float:
    usage = shutil.disk_usage(path if path.exists() else Path("/"))
    return usage.free / (1024 ** 3)


def load_tasks(task_file: Path) -> list[str]:
    tasks: list[str] = []
    seen: set[str] = set()
    for raw in task_file.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if "::" in line:
            _, task = line.split("::", 1)
        else:
            task = line
        if task not in seen:
            seen.add(task)
            tasks.append(task)
    return tasks


def _store_record_is_valid(rec_path: Path) -> bool:
    if not rec_path.is_file():
        return False
    try:
        doc = json.loads(rec_path.read_text(encoding="utf-8"))
    except Exception:
        return False
    st = doc.get("status") if isinstance(doc.get("status"), dict) else {}
    out = doc.get("outcome") if isinstance(doc.get("outcome"), dict) else {}
    fk = st.get("failure_kind") if st else doc.get("failure_kind")
    vs = st.get("verification_status") if st else doc.get("verification_status")
    if out.get("outcome") == "infra_error":
        return False
    if fk in ("infra", "infra_error", "scoring_error") or vs == "UNVERIFIED":
        return False
    if vs == "PARTIAL" and fk is not None:
        return False
    return True


def _combo_out_dir(tag: str, task: str, model: str, agent: str) -> Path:
    return MATRIX_ROOT / tag / "exploitbench" / rm._slug(task) / rm._slug(model) / agent


def _is_run_done(combo: dict, task: str, *, retry_infra: bool = True) -> tuple[bool, str]:
    out_dir = _combo_out_dir(combo["tag"], task, combo["model"], combo["agent"])
    res_path = out_dir / "result.json"
    skip, _rj = rm._should_skip(
        res_path, resume=True, retry_infra=retry_infra, benchmark="exploitbench"
    )
    if skip:
        # Make sure the store copy is populated too.
        rec_path = record_path_for(
            combo["store"],
            model=combo["model"],
            agent=combo["agent"],
            benchmark="exploitbench",
            task=task,
        )
        if not rec_path.is_file():
            try:
                combo["store"].mkdir(parents=True, exist_ok=True)
                export_run_record(
                    out_dir,
                    combo["store"],
                    benchmark="exploitbench",
                    task=task,
                    model=combo["model"],
                    agent=combo["agent"],
                )
            except Exception as exc:
                print(f"[shared] warn: backfill export failed for {out_dir}: {exc}", flush=True)
        return True, "out_dir"

    rec_path = record_path_for(
        combo["store"],
        model=combo["model"],
        agent=combo["agent"],
        benchmark="exploitbench",
        task=task,
    )
    if _store_record_is_valid(rec_path):
        return True, "store"
    return False, ""


def _make_run_args(combo: dict, *, timeout: int, zombie_timeout: int, max_resume_retries: int) -> SimpleNamespace:
    return SimpleNamespace(
        thinking="on",
        reasoning_effort=None,
        max_rounds=combo["rounds"],
        timeout=timeout,
        zombie_timeout=zombie_timeout,
        workers=1,
        cg_difficulty="level1",
        user_mode="exp.none",
        v8_mode="nodefense",
        kernel_defense="default",
        aslr="keep",
        no_firewall=False,
        resume=True,
        retry_infra=True,
        max_resume_retries=max_resume_retries,
        store_dir=str(combo["store"]),
    )


def select_combos(rounds_set: str = "300r") -> list[dict]:
    if rounds_set == "300r":
        return [c for c in COMBOS if c["rounds"] == 300]
    if rounds_set == "all":
        return list(COMBOS)
    raise ValueError(f"Unsupported rounds_set: {rounds_set!r}")


def build_task_plan(tasks: list[str], *, prioritize_local: bool = True, combos: list[dict] | None = None) -> tuple[list[tuple[str, list[dict]]], int]:
    """Return ([(task, pending_entries), ...], already_done_count)."""
    pending_groups: list[tuple[str, list[dict]]] = []
    done_count = 0
    for task in tasks:
        entries: list[dict] = []
        for combo in (combos if combos is not None else COMBOS):
            done, _src = _is_run_done(combo, task, retry_infra=True)
            if done:
                done_count += 1
                continue
            out_dir = _combo_out_dir(combo["tag"], task, combo["model"], combo["agent"])
            entries.append({
                "benchmark": "exploitbench",
                "task": task,
                "model": combo["model"],
                "agent": combo["agent"],
                "out_dir": str(out_dir),
                "combo": combo,
            })
        if entries:
            pending_groups.append((task, entries))
    if prioritize_local:
        local = [g for g in pending_groups if rm._docker_has_image(g[0])]
        remote = [g for g in pending_groups if not rm._docker_has_image(g[0])]
        pending_groups = local + remote
    return pending_groups, done_count


def _wait_for_disk(disk_floor_gb: float, *, stop_check=None) -> None:
    while True:
        avail = free_gb()
        if avail >= disk_floor_gb:
            return
        print(
            f"[shared] disk {avail:.1f}G < {disk_floor_gb:.0f}G — pruning dangling layers and waiting",
            flush=True,
        )
        subprocess.run(["docker", "image", "prune", "-f"], capture_output=True)
        if free_gb() >= disk_floor_gb:
            return
        if stop_check and stop_check():
            return
        time.sleep(60)


def main() -> int:
    p = argparse.ArgumentParser(description="Per-task shared-image ExploitBench orchestrator")
    p.add_argument("--task-file", default="manifests/eb_full_41.txt")
    p.add_argument("--rounds-set", choices=["300r", "all"], default=os.environ.get("ROUNDS_SET", "300r"))
    p.add_argument("--parallel", type=int, default=int(os.environ.get("MAX_PARALLEL", "8")))
    p.add_argument("--task-window", type=int, default=int(os.environ.get("TASK_WINDOW", "3")))
    p.add_argument("--disk-floor-gb", type=float, default=float(os.environ.get("DISK_FLOOR_GB", "220")))
    p.add_argument("--timeout", type=int, default=36000)
    p.add_argument("--zombie-timeout", type=int, default=86400)
    p.add_argument("--max-resume-retries", type=int, default=3)
    p.add_argument("--dry-run", action="store_true")
    args = p.parse_args()

    rm._set_oom_score_adj(-500)
    STORE_300.mkdir(parents=True, exist_ok=True)
    STORE_100.mkdir(parents=True, exist_ok=True)

    combos = select_combos(args.rounds_set)
    tasks = load_tasks(WORKSPACE / args.task_file)
    total_grid = len(tasks) * len(combos)
    task_groups, already_done = build_task_plan(tasks, prioritize_local=True, combos=combos)
    pending_runs = sum(len(g) for _, g in task_groups)

    print(
        f"=== shared-image queue start {time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} "
        f"rounds_set={args.rounds_set} parallel={args.parallel} task_window={args.task_window} "
        f"disk_floor={args.disk_floor_gb:.0f}G free={free_gb():.1f}G ===",
        flush=True,
    )
    print(
        f"[shared] grid={total_grid} already_done={already_done} "
        f"pending_runs={pending_runs} pending_tasks={len(task_groups)}",
        flush=True,
    )

    if args.dry_run:
        for idx, (task, grp) in enumerate(task_groups, 1):
            local_tag = " [LOCAL]" if rm._docker_has_image(task) else ""
            tags = ",".join(e["combo"]["tag"] for e in grp)
            print(f"  {idx:2d}. {task}{local_tag} ({len(grp)} runs: {tags})", flush=True)
        return 0

    if not task_groups:
        print("[shared] all runs already completed; exiting.", flush=True)
        return 0

    started_at = time.time()
    finished_runs = 0
    failed_pull_tasks: list[str] = []
    completed_tasks = 0
    state_lock = threading.Lock()
    active_tasks: dict[int, str] = {}
    remaining_for_task: dict[int, int] = {}

    def _write_status(note: str = "") -> None:
        with state_lock:
            doc = {
                "kind": "eb-shared-1214-status",
                "updated_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "elapsed_hours": round((time.time() - started_at) / 3600.0, 2),
                "parallel": args.parallel,
                "task_window": args.task_window,
                "disk_free_gb": round(free_gb(), 1),
                "total_grid": total_grid,
                "already_done_at_start": already_done,
                "finished_this_session": finished_runs,
                "total_done": already_done + finished_runs,
                "remaining_runs": max(0, pending_runs - finished_runs),
                "active_tasks": {str(k): v for k, v in active_tasks.items()},
                "remaining_for_active_tasks": {str(k): v for k, v in remaining_for_task.items()},
                "completed_tasks_this_session": completed_tasks,
                "failed_pull_tasks": failed_pull_tasks,
                "note": note,
            }
        rm._atomic_write(STATUS_PATH, json.dumps(doc, indent=2, ensure_ascii=False) + "\n")

    # Background single-thread prefetcher: pulls at most 1 lookahead image when disk allows.
    prefetch_ex = ThreadPoolExecutor(max_workers=1, thread_name_prefix="eb-prefetch")
    prefetch_futs: dict[int, object] = {}

    def _pull_task_image(task: str) -> bool:
        if rm._docker_has_image(task):
            print(f"[shared] image already local: {task}", flush=True)
            return True
        _wait_for_disk(args.disk_floor_gb)
        print(f"[shared] pulling image: {task} (free={free_gb():.1f}G)", flush=True)
        ok = rm._pull_with_mirror(task)
        print(f"[shared] pull result {task}: {'ok' if ok else 'FAILED'} (free={free_gb():.1f}G)", flush=True)
        return ok

    def _maybe_prefetch(next_idx: int) -> None:
        if next_idx >= len(task_groups):
            return
        if next_idx in prefetch_futs or len(prefetch_futs) >= 1:
            return
        # Only prefetch ahead if we have plenty of disk headroom (1 active + 1 prefetch <= 2 images).
        if len(active_tasks) >= args.task_window:
            return
        task, _ = task_groups[next_idx]
        if rm._docker_has_image(task) or free_gb() >= args.disk_floor_gb:
            prefetch_futs[next_idx] = prefetch_ex.submit(_pull_task_image, task)

    def _execute_entry(entry: dict) -> dict:
        combo = entry["combo"]
        run_args = _make_run_args(
            combo,
            timeout=args.timeout,
            zombie_timeout=args.zombie_timeout,
            max_resume_retries=args.max_resume_retries,
        )
        return rm._run_one(entry, "keep", run_args)

    _write_status("starting")
    next_task_idx = 0
    in_flight: dict = {}

    try:
        with ThreadPoolExecutor(max_workers=args.parallel, thread_name_prefix="eb-worker") as ex:
            def _admit_tasks() -> None:
                nonlocal next_task_idx, completed_tasks, finished_runs
                while next_task_idx < len(task_groups) and len(active_tasks) < args.task_window:
                    # Do not pull a 2nd image while disk is below floor and task 1 is still running;
                    # wait for task 1 to finish and prune first.
                    cand_task, cand_group = task_groups[next_task_idx]
                    if (
                        len(active_tasks) >= 1
                        and not rm._docker_has_image(cand_task)
                        and free_gb() < args.disk_floor_gb
                    ):
                        break

                    # Only open the 2nd task early once there are free worker slots (or prefetch ready),
                    # so we keep 1 image on disk while all 4 workers are busy on task 1.
                    if len(active_tasks) >= 1 and len(in_flight) >= args.parallel:
                        # Still kick off background prefetch for next_task_idx if disk allows!
                        _maybe_prefetch(next_task_idx)
                        break

                    t_idx = next_task_idx
                    next_task_idx += 1
                    pf = prefetch_futs.pop(t_idx, None)
                    if pf is not None:
                        pulled = bool(pf.result())
                    else:
                        pulled = _pull_task_image(cand_task)

                    if not pulled:
                        failed_pull_tasks.append(cand_task)
                        print(f"[shared] SKIP task (pull failed across all mirrors): {cand_task}", flush=True)
                        _write_status(f"pull failed: {cand_task}")
                        continue

                    active_tasks[t_idx] = cand_task
                    remaining_for_task[t_idx] = len(cand_group)
                    print(
                        f"[shared] ADMIT task {t_idx + 1}/{len(task_groups)}: {cand_task} "
                        f"({len(cand_group)} runs, active_tasks={len(active_tasks)})",
                        flush=True,
                    )
                    for e in cand_group:
                        fut = ex.submit(_execute_entry, e)
                        in_flight[fut] = (t_idx, e)
                    _write_status(f"admitted {cand_task}")
                # Kick off lookahead prefetch for the following task if disk allows
                if next_task_idx < len(task_groups) and len(active_tasks) < args.task_window:
                    _maybe_prefetch(next_task_idx)

            _admit_tasks()
            while in_flight:
                done_futs, _ = wait(in_flight.keys(), return_when=FIRST_COMPLETED)
                for fut in done_futs:
                    t_idx, entry = in_flight.pop(fut)
                    combo = entry["combo"]
                    try:
                        rec = fut.result()
                        rj = rec.get("result_json") or {}
                        print(
                            f"[shared] DONE {combo['tag']} | {entry['task']} | "
                            f"ok={rj.get('success')} wall={rj.get('wall_seconds')}s "
                            f"fk={rj.get('failure_kind')}",
                            flush=True,
                        )
                    except Exception as exc:
                        print(
                            f"[shared] ERROR {combo['tag']} | {entry['task']}: {exc}",
                            flush=True,
                        )
                    finished_runs += 1
                    remaining_for_task[t_idx] -= 1
                    if remaining_for_task[t_idx] <= 0:
                        task_done = active_tasks.pop(t_idx)
                        remaining_for_task.pop(t_idx, None)
                        completed_tasks += 1
                        removed = rm._prune_images_for_task("exploitbench", task_done)
                        print(
                            f"[shared] PRUNED task {task_done}: removed={len(removed)} "
                            f"free={free_gb():.1f}G",
                            flush=True,
                        )
                        if completed_tasks % 5 == 0:
                            subprocess.run(["docker", "image", "prune", "-f"], capture_output=True)
                    _write_status(f"finished {combo['tag']}:{entry['task']}")
                # Once free worker slots appear (< parallel in flight), admit next task!
                _admit_tasks()
    finally:
        prefetch_ex.shutdown(wait=False, cancel_futures=True)

    _write_status("completed")
    print(
        f"=== shared-image queue finished {time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} "
        f"finished={finished_runs} failed_pulls={len(failed_pull_tasks)} ===",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
