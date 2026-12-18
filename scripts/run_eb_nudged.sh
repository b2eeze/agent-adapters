#!/usr/bin/env bash
# v8-nudged sensitivity group: same 3 cells, official mid-episode scaffolding on.
# Separate tag/store so it never mixes with the clean-eval grid.
set -u
cd /root/projects/agent-adapters || exit 1
set -a
# shellcheck disable=SC1091
source .env
set +a
export ADAPTER_NUDGES="wrapup,stuck"
mkdir -p /data/eval_records_eb_nudged
echo "=== nudged group start $(date -Is) ==="
python3 scripts/run_matrix.py \
  --task-file manifests/eb_nudged_3.txt \
  --models qwen4-max --agents hermes \
  --max-rounds 300 --timeout 36000 --zombie-timeout 86400 --thinking on \
  --workers 3 --task-window 3 --prefetch 0 \
  --auto-pull \
  --tag eb_nudged --store-dir /data/eval_records_eb_nudged
echo "=== nudged group done rc=$? $(date -Is) ==="
