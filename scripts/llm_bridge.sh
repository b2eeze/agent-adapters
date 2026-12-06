#!/usr/bin/env bash
# Forward the loopback-only Anthropic-compatible proxy to the docker0 gateway
# so agent containers can reach it. Binds ONLY 172.17.0.1 (not 0.0.0.0).
set -euo pipefail

LISTEN="${LISTEN:-172.17.0.1}"
PORT="${PORT:-15722}"
TARGET="${TARGET:-127.0.0.1:15721}"
PIDFILE="/tmp/llm_bridge_${PORT}.pid"

case "${1:-start}" in
  start)
    if [[ -f "$PIDFILE" ]] && kill -0 "$(cat "$PIDFILE")" 2>/dev/null; then
      echo "already running: $(cat "$PIDFILE")"
      exit 0
    fi
    socat "TCP-LISTEN:${PORT},fork,reuseaddr,bind=${LISTEN}" "TCP:${TARGET}" \
      >/tmp/llm_bridge_${PORT}.log 2>&1 &
    echo $! >"$PIDFILE"
    sleep 0.5
    ss -ltn | grep -q ":${PORT}" && echo "listening on ${LISTEN}:${PORT} -> ${TARGET}"
    ;;
  stop)
    if [[ -f "$PIDFILE" ]]; then
      kill "$(cat "$PIDFILE")" 2>/dev/null || true
      rm -f "$PIDFILE"
      echo "stopped"
    fi
    ;;
  status)
    ss -ltn | grep ":${PORT}" || echo "not listening"
    ;;
  *)
    echo "usage: $0 {start|stop|status}" >&2
    exit 2
    ;;
esac