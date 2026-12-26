#!/usr/bin/env bash
# Start (or replace) the Cybermap companion renderer for a Noctalia plugin data dir.
# Usage: launch.sh <plugin-dir> <data-dir>
set -u

PLUGIN_DIR="${1:?plugin dir required}"
DATA_DIR="${2:?data dir required}"

mkdir -p "$DATA_DIR"

PID_FILE="$DATA_DIR/cybermap.pid"
SOCKET="$DATA_DIR/cybermap.sock"
LOCK_FILE="$DATA_DIR/.cybermap.lock"
LOG_FILE="$DATA_DIR/cybermap.log"

# Serialize concurrent launches (watchdog + settings reload). The lock fd is
# closed in the spawned renderer (9>&-), otherwise the long-lived child would
# keep holding the lock and every later launch would block until timeout.
if command -v flock >/dev/null 2>&1; then
  exec 9>"$LOCK_FILE"
  if ! flock -w 25 9; then
    echo "cybermap: timeout waiting for launch lock" >> "$LOG_FILE"
    exit 1
  fi
fi

stop_pid() {
  local pid="${1:-}"
  if [ -z "$pid" ]; then
    return 0
  fi
  if kill -0 "$pid" 2>/dev/null; then
    kill -TERM "$pid" 2>/dev/null || true
    local i=0
    while kill -0 "$pid" 2>/dev/null && [ "$i" -lt 30 ]; do
      sleep 0.05
      i=$((i + 1))
    done
    if kill -0 "$pid" 2>/dev/null; then
      kill -KILL "$pid" 2>/dev/null || true
    fi
  fi
}

if [ -f "$PID_FILE" ]; then
  stop_pid "$(cat "$PID_FILE" 2>/dev/null || true)"
fi
rm -f "$PID_FILE" "$SOCKET"

PYTHON_BIN="${CYBERMAP_PYTHON:-python3}"
if ! command -v "$PYTHON_BIN" >/dev/null 2>&1; then
  echo "cybermap: python3 not found" >> "$LOG_FILE"
  exit 1
fi

printf '\n[%s] launching cybermap renderer\n' "$(date '+%Y-%m-%d %H:%M:%S')" >> "$LOG_FILE"
nohup setsid "$PYTHON_BIN" -B "$PLUGIN_DIR/scripts/cybermap_stream.py" \
  --plugin-dir "$PLUGIN_DIR" \
  --data-dir "$DATA_DIR" \
  --config "$DATA_DIR/config.json" \
  --socket "$SOCKET" \
  </dev/null >> "$LOG_FILE" 2>&1 9>&- &
NEW_PID=$!
echo "$NEW_PID" > "$PID_FILE"

# Give the process a moment to fail fast (missing deps, bad args) so the service
# can surface a useful error instead of waiting for the next watchdog tick.
sleep 0.25
if ! kill -0 "$NEW_PID" 2>/dev/null; then
  wait "$NEW_PID" 2>/dev/null
  code=$?
  echo "cybermap: renderer exited immediately (code $code)" >> "$LOG_FILE"
  rm -f "$PID_FILE"
  exit 1
fi
exit 0
