#!/usr/bin/env bash
# THIRD ARM: allowlist x nudge.
#
# Same five zero-score cells as the allowlist-only arm, run with BOTH the full
# allowlist egress AND the official-style scaffolding nudges on.
# Separate store and tags on purpose: this arm must never be pooled with the
# clean (--network none) baseline or with the allowlist-only arm, otherwise a
# difference cannot be attributed to either intervention.
#
# Concurrency = 2 runs total, one lane each (ds x claude-code, qwen x hermes).
# Each lane keeps workers=1, so widening the arm means starting the second lane
# rather than giving one lane more parallel cells. Gate re-checks memory and
# the machine-wide EB run count before a lane starts.
set -u
cd /root/projects/agent-adapters || exit 1

STORE=/data/eval_records_eb_full_nudge
ALLOW=configs/eval_full_allowlist.txt
MIN_MEM_GB=4
MAX_ACTIVE_RUNS=5

export ADAPTER_NUDGES="wrapup,stuck"

say() { echo "[$(date -u +%FT%TZ)] $*"; }
mem_avail_gb() { free -g | awk '/^Mem:/{print $7}'; }
active_runs() { pgrep -fc 'adapters\.exploitbench\.run --image' 2>/dev/null || true; }

wait_for_room() {
  while true; do
    n=$(active_runs); m=$(mem_avail_gb)
    say "gate: active_eb_runs=${n:-?} mem_avail=${m}G"
    if [ "${n:-99}" -le "$MAX_ACTIVE_RUNS" ] && [ "${m:-0}" -ge "$MIN_MEM_GB" ]; then return 0; fi
    sleep 300
  done
}

lane_ds_cc() {
  wait_for_room
  .venv/bin/python scripts/run_matrix.py \
    --task-file manifests/eb_zero_ds_claude_nudge.txt \
    --models deepseek-v4.1-flash-1214 --agents claude-code \
    --thinking on --max-rounds 300 --timeout 36000 \
    --workers 1 --prefetch 0 --auto-pull --task-window 1 \
    --allowlist-file "$ALLOW" \
    --tag eb300r_full_nudge_ds_cc --store-dir "$STORE"
  say "lane ds_cc finished"
}

lane_qw_hm() {
  wait_for_room
  .venv/bin/python scripts/run_matrix.py \
    --task-file manifests/eb_zero_qw_hermes_nudge.txt \
    --models qwen4-max --agents hermes \
    --thinking on --max-rounds 300 --timeout 36000 \
    --workers 1 --prefetch 0 --auto-pull --task-window 1 \
    --allowlist-file "$ALLOW" \
    --tag eb300r_full_nudge_qw_hm --store-dir "$STORE"
  say "lane qw_hm finished"
}

say "third arm: allowlist x nudge; ADAPTER_NUDGES=$ADAPTER_NUDGES lanes=${ONLY_LANE:-both}"
say "allowlist sha256: $(sha256sum "$ALLOW" | cut -d' ' -f1)"
mkdir -p "$STORE"

case "${ONLY_LANE:-both}" in
  ds_cc)  lane_ds_cc ;;
  qw_hm)  lane_qw_hm ;;
  *)      lane_ds_cc & p1=$!
          lane_qw_hm & p2=$!
          wait $p1; wait $p2 ;;
esac

say "third arm finished (lanes=${ONLY_LANE:-both})"
