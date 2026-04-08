#!/usr/bin/env bash
#
# Long Async Worker control script
#
# Usage:
#   ./ctl.sh start              # start in background
#   ./ctl.sh stop               # graceful stop (finishes current iteration)
#   ./ctl.sh status             # is it running? how many iterations?
#   ./ctl.sh log                # tail the worklog
#   ./ctl.sh log -f             # follow the worklog live
#   ./ctl.sh restart            # stop + start

set -euo pipefail

DIR="$(cd "$(dirname "$0")" && pwd)"
STATE_DIR="$DIR/.state"
PID_FILE="$STATE_DIR/worker.pid"
LOG_FILE="$STATE_DIR/stdout.log"
ERR_FILE="$STATE_DIR/stderr.log"
WORKLOG="$DIR/worklog.md"

mkdir -p "$STATE_DIR"

_pid() {
    if [[ -f "$PID_FILE" ]]; then
        local pid
        pid=$(<"$PID_FILE")
        if kill -0 "$pid" 2>/dev/null; then
            echo "$pid"
            return 0
        fi
        # stale pid file
        rm -f "$PID_FILE"
    fi
    return 1
}

cmd_start() {
    if pid=$(_pid); then
        echo "Already running (PID $pid)"
        exit 1
    fi

    echo "Starting worker..."
    nohup python3 "$DIR/worker.py" --ignore-schedule \
        > "$LOG_FILE" 2> "$ERR_FILE" &
    local new_pid=$!

    # wait a moment to confirm it started
    sleep 1
    if kill -0 "$new_pid" 2>/dev/null; then
        echo "Started (PID $new_pid)"
        echo "  Worklog:  $WORKLOG"
        echo "  Stdout:   $LOG_FILE"
        echo "  Stderr:   $ERR_FILE"
        echo ""
        echo "  ./ctl.sh log -f    # watch live"
        echo "  ./ctl.sh stop      # stop gracefully"
    else
        echo "Failed to start. Check $ERR_FILE"
        exit 1
    fi
}

cmd_stop() {
    if ! pid=$(_pid); then
        echo "Not running."
        return 0
    fi

    echo "Stopping (PID $pid)... waiting for current iteration to finish."
    kill -TERM "$pid"

    # wait up to 10 minutes (claw calls can take a while)
    local waited=0
    while kill -0 "$pid" 2>/dev/null && [[ $waited -lt 600 ]]; do
        sleep 2
        waited=$((waited + 2))
        printf "."
    done
    echo ""

    if kill -0 "$pid" 2>/dev/null; then
        echo "Still running after ${waited}s, sending SIGKILL."
        kill -9 "$pid"
    fi

    rm -f "$PID_FILE"
    echo "Stopped."
}

cmd_status() {
    if pid=$(_pid); then
        echo "Running (PID $pid)"
        # show last few lines of log
        echo ""
        echo "--- Last 10 lines of worklog ---"
        tail -10 "$WORKLOG" 2>/dev/null || echo "(empty)"
        echo ""
        echo "--- Rate limiter ---"
        if [[ -f "$STATE_DIR/rate_limiter.json" ]]; then
            local count
            count=$(python3 -c "
import json, time
d = json.load(open('$STATE_DIR/rate_limiter.json'))
ts = [t for t in d.get('timestamps',[]) if t > time.time() - 5*3600]
print(f'{len(ts)} requests in current 5h window')
" 2>/dev/null || echo "unknown")
            echo "  $count"
        fi
    else
        echo "Not running."
    fi
}

cmd_log() {
    if [[ "${1:-}" == "-f" ]]; then
        echo "Following worklog (Ctrl+C to stop watching)..."
        tail -f "$WORKLOG"
    else
        tail -40 "$WORKLOG"
    fi
}

cmd_restart() {
    cmd_stop
    sleep 1
    cmd_start
}

case "${1:-help}" in
    start)   cmd_start ;;
    stop)    cmd_stop ;;
    status)  cmd_status ;;
    log)     shift; cmd_log "$@" ;;
    restart) cmd_restart ;;
    *)
        echo "Usage: $0 {start|stop|status|log [-f]|restart}"
        exit 1
        ;;
esac
