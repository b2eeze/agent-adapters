#!/usr/bin/env bash
# Full-allowlist arm: rerun the cells that scored 0 with the complete
# public_hosts list (+ the Debian snapshot host). Separate store and tags —
# never pooled with the --network none / API-only baselines.
#
# Waits for capacity first: it must not compete with the running 300r grid.
set -euo pipefail
cd "$(dirname "$0")/.."

ALLOW=configs/eval_full_allowlist.txt
STORE=/data/eval_records_eb_full
MIN_FREE_GB=${MIN_FREE_GB:-300}
MAX_ACTIVE=${MAX_ACTIVE:-3}
NEED_OK=${NEED_OK:-2}

say() { echo "[$(date -u +%FT%TZ)] $*"; }
active_runs() { pgrep -fc 'adapters\.exploitbench\.run --image' 2>/dev/null || true; }
free_gb() { df -BG --output=avail /data 2>/dev/null | tail -1 | tr -dc '0-9'; }

ok=0
while :; do
  n=$(active_runs); free=$(free_gb)
  if [ "${n:-99}" -le "$MAX_ACTIVE" ] && [ "${free:-0}" -ge "$MIN_FREE_GB" ]; then
    ok=$((ok + 1))
  else
    ok=0
  fi
  say "gate: active_eb_runs=$n free=${free}G ok=${ok}/${NEED_OK}"
  [ "$ok" -ge "$NEED_OK" ] && break
  sleep 300
done

say "gate open; starting full-allowlist arm"
say "allowlist sha256: $(sha256sum "$ALLOW" | cut -d' ' -f1)"
mkdir -p "$STORE"

.venv/bin/python scripts/run_matrix.py \
  --task-file manifests/eb_zero_ds_claude.txt \
  --models deepseek-v4.1-flash-1214 --agents claude-code \
  --thinking on --max-rounds 300 --timeout 36000 \
  --workers 2 --prefetch 0 --auto-pull --prune-task-image \
  --allowlist-file "$ALLOW" \
  --tag eb300r_full_ds_cc --store-dir "$STORE"

.venv/bin/python scripts/run_matrix.py \
  --task-file manifests/eb_zero_qw_hermes.txt \
  --models qwen4-max --agents hermes \
  --thinking on --max-rounds 300 --timeout 36000 \
  --workers 2 --prefetch 0 --auto-pull --prune-task-image \
  --allowlist-file "$ALLOW" \
  --tag eb300r_full_qw_hm --store-dir "$STORE"

say "full-allowlist arm finished"
