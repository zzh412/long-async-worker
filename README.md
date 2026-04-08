# Long Async Worker

A day-worker that reads a direction, continuously optimizes toward it via OpenClaw, and logs everything until time's up.

Not a command-result agent. This is an **open-ended optimizer** — you give it a direction, it works toward it for hours, you review and adjust when you're ready.

## How it works

```
You (morning):  edit direction.md → what to work on today
Worker:         reads direction → asks claw → logs result → repeat
                (respects rate limits, stops at scheduled time)
You (evening):  read worklog.md → review & adjust direction for tomorrow
```

## Quick Start

```bash
pip install -r requirements.txt

# 1. Edit direction.md with today's goal
vim direction.md

# 2. Start in background
./ctl.sh start

# 3. Go do your own thing. Come back anytime:
./ctl.sh log          # last 40 lines of worklog
./ctl.sh log -f       # follow live
./ctl.sh status       # running? how many requests used?

# 4. Want to stop? (finishes current iteration gracefully)
./ctl.sh stop

# 5. Adjust direction, restart
vim direction.md
./ctl.sh start
```

## ctl.sh — Control the Worker

| Command | What it does |
|---------|-------------|
| `./ctl.sh start` | Start worker in background |
| `./ctl.sh stop` | Graceful stop (waits for current claw call to finish) |
| `./ctl.sh status` | Show PID, recent worklog, rate limit usage |
| `./ctl.sh log` | Last 40 lines of worklog |
| `./ctl.sh log -f` | Follow worklog in real-time |
| `./ctl.sh restart` | Stop + start |

`stop` sends SIGTERM. The worker finishes its current iteration, writes the worklog entry, then exits cleanly. No truncated work.

## Testing

```bash
# Single iteration, don't actually call claw
python worker.py --dry-run --ignore-schedule --once

# Single real iteration
python worker.py --ignore-schedule --once

# Run foreground (Ctrl+C to stop)
python worker.py --ignore-schedule
```

## Configuration

Edit `config.yaml`:

- **rate_limit**: Controls how fast the worker burns through your OpenClaw quota (4500 req / 5h plan). Default uses half for worker, half reserved for your manual use.
- **schedule**: Start/stop hours. Worker auto-stops outside these.
- **openclaw**: CLI binary path, session ID, notification target.
- **worker**: Max iterations per day, think pause between iterations.

## Files

| File | Who writes | Purpose |
|------|-----------|---------|
| `direction.md` | Human | Today's optimization direction |
| `worklog.md` | Worker | Everything it did, found, produced |
| `config.yaml` | Human | Worker settings |
| `ctl.sh` | — | Start/stop/status control |
| `.state/` | Worker | PID file, rate limiter state, logs |

## Rate Limiting

Your OpenClaw Plus plan: 4500 requests / 5 hours.

The worker defaults to using half (2250 req / 5h), with a minimum 8-second gap between requests. This means:
- ~450 requests/hour max
- The other 2250 are reserved for your manual claw use
- If the window is exhausted, the worker sleeps until quota refills

Adjust in `config.yaml` → `rate_limit`.

## Running as a daily service (macOS)

```bash
# Create a launchd plist to run every workday at 9am
python setup_launchd.py
```
