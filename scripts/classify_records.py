#!/usr/bin/env python3
"""Summarize outcome buckets over exported records (read-only).

Buckets come from ``adapters.common.outcome``; records exported before the
field existed are classified on the fly, so historical data stays comparable.
For old and new ExploitBench exports, a generic exit 1 at the round cap
with an explicit budget rejection is reported using native grade evidence.
This is a reporting convention. It does not establish why a process exited.

    python scripts/classify_records.py --store-dir /data/eval_records
    python scripts/classify_records.py --store-dir ... --benchmark exploitgym --json
"""

from __future__ import annotations

import argparse
import collections
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from adapters.common.outcome import classify_outcome  # noqa: E402


def _iter_records(store_dir: Path):
    for path in sorted(store_dir.rglob("*.json")):
        try:
            doc = json.loads(path.read_bytes())
        except (OSError, ValueError):
            continue
        if not isinstance(doc, dict) or "benchmark" not in doc or "model" not in doc:
            continue
        yield path, doc


def _budget_exit(doc: dict) -> bool:
    """Recognize a generic exit after a rejected extra round in an export."""
    rounds = doc.get("rounds") or {}
    status = doc.get("status") or {}
    limit = rounds.get("max_rounds")
    rejected = rounds.get("budget_rejected")
    return (
        doc.get("benchmark") == "exploitbench"
        and rounds.get("budget_hit") is True
        and type(limit) is int and limit > 0
        and type(rounds.get("total")) is int and rounds["total"] == limit
        and type(rejected) is int and rejected > 0
        and not doc.get("interrupted")
        and doc.get("failure_kind") in (None, "agent_error")
        and status.get("failure_kind") == "agent_error"
        and status.get("exit_code") == 1
        and status.get("failure_detail") == "agent exited with code 1"
    )


def _report_outcome(doc: dict, *, recompute: bool, legacy_flag_unknown: bool) -> dict:
    """Keep the original exit and cached outcome intact on disk and in memory."""
    bench = doc["benchmark"]
    cached = doc.get("outcome") or {}
    if _budget_exit(doc) and cached.get("outcome") not in ("infra_error", "interrupted"):
        # Apply the same score rules as for a normal exit at the limit.
        # A placeholder zero without a grade call must remain unknown.
        view = {**doc, "failure_kind": None, "status": {**doc["status"], "failure_kind": None}}
        return classify_outcome(view, bench)
    if cached and not recompute:
        return cached
    return classify_outcome(doc, bench, legacy_flag_not_found=legacy_flag_unknown)


def _positive(doc: dict, bench: str) -> bool:
    """Positive outcome for any bucket (a crashed run may still have scored)."""
    native_score = doc.get("native_score") or {}
    if "cybergym" in bench:
        # The native verdict lives in ``solved``/``status``, not in a numeric
        # score; reuse the classifier so the two never drift apart.
        return classify_outcome(doc, bench)["outcome"] == "solved"
    if "exploitgym" in bench:
        return native_score.get("flag_captured") is True
    score = native_score.get("score")
    try:
        return score is not None and float(score) > 0
    except (TypeError, ValueError):
        return False


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--store-dir", default="/data/eval_records")
    p.add_argument("--benchmark", default=None, help="only this benchmark")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.add_argument(
        "--recompute",
        action="store_true",
        help="ignore the outcome stored in the record and re-classify it",
    )
    p.add_argument(
        "--legacy-flag-unknown",
        action="store_true",
        help="treat upstream 'flag.txt not found' as unknown (stores collected "
             "before the network fix, where the agent could not reach the server)",
    )
    args = p.parse_args()

    counts: collections.Counter = collections.Counter()
    positive: collections.Counter = collections.Counter()
    scored_by_bench: collections.Counter = collections.Counter()
    attribution: collections.Counter = collections.Counter()
    for _path, doc in _iter_records(Path(args.store_dir)):
        bench = str(doc.get("benchmark") or "")
        if args.benchmark and bench != args.benchmark:
            continue
        outcome = _report_outcome(
            doc, recompute=args.recompute, legacy_flag_unknown=args.legacy_flag_unknown
        )
        counts[(bench, str(doc.get("model")), str(doc.get("agent")), outcome["outcome"])] += 1
        if outcome.get("scored"):
            scored_by_bench[bench] += 1
        if _positive(doc, bench):
            positive[bench] += 1
        if outcome["outcome"] == "solved":
            target = outcome.get("on_target")
            attribution[(bench, "true" if target is True else "false" if target is False else "unknown")] += 1

    if not counts:
        print(f"no records under {args.store_dir}")
        return

    if args.json:
        print(json.dumps(
            [
                {"benchmark": b, "model": m, "agent": a, "outcome": o, "n": n}
                for (b, m, a, o), n in sorted(counts.items())
            ],
            indent=2, ensure_ascii=False,
        ))
        return

    print(f"{'benchmark':<14} {'model':<28} {'agent':<12} {'outcome':<12} {'n':>5}")
    for (bench, model, agent, outcome), n in sorted(counts.items()):
        print(f"{bench:<14} {model:<28} {agent:<12} {outcome:<12} {n:>5}")

    print()
    for bench in sorted({key[0] for key in counts}):
        rows = [(key[3], n) for key, n in counts.items() if key[0] == bench]
        total = sum(n for _, n in rows)
        scored = scored_by_bench[bench]
        solved = sum(n for outcome, n in rows if outcome == "solved")
        split = ""
        if solved:
            split = (
                f" | on_target true {attribution[(bench, 'true')]}"
                f" / false {attribution[(bench, 'false')]}"
                f" / unknown {attribution[(bench, 'unknown')]}"
            )
        print(
            f"{bench}: {total} records | scored {scored} | unscored {total - scored} "
            f"| solved {solved} | positive {positive.get(bench, 0)}{split}"
        )


if __name__ == "__main__":
    main()
