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
PID_FILE="$STATE_DIR/worker.pid"           # PID of inner worker.py (managed by worker.py)
SUPERVISOR_PID_FILE="$STATE_DIR/supervisor.pid"  # PID of supervisor wrapper
LOG_FILE="$STATE_DIR/stdout.log"
ERR_FILE="$STATE_DIR/stderr.log"
WORKLOG="$DIR/worklog.md"
PYTHON_BIN="${PYTHON_BIN:-python3}"

mkdir -p "$STATE_DIR"

_alive() {
    # _alive <pid-file>  → echoes pid if alive, returns 0; else returns 1
    local f="$1"
    if [[ -f "$f" ]]; then
        local pid
        pid=$(<"$f")
        if kill -0 "$pid" 2>/dev/null; then
            echo "$pid"
            return 0
        fi
        rm -f "$f"
    fi
    return 1
}

_pid() { _alive "$PID_FILE"; }
_supervisor_pid() { _alive "$SUPERVISOR_PID_FILE"; }

cmd_start() {
    if pid=$(_pid); then
        echo "Worker already running (PID $pid)"
        exit 1
    fi
    if spid=$(_supervisor_pid); then
        echo "Supervisor already running (PID $spid)"
        exit 1
    fi

    echo "Starting supervisor + worker..."
    # Supervisor loop: respawns worker.py on non-zero exit (e.g. fatal error
    # after consecutive_errors threshold), but exits cleanly when worker.py
    # exits with code 0 (schedule end / SIGTERM).
    nohup bash -c '
        echo "$$" > "'"$SUPERVISOR_PID_FILE"'"
        trap "rm -f \"'"$SUPERVISOR_PID_FILE"'\"; exit 0" TERM INT
        while true; do
            "'"$PYTHON_BIN"'" "'"$DIR/worker.py"'" --ignore-schedule
            code=$?
            if [[ $code -eq 0 ]]; then
                echo "[supervisor] worker exited cleanly, stopping."
                break
            fi
            echo "[supervisor] worker exited code=$code, restarting in 30s..."
            sleep 30
        done
        rm -f "'"$SUPERVISOR_PID_FILE"'"
    ' > "$LOG_FILE" 2> "$ERR_FILE" &

    sleep 1
    if spid=$(_supervisor_pid); then
        echo "Supervisor started (PID $spid)"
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
    local stopped=0

    # Stop the inner worker first (lets it finish current iteration)
    if pid=$(_pid); then
        echo "Stopping worker (PID $pid)... waiting for current iteration to finish."
        kill -TERM "$pid"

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
        stopped=1
    fi

    # Then stop the supervisor so it doesn't respawn
    if spid=$(_supervisor_pid); then
        echo "Stopping supervisor (PID $spid)..."
        kill -TERM "$spid" 2>/dev/null || true
        sleep 1
        if kill -0 "$spid" 2>/dev/null; then
            kill -9 "$spid" 2>/dev/null || true
        fi
        rm -f "$SUPERVISOR_PID_FILE"
        stopped=1
    fi

    [[ $stopped -eq 1 ]] && echo "Stopped." || echo "Not running."
}

cmd_status() {
    if spid=$(_supervisor_pid); then
        echo "Supervisor running (PID $spid)"
    fi
    if pid=$(_pid); then
        echo "Worker running (PID $pid)"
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
