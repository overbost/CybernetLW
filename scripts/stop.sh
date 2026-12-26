#!/usr/bin/env bash
# Stop the Cybermap companion renderer started by launch.sh.
# Usage: stop.sh <data-dir>
set -u

DATA_DIR="${1:?data dir required}"
PID_FILE="$DATA_DIR/cybermap.pid"
SOCKET="$DATA_DIR/cybermap.sock"

if [ -f "$PID_FILE" ]; then
  PID="$(cat "$PID_FILE" 2>/dev/null || true)"
  if [ -n "$PID" ] && kill -0 "$PID" 2>/dev/null; then
    kill -TERM "$PID" 2>/dev/null || true
    i=0
    while kill -0 "$PID" 2>/dev/null && [ "$i" -lt 40 ]; do
      sleep 0.05
      i=$((i + 1))
    done
    if kill -0 "$PID" 2>/dev/null; then
      kill -KILL "$PID" 2>/dev/null || true
    fi
  fi
  rm -f "$PID_FILE"
fi
rm -f "$SOCKET"
