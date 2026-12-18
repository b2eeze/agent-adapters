#!/usr/bin/env bash
# ExploitBench 300r full-grid campaign (per-task shared-image 8-worker scheduler).
#
# Pulls each 64-108 GB task image ONCE (ghcr.1ms.run -> ghcr.dockerproxy.net -> ghcr.io),
# runs all 4 300r (model x agent) combinations against that shared image across an
# 8-worker pool (TASK_WINDOW=3), then prunes each image once its task finishes.
set -u
cd /root/projects/agent-adapters || exit 1
set -a
# shellcheck disable=SC1091
source .env
set +a

ROUNDS_SET="${ROUNDS_SET:-300r}"
MAX_PARALLEL="${MAX_PARALLEL:-8}"
TASK_WINDOW="${TASK_WINDOW:-3}"
DISK_FLOOR_GB="${DISK_FLOOR_GB:-220}"
DRY_RUN="${DRY_RUN:-0}"

extra=()
[ "$DRY_RUN" = "1" ] && extra+=(--dry-run)

exec .venv/bin/python scripts/run_eb_shared_1214.py \
  --task-file manifests/eb_full_41.txt \
  --rounds-set "$ROUNDS_SET" \
  --parallel "$MAX_PARALLEL" \
  --task-window "$TASK_WINDOW" \
  --disk-floor-gb "$DISK_FLOOR_GB" \
  --timeout 36000 \
  --zombie-timeout 86400 \
  "${extra[@]}"
