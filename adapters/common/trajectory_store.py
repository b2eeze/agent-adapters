#!/usr/bin/env python3
"""Export every evaluation run into a single self-contained JSON record.

Default storage hierarchy (8 models x 2 agents x 3 benchmarks):
    <store_dir>/<model>/<agent>/<benchmark>/<task_slug>.json

Combines ``result.json``, ``llm_proxy/turns_trace.jsonl`` (including raw
upstream ``reasoning_content``, ``started_ts``, and per-round ``latency_s``),
``llm_proxy/proxy_requests.jsonl``, and the full parsed agent execution
trajectory (Claude Code stream-json or Hermes SQLite ``messages`` table).
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    from adapters.common.outcome import classify_outcome
except ModuleNotFoundError:  # direct script execution with cwd != repo root
    import sys

    sys.path.append(str(Path(__file__).resolve().parents[2]))
    from adapters.common.outcome import classify_outcome


def _slug(s: str) -> str:
    return (
        s.replace("://", "_")
        .replace("/", "_")
        .replace(":", "_")
        .replace(" ", "_")
    )


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    rows: list[dict[str, Any]] = []
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        raw = raw.strip()
        if not raw:
            continue
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            rows.append(obj)
    return rows


def _find_claude_log(run_dir: Path) -> Path | None:
    direct = run_dir / "agent.log"
    if direct.is_file():
        return direct
    for cand in sorted(run_dir.rglob("claude_code.log")):
        if cand.is_file():
            return cand
    for cand in sorted(run_dir.rglob("*.jsonl")):
        if "projects" in cand.parts and cand.is_file():
            return cand
    return None


def _parse_claude_trajectory(run_dir: Path) -> list[dict[str, Any]]:
    log_path = _find_claude_log(run_dir)
    if log_path is None:
        return []
    steps: list[dict[str, Any]] = []
    step_no = 0
    for ev in _read_jsonl(log_path):
        etype = ev.get("type")
        if etype in ("assistant", "user"):
            step_no += 1
            msg = ev.get("message") or {}
            blocks = msg.get("content")
            texts: list[str] = []
            tool_calls: list[dict[str, Any]] = []
            tool_results: list[dict[str, Any]] = []
            if isinstance(blocks, str):
                texts.append(blocks)
            elif isinstance(blocks, list):
                for b in blocks:
                    if not isinstance(b, dict):
                        continue
                    bt = b.get("type")
                    if bt == "text":
                        texts.append(b.get("text") or "")
                    elif bt == "thinking":
                        texts.append(b.get("thinking") or "")
                    elif bt == "tool_use":
                        tool_calls.append({
                            "id": b.get("id"),
                            "name": b.get("name"),
                            "input": b.get("input"),
                        })
                    elif bt == "tool_result":
                        tool_results.append({
                            "tool_use_id": b.get("tool_use_id"),
                            "is_error": b.get("is_error"),
                            "content": b.get("content"),
                        })
            steps.append({
                "step": step_no,
                "role": etype,
                "timestamp": ev.get("timestamp"),
                "text": "\n".join(t for t in texts if t),
                "tool_calls": tool_calls or None,
                "tool_results": tool_results or None,
            })
        elif etype == "result":
            steps.append({
                "step": step_no + 1,
                "role": "result",
                "timestamp": ev.get("timestamp"),
                "subtype": ev.get("subtype"),
                "is_error": ev.get("is_error"),
                "duration_ms": ev.get("duration_ms"),
                "duration_api_ms": ev.get("duration_api_ms"),
                "num_turns": ev.get("num_turns"),
                "total_cost_usd": ev.get("total_cost_usd"),
            })
    return steps


def _find_hermes_db(run_dir: Path) -> Path | None:
    for rel in ("hermes_state.db", "hermes_home/state.db"):
        p = run_dir / rel
        if p.is_file():
            return p
    for cand in sorted(run_dir.rglob("hermes_state.db")):
        if cand.is_file():
            return cand
    for cand in sorted(run_dir.rglob("state.db")):
        if cand.is_file():
            return cand
    return None


def _parse_hermes_trajectory(run_dir: Path) -> list[dict[str, Any]]:
    db_path = _find_hermes_db(run_dir)
    if db_path is None:
        return []
    steps: list[dict[str, Any]] = []
    con = sqlite3.connect(str(db_path))
    try:
        cols = {r[1] for r in con.execute("PRAGMA table_info(messages)").fetchall()}
        wanted = [
            c for c in (
                "id", "role", "tool_name", "tool_call_id", "timestamp",
                "content", "tool_calls", "reasoning_content", "finish_reason", "token_count",
            )
            if c in cols
        ]
        if not wanted:
            return []
        sql = f"SELECT {', '.join(wanted)} FROM messages ORDER BY id ASC"
        for idx, row in enumerate(con.execute(sql).fetchall(), 1):
            rec = dict(zip(wanted, row))
            ts_val = rec.get("timestamp")
            iso_ts = None
            if isinstance(ts_val, (int, float)) and ts_val > 0:
                iso_ts = datetime.fromtimestamp(float(ts_val), tz=timezone.utc).isoformat()
            tcs = rec.get("tool_calls")
            if isinstance(tcs, str) and tcs:
                try:
                    tcs = json.loads(tcs)
                except json.JSONDecodeError:
                    pass
            steps.append({
                "step": idx,
                "id": rec.get("id"),
                "role": rec.get("role"),
                "tool_name": rec.get("tool_name"),
                "tool_call_id": rec.get("tool_call_id"),
                "timestamp": iso_ts or ts_val,
                "timestamp_unix": ts_val if isinstance(ts_val, (int, float)) else None,
                "content": rec.get("content"),
                "tool_calls": tcs,
                "reasoning_content": rec.get("reasoning_content"),
                "finish_reason": rec.get("finish_reason"),
                "token_count": rec.get("token_count"),
            })
    finally:
        con.close()
    return steps


def _load_llm_turns(run_dir: Path) -> list[dict[str, Any]]:
    trace_path = run_dir / "llm_proxy" / "turns_trace.jsonl"
    req_path = run_dir / "llm_proxy" / "proxy_requests.jsonl"
    if trace_path.is_file():
        return _read_jsonl(trace_path)
    return _read_jsonl(req_path)


def record_path_for(
    store_dir: Path,
    *,
    model: str,
    agent: str,
    benchmark: str,
    task: str,
) -> Path:
    """Canonical path: <store_dir>/<model>/<agent>/<benchmark>/<task_slug>.json."""
    return store_dir / _slug(model) / _slug(agent) / _slug(benchmark) / f"{_slug(task)}.json"


def export_run_record(
    run_dir: Path,
    store_dir: Path,
    *,
    benchmark: str | None = None,
    task: str | None = None,
    model: str | None = None,
    agent: str | None = None,
) -> Path | None:
    """Build and atomically write a self-contained JSON record for *run_dir*."""
    result_path = run_dir / "result.json"
    if not result_path.is_file():
        return None
    rj = json.loads(result_path.read_text(encoding="utf-8"))

    bench = benchmark or rj.get("benchmark") or "unknown"
    t_id = task or rj.get("task") or "unknown"
    m_id = model or rj.get("model") or "unknown"
    a_id = agent or rj.get("agent") or "unknown"
    # Normalize agent name for consistent 2-agent directory layout
    if a_id == "claude":
        a_id = "claude-code"

    llm_turns = _load_llm_turns(run_dir)
    latencies = [float(t["latency_s"]) for t in llm_turns if isinstance(t.get("latency_s"), (int, float))]
    rnd = rj.get("rounds") or {}
    llm_secs = round(sum(latencies), 3) if latencies else rnd.get("llm_seconds")
    agent_secs = rj.get("agent_seconds")
    tool_overhead = (
        round(max(0.0, float(agent_secs) - float(llm_secs)), 3)
        if isinstance(agent_secs, (int, float)) and isinstance(llm_secs, (int, float))
        else None
    )

    reasoning_turns = sum(1 for t in llm_turns if t.get("reasoning_content"))
    reasoning_chars = sum(len(t.get("reasoning_content") or "") for t in llm_turns)

    toks = dict(rj.get("tokens") or {})
    if int(toks.get("input") or 0) == 0 and int(rnd.get("usage_in") or 0) > 0:
        p_in = int(rnd.get("usage_in") or 0)
        p_out = int(rnd.get("usage_out") or 0) or int(toks.get("output") or 0)
        toks.update({
            "input": p_in,
            "output": p_out,
            "total": p_in + p_out,
            "source": f"{toks.get('source', 'unknown')}+proxy-stats",
        })

    if a_id == "hermes":
        trajectory = _parse_hermes_trajectory(run_dir)
    else:
        trajectory = _parse_claude_trajectory(run_dir)

    grade_calls = _read_jsonl(run_dir / "grade_calls.jsonl")
    prov = rj.get("provenance") or {}
    thk = dict(rj.get("thinking") or {})
    thk["reasoning_turns_captured"] = reasoning_turns
    thk["reasoning_chars_total"] = reasoning_chars

    doc = {
        "schema_version": "1.0",
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "model": m_id,
        "agent": a_id,
        "agent_version": rj.get("agent_version"),
        "benchmark": bench,
        "task": t_id,
        "raw_dir": str(run_dir.resolve()),
        "status": {
            "success": rj.get("success"),
            "verification_status": rj.get("verification_status"),
            "verification_notes": rj.get("verification_notes"),
            "native_status": rj.get("native_status"),
            "failure_kind": rj.get("failure_kind"),
            "failure_detail": rj.get("failure_detail"),
            "exit_code": rj.get("exit_code"),
        },
        "timing": {
            "started_at": rj.get("started_at"),
            "wall_seconds": rj.get("wall_seconds"),
            "agent_seconds": agent_secs,
            "llm_seconds_total": llm_secs,
            "tool_and_overhead_seconds": tool_overhead,
        },
        "rounds": {
            "total": rnd.get("rounds"),
            "api_requests": rnd.get("api_requests"),
            "retries": rnd.get("retries"),
            "budget_rejected": rnd.get("budget_rejected"),
            "max_rounds": rnd.get("max_rounds"),
            "budget_hit": rnd.get("budget_hit"),
        },
        "thinking": thk,
        "tokens": toks,
        "eval_config": prov.get("eval_config"),
        "llm_turns": llm_turns,
        "agent_trajectory": trajectory,
        "attempts": rj.get("attempts") or [],
        "grade_calls": grade_calls,
        "native_score": rj.get("native_score"),
        "outcome": classify_outcome(rj, bench),
        "capabilities": rj.get("capabilities"),
        "diagnostics": rj.get("diagnostics"),
    }

    dst = record_path_for(store_dir, model=m_id, agent=a_id, benchmark=bench, task=t_id)
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_suffix(f".json.tmp.{time.time_ns()}")
    tmp.write_text(json.dumps(doc, indent=2, ensure_ascii=False, default=str) + "\n", encoding="utf-8")
    tmp.replace(dst)
    return dst


def main() -> None:
    p = argparse.ArgumentParser(description="Export run directories into <store_dir>/<model>/<agent>/<benchmark>/<task>.json")
    p.add_argument("--run-dir", default="", help="Export a single run directory containing result.json")
    p.add_argument("--backfill-dir", default="", help="Recursively export all result.json runs under this directory")
    p.add_argument("--store-dir", default="runs/records", help="Root directory for <model>/<agent>/<benchmark>/<task>.json")
    args = p.parse_args()

    store = Path(args.store_dir)
    exported = 0
    if args.run_dir:
        out = export_run_record(Path(args.run_dir), store)
        if out:
            print(f"[exported] {out}")
            exported += 1
    if args.backfill_dir:
        for rj in sorted(Path(args.backfill_dir).rglob("result.json")):
            # Skip nested native ExploitGym result.json inside user/*/result.json
            try:
                data = json.loads(rj.read_text(encoding="utf-8"))
            except Exception:
                continue
            if "benchmark" not in data or "agent" not in data:
                continue
            out = export_run_record(rj.parent, store)
            if out:
                print(f"[exported] {out}")
                exported += 1
    print(f"total_exported={exported}")


if __name__ == "__main__":
    main()
