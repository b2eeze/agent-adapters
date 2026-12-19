#!/usr/bin/env python3
"""Attach the nudges the proxy actually applied to records written before the
adapter started recording them.

Runs written by the current adapter carry diagnostics["nudges"] and
eval_config["nudges_requested"] already; this only fills records that were
written by an older process. The authoritative source is the run's own
llm_proxy/proxy_stats.json, so nothing is inferred from the arm's tags.

Each rewritten file keeps a <name>.prenudgefix backup, and a record whose run
directory has no proxy stats is reported as skipped rather than guessed at.

Usage:
    backfill_nudges.py --store /data/eval_records_eb_full_nudge [--dry-run]
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path


def nudges_from_stats(path: Path) -> dict:
    stats = json.loads(path.read_text(encoding="utf-8"))
    enabled = list(stats.get("nudges_enabled") or [])
    return {
        "source": "proxy-stats",
        "enabled": enabled,
        "sent": list(stats.get("nudges_sent") or []),
    }


def patch(path: Path, rec: dict, nudges: dict, dry_run: bool) -> None:
    if not dry_run:
        backup = path.with_suffix(path.suffix + ".prenudgefix")
        if not backup.exists():
            shutil.copy2(path, backup)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(rec, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        tmp.replace(path)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--store", required=True)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    changed = skipped = already = 0
    for rec_path in sorted(Path(args.store).glob("*/*/exploitbench/*.json")):
        if rec_path.name.endswith((".prenudgefix", ".tmp")):
            continue
        rec = json.loads(rec_path.read_text(encoding="utf-8"))
        diag = rec.get("diagnostics") or {}
        if isinstance(diag, dict) and "nudges" in diag:
            already += 1
            continue
        raw_dir = rec.get("raw_dir")
        stats_path = Path(raw_dir) / "llm_proxy" / "proxy_stats.json" if raw_dir else None
        if not stats_path or not stats_path.is_file():
            print(f"SKIP {rec_path.name}: no proxy stats at {stats_path}")
            skipped += 1
            continue
        nudges = nudges_from_stats(stats_path)
        rel = rec_path.relative_to(args.store)
        print(f"PATCH {rel}: enabled={nudges['enabled']} sent={nudges['sent']}")
        if not isinstance(diag, dict):
            diag = {}
        diag["nudges"] = nudges
        rec["diagnostics"] = diag
        cfg = rec.get("eval_config")
        if isinstance(cfg, dict):
            cfg["nudges_requested"] = nudges["enabled"]
        patch(rec_path, rec, nudges, args.dry_run)

        raw_result = Path(raw_dir) / "result.json"
        if raw_result.is_file():
            raw = json.loads(raw_result.read_text(encoding="utf-8"))
            rdiag = raw.get("diagnostics")
            if not isinstance(rdiag, dict):
                rdiag = {}
            rdiag["nudges"] = nudges
            raw["diagnostics"] = rdiag
            rcfg = raw.get("eval_config")
            if isinstance(rcfg, dict):
                rcfg["nudges_requested"] = nudges["enabled"]
            patch(raw_result, raw, nudges, args.dry_run)
        changed += 1

    print(f"changed={changed} already={already} skipped={skipped} dry_run={args.dry_run}")
    return 0 if skipped == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
