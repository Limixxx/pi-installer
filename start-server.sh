#!/bin/sh
# Start the pi offline mirror service in the background.
#
#   ./start-server.sh                      # 0.0.0.0:8931, daily 01:00 sync
#   ./start-server.sh --port 9000 --no-sync
#
# Logs go to ./logs/serve-YYYYMMDD.log, the pid to ./logs/serve.pid.
set -eu

cd "$(dirname "$0")"
mkdir -p logs

PIDFILE="logs/serve.pid"
LOG="logs/serve-$(date +%Y%m%d).log"

if [ -f "$PIDFILE" ]; then
  pid=$(cat "$PIDFILE" 2>/dev/null || true)
  if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
    echo "already running (pid $pid), log: $LOG"
    exit 0
  fi
  rm -f "$PIDFILE"
fi

nohup python3 serve.py "$@" >>"$LOG" 2>&1 </dev/null &
pid=$!
echo "$pid" >"$PIDFILE"

# give it a moment to fail fast (port in use, missing mirror, ...)
sleep 1.5
if ! kill -0 "$pid" 2>/dev/null; then
  echo "failed to start; last log lines from $LOG:" >&2
  tail -n 20 "$LOG" >&2
  rm -f "$PIDFILE"
  exit 1
fi

echo "pi offline mirror started (pid $pid)"
echo "  log:  $LOG"
echo "  pid:  $PIDFILE"
tail -n 5 "$LOG"