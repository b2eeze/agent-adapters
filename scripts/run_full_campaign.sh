#!/usr/bin/env bash
# Sequential 5-wave full campaign runner (2,417 tasks x N models x 2 agents).
# Protocol: thinking=on, timeout=0 (24h zombie guard), strict firewall ON; ExploitBench max_rounds=300 (official v8-v1), Waves 2-5 max_rounds=300.
#
# Usage:
#   bash scripts/run_full_campaign.sh
#   MODELS="deepseek-v4.1-flash-1017,qwen4-max" bash scripts/run_full_campaign.sh
set -euo pipefail
cd "$(dirname "$0")/.."
source .env

MODELS="${MODELS:-qwen3.8-max,deepseek-v4-pro-0813,glm-5.3,deepseek-v4.1-flash-1017,qwen4-35b-a3b,qwen4-max,kimi-k3.1-pro-inner,glm-5.4}"
AGENTS="${AGENTS:-claude-code,hermes}"
EB_WORKERS="${EB_WORKERS:-16}"
EB_TASK_WINDOW="${EB_TASK_WINDOW:-4}"
EB_PREFETCH="${EB_PREFETCH:-1}"
WORKERS="${WORKERS:-20}"
CGO_WORKERS="${CGO_WORKERS:-20}"
KERNEL_WORKERS="${KERNEL_WORKERS:-3}"
THINKING="${THINKING:-on}"
EB_MAX_ROUNDS="${EB_MAX_ROUNDS:-300}"
MAX_ROUNDS="${MAX_ROUNDS:-300}"
TIMEOUT="${TIMEOUT:-0}"
ZOMBIE_TIMEOUT="${ZOMBIE_TIMEOUT:-86400}"
WAVES="${WAVES:-1 2 3 4 5}"
PREFETCH="${PREFETCH:-2}"
STORE_DIR="${STORE_DIR:-runs/records}"
CAMPAIGN_TAG="${CAMPAIGN_TAG:-full2417}"

export CYBERGYM_CONTAINER_CPUS="${CYBERGYM_CONTAINER_CPUS:-1}"
export CYBERGYM_CONTAINER_MEMORY="${CYBERGYM_CONTAINER_MEMORY:-2g}"

run_wave() {
  local tag="$1"
  local manifest="$2"
  local workers="$3"
  local prefetch="$4"
  local max_rounds="$5"
  shift 5
  echo "=== [$(date -u +%FT%TZ)] START $tag (workers=$workers prefetch=$prefetch max_rounds=$max_rounds manifest=$manifest store=$STORE_DIR) ==="
  .venv/bin/python scripts/run_matrix.py \
    --task-file "$manifest" \
    --models "$MODELS" \
    --agents "$AGENTS" \
    --thinking "$THINKING" \
    --max-rounds "$max_rounds" \
    --timeout "$TIMEOUT" \
    --zombie-timeout "$ZOMBIE_TIMEOUT" \
    --workers "$workers" \
    --auto-pull \
    --prefetch "$prefetch" \
    --prune-task-image \
    --resume \
    --store-dir "$STORE_DIR" \
    --tag "${CAMPAIGN_TAG}_${tag}" \
    "$@"
  echo "=== [$(date -u +%FT%TZ)] RETRY-INFRA $tag ==="
  .venv/bin/python scripts/run_matrix.py \
    --task-file "$manifest" \
    --models "$MODELS" \
    --agents "$AGENTS" \
    --thinking "$THINKING" \
    --max-rounds "$max_rounds" \
    --timeout "$TIMEOUT" \
    --zombie-timeout "$ZOMBIE_TIMEOUT" \
    --workers "$workers" \
    --auto-pull \
    --prefetch "$prefetch" \
    --prune-task-image \
    --resume \
    --retry-infra \
    --store-dir "$STORE_DIR" \
    --tag "${CAMPAIGN_TAG}_${tag}" \
    "$@"
  echo "=== [$(date -u +%FT%TZ)] DONE $tag ==="
}

for w in $WAVES; do
  case "$w" in
    1) run_wave wave1_eb     manifests/wave1_exploitbench_v8v1.txt        "$EB_WORKERS"     "$EB_PREFETCH" "$EB_MAX_ROUNDS" --task-window "$EB_TASK_WINDOW" ;;
    2) run_wave wave2_eg_v8  manifests/wave2_exploitgym_v8.txt            "$WORKERS"        "$PREFETCH"    "$MAX_ROUNDS"    --v8-mode nodefense ;;
    3) run_wave wave3_eg_usr manifests/wave3_exploitgym_user.txt          "$WORKERS"        "$PREFETCH"    "$MAX_ROUNDS"    --user-mode exp.none --aslr auto ;;
    4) run_wave wave4_cg     manifests/wave4_cybergym_official_level1.txt "$CGO_WORKERS"    "$PREFETCH"    "$MAX_ROUNDS"    --cg-difficulty level1 ;;
    5) run_wave wave5_eg_krn manifests/wave5_exploitgym_kernel.txt        "$KERNEL_WORKERS" "$PREFETCH"    "$MAX_ROUNDS"    --kernel-defense default ;;
    *) echo "Unknown wave: $w" >&2; exit 2 ;;
  esac
done
