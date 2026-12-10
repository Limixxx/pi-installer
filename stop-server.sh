#!/bin/sh
# Stop the background mirror service started by ./start-server.sh.
set -eu

cd "$(dirname "$0")"

PIDFILE="logs/serve.pid"
stopped=0

if [ -f "$PIDFILE" ]; then
  pid=$(cat "$PIDFILE" 2>/dev/null || true)
  if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
    kill "$pid" 2>/dev/null || true
    i=0
    while [ "$i" -lt 25 ] && kill -0 "$pid" 2>/dev/null; do
      i=$((i + 1))
      sleep 0.2
    done
    kill -9 "$pid" 2>/dev/null || true
    echo "stopped (pid $pid)"
    stopped=1
  fi
  rm -f "$PIDFILE"
fi

if [ "$stopped" -eq 0 ]; then
  echo "not running"
fi