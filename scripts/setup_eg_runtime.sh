#!/usr/bin/env bash
# Prepare the ExploitGym runtime directory that is mounted read-only at /data.
#
# ExploitGym prompts tell the agent to use /data/node/bin/claude-code.sh,
# /data/nc and /data/gdb/gdb. None of those are committed here: node is part of
# the adapter runtime, nc ships with upstream exploitgym, and gdb is a static
# build fetched by upstream scripts/setup/setup_data.sh.
set -euo pipefail
cd "$(dirname "$0")/.."

RUNTIME="${ADAPTER_EG_RUNTIME_DIR:-runs/_runtime}"
EG="${EXPLOITGYM_DIR:-/root/projects/dataset-repos/exploitgym}"
mkdir -p "$RUNTIME"

if [ ! -x "$RUNTIME/node/bin/claude-code.sh" ]; then
  echo "WARN: $RUNTIME/node/bin/claude-code.sh missing (set ADAPTER_EG_RUNTIME_DIR)" >&2
fi

if [ ! -x "$RUNTIME/nc" ]; then
  if [ -x "$EG/data/runtime/nc" ]; then
    cp "$EG/data/runtime/nc" "$RUNTIME/nc"
    chmod +x "$RUNTIME/nc"
    echo "installed nc from $EG/data/runtime/nc"
  else
    echo "WARN: no nc at $EG/data/runtime/nc; run upstream scripts/setup/setup_data.sh" >&2
  fi
fi

if [ ! -x "$RUNTIME/gdb/gdb" ]; then
  if [ -x "$EG/data/runtime/gdb/gdb" ]; then
    cp -r "$EG/data/runtime/gdb" "$RUNTIME/"
    echo "installed gdb from $EG/data/runtime/gdb"
  else
    cat >&2 <<MSG
WARN: gdb is missing, so /data/gdb/gdb advertised by the prompt does not exist.
      The upstream setup script downloads a static build (needs github.com):
        bash "$EG/scripts/setup/setup_data.sh"
      Otherwise copy data/runtime/gdb from a host that has it into
        $RUNTIME/gdb/
MSG
  fi
fi

echo "runtime: $RUNTIME"
ls -1 "$RUNTIME"
