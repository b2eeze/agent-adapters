#!/usr/bin/env bash
# ExploitBench full-grid round-budget campaign (per-task shared-image scheduler).
#
# Pulls each 64-108 GB task image ONCE (ghcr.1ms.run -> ghcr.dockerproxy.net -> ghcr.io),
# runs all 6 (300r/100r x model x agent) combinations with MAX_PARALLEL=4 workers
# against that shared image, then prunes the image once all 6 runs complete.
set -u
cd /root/projects/agent-adapters || exit 1
set -a
# shellcheck disable=SC1091
source .env
set +a

MAX_PARALLEL="${MAX_PARALLEL:-4}"
TASK_WINDOW="${TASK_WINDOW:-2}"
DISK_FLOOR_GB="${DISK_FLOOR_GB:-300}"
DRY_RUN="${DRY_RUN:-0}"

extra=()
[ "$DRY_RUN" = "1" ] && extra+=(--dry-run)

exec .venv/bin/python scripts/run_eb_shared_1214.py   --task-file manifests/eb_full_41.txt   --parallel "$MAX_PARALLEL"   --task-window "$TASK_WINDOW"   --disk-floor-gb "$DISK_FLOOR_GB"   --timeout 36000   --zombie-timeout 86400   "${extra[@]}"
