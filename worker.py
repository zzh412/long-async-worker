#!/usr/bin/env python3
"""
Long Async Worker — a day-worker that reads a direction, works toward it
continuously via OpenClaw, and logs everything until time's up.

Usage:
    python worker.py                # run with config.yaml defaults
    python worker.py --once         # single iteration (for testing)
    python worker.py --dry-run      # print what would be sent, don't call claw
"""

import argparse
import datetime
import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import yaml

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

ROOT = Path(__file__).resolve().parent
STATE_DIR = ROOT / ".state"
PID_FILE = STATE_DIR / "worker.pid"

# Global stop event — set by SIGTERM/SIGINT for graceful shutdown
_stop = threading.Event()

def _handle_signal(signum, frame):
    print(f"\n[signal] received {signal.Signals(signum).name}, stopping after current iteration...")
    _stop.set()

def _interruptible_sleep(seconds: float):
    """Sleep that wakes up immediately when stop is requested."""
    _stop.wait(timeout=seconds)

def load_config() -> dict:
    with open(ROOT / "config.yaml") as f:
        return yaml.safe_load(f)

def write_pid():
    STATE_DIR.mkdir(exist_ok=True)
    PID_FILE.write_text(str(os.getpid()))

def remove_pid():
    PID_FILE.unlink(missing_ok=True)

# ---------------------------------------------------------------------------
# Rate Limiter — token bucket, persisted to disk so restarts don't reset
# ---------------------------------------------------------------------------

class RateLimiter:
    """Simple sliding-window rate limiter with file-based persistence."""

    def __init__(self, max_requests_per_5h: int, min_interval: float, state_file: Path):
        self.max_requests = max_requests_per_5h
        self.window = 5 * 3600  # 5 hours in seconds
        self.min_interval = min_interval
        self.state_file = state_file
        self.timestamps: list[float] = []
        self._load()

    def _load(self):
        if self.state_file.exists():
            try:
                data = json.loads(self.state_file.read_text())
                self.timestamps = data.get("timestamps", [])
            except (json.JSONDecodeError, KeyError):
                self.timestamps = []
        self._prune()

    def _save(self):
        self._prune()
        self.state_file.write_text(json.dumps({"timestamps": self.timestamps}))

    def _prune(self):
        cutoff = time.time() - self.window
        self.timestamps = [t for t in self.timestamps if t > cutoff]

    def wait_if_needed(self) -> float:
        """Block until we're allowed to make a request. Returns seconds waited."""
        waited = 0.0

        # respect min interval
        if self.timestamps:
            since_last = time.time() - self.timestamps[-1]
            if since_last < self.min_interval:
                gap = self.min_interval - since_last
                _interruptible_sleep(gap)
                waited += gap

        # respect window cap
        self._prune()
        while len(self.timestamps) >= self.max_requests:
            sleep_for = self.timestamps[0] + self.window - time.time() + 1
            if sleep_for > 0:
                print(f"[rate-limit] window full ({len(self.timestamps)}/{self.max_requests}), sleeping {sleep_for:.0f}s")
                _interruptible_sleep(sleep_for)
                if _stop.is_set():
                    return waited
                waited += sleep_for
            self._prune()

        return waited

    def record(self):
        self.timestamps.append(time.time())
        self._save()

    @property
    def remaining(self) -> int:
        self._prune()
        return max(0, self.max_requests - len(self.timestamps))

# ---------------------------------------------------------------------------
# OpenClaw interface
# ---------------------------------------------------------------------------

def claw_ask(message: str, cfg: dict, dry_run: bool = False) -> str:
    """Send a message to OpenClaw agent and return the response."""
    claw_cfg = cfg["openclaw"]
    cmd = [
        claw_cfg["bin"], "agent",
        "--message", message,
        "--session-id", claw_cfg["session_id"],
        "--json",
    ]
    for flag in claw_cfg.get("agent_flags", []):
        cmd.append(flag)

    if dry_run:
        print(f"[dry-run] would call: {' '.join(cmd[:6])}...")
        return "(dry-run: no response)"

    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=cfg["openclaw"].get("timeout", 600),
        )
        if result.returncode != 0:
            return f"[ERROR] claw returned {result.returncode}: {result.stderr.strip()}"

        # try to parse JSON response
        try:
            data = json.loads(result.stdout)
            return data.get("reply", data.get("text", data.get("content", result.stdout.strip())))
        except json.JSONDecodeError:
            return result.stdout.strip()

    except subprocess.TimeoutExpired:
        return "[ERROR] claw timed out"
    except FileNotFoundError:
        return f"[ERROR] openclaw binary not found at: {claw_cfg['bin']}"


def claw_notify(message: str, cfg: dict):
    """Send a notification to the human via OpenClaw message send."""
    claw_cfg = cfg["openclaw"]
    target = claw_cfg.get("notify_target", "")
    channel = claw_cfg.get("notify_channel", "")
    if not target or not channel:
        return  # notifications not configured

    cmd = [
        claw_cfg["bin"], "message", "send",
        "--target", target,
        "--channel", channel,
        "--message", message,
    ]
    try:
        subprocess.run(cmd, capture_output=True, timeout=30)
    except Exception:
        pass  # best-effort

# ---------------------------------------------------------------------------
# Direction & Worklog
# ---------------------------------------------------------------------------

def read_direction(cfg: dict) -> str:
    path = ROOT / cfg["worker"]["direction_file"]
    if not path.exists():
        return "(no direction file found)"
    return path.read_text().strip()


def append_worklog(entry: str, cfg: dict):
    path = ROOT / cfg["worker"]["worklog_file"]
    now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with open(path, "a") as f:
        f.write(f"\n---\n### [{now}]\n\n{entry}\n")


def write_day_header(cfg: dict):
    path = ROOT / cfg["worker"]["worklog_file"]
    now = datetime.datetime.now().strftime("%Y-%m-%d")
    with open(path, "a") as f:
        f.write(f"\n\n# ========== {now} ==========\n")

# ---------------------------------------------------------------------------
# Schedule
# ---------------------------------------------------------------------------

def is_within_schedule(cfg: dict) -> bool:
    sched = cfg["schedule"]
    tz_name = sched.get("timezone", "Asia/Shanghai")

    # use system time — for proper tz support, install pytz/zoneinfo
    now = datetime.datetime.now()
    return sched["start_hour"] <= now.hour < sched["stop_hour"]

# ---------------------------------------------------------------------------
# Main Loop
# ---------------------------------------------------------------------------

ITERATION_PROMPT = """You are a long-running async worker. Your job is to continuously optimize toward the direction given by the human.

## Current Direction
{direction}

## Work Done So Far Today
{recent_work}

## Your Task Now
1. Based on the direction and previous work, decide what the NEXT concrete small step is.
2. Execute that step (think, analyze, produce output, write code, whatever is needed).
3. Report what you did and what you found/produced.

Be concrete and actionable. Don't repeat previous work. Push forward.
If you're stuck or need human input, say "BLOCKED: <reason>" and stop.

Respond in this format:
**Action:** what you did
**Result:** what happened / what you produced
**Next:** what should come next
"""


def run_iteration(iteration: int, cfg: dict, rate_limiter: RateLimiter, dry_run: bool) -> str:
    direction = read_direction(cfg)

    # read recent worklog (last 3000 chars to stay within context)
    worklog_path = ROOT / cfg["worker"]["worklog_file"]
    recent_work = ""
    if worklog_path.exists():
        content = worklog_path.read_text()
        recent_work = content[-3000:] if len(content) > 3000 else content

    prompt = ITERATION_PROMPT.format(direction=direction, recent_work=recent_work)

    # rate limit
    waited = rate_limiter.wait_if_needed()
    if waited > 0:
        print(f"  (waited {waited:.0f}s for rate limit)")

    print(f"[iter {iteration}] asking claw... (remaining quota: {rate_limiter.remaining})")
    response = claw_ask(prompt, cfg, dry_run=dry_run)
    rate_limiter.record()

    # log it
    log_entry = f"**Iteration {iteration}**\n\n{response}"
    append_worklog(log_entry, cfg)

    return response


def main():
    parser = argparse.ArgumentParser(description="Long Async Worker")
    parser.add_argument("--once", action="store_true", help="Run a single iteration")
    parser.add_argument("--dry-run", action="store_true", help="Don't actually call claw")
    parser.add_argument("--ignore-schedule", action="store_true", help="Run regardless of time")
    args = parser.parse_args()

    cfg = load_config()
    STATE_DIR.mkdir(exist_ok=True)

    # signal handling for graceful stop
    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    rate_limiter = RateLimiter(
        max_requests_per_5h=cfg["rate_limit"]["max_requests_per_5h"],
        min_interval=cfg["rate_limit"]["min_interval_seconds"],
        state_file=STATE_DIR / "rate_limiter.json",
    )

    max_iters = cfg["worker"]["max_iterations_per_day"]
    think_pause = cfg["worker"]["iteration_think_seconds"]

    print(f"=== Long Async Worker ===")
    print(f"Direction: {ROOT / cfg['worker']['direction_file']}")
    print(f"Worklog:   {ROOT / cfg['worker']['worklog_file']}")
    print(f"Rate:      {rate_limiter.remaining}/{cfg['rate_limit']['max_requests_per_5h']} remaining in window")
    print(f"Schedule:  {cfg['schedule']['start_hour']}:00 - {cfg['schedule']['stop_hour']}:00")
    print()

    if not args.ignore_schedule and not is_within_schedule(cfg):
        print(f"Outside schedule. Use --ignore-schedule to override.")
        if not args.once:
            sys.exit(0)

    write_day_header(cfg)
    write_pid()

    if args.once:
        response = run_iteration(1, cfg, rate_limiter, args.dry_run)
        print(f"\n--- Response ---\n{response}")
        return

    # main loop
    iteration = 0
    try:
        while iteration < max_iters and not _stop.is_set():
            if not args.ignore_schedule and not is_within_schedule(cfg):
                print(f"\n[schedule] Work hours ended. Stopping.")
                break

            iteration += 1
            response = run_iteration(iteration, cfg, rate_limiter, args.dry_run)

            if _stop.is_set():
                break

            # check if blocked
            if "BLOCKED:" in response:
                reason = response.split("BLOCKED:")[1].strip().split("\n")[0]
                print(f"\n[blocked] {reason}")
                append_worklog(f"**BLOCKED**: {reason}\n\nWaiting for human input.", cfg)
                claw_notify(f"Worker blocked: {reason}\nEdit direction.md and restart.", cfg)
                break

            print(f"  done. sleeping {think_pause}s before next iteration...")
            _interruptible_sleep(think_pause)

    except KeyboardInterrupt:
        print("\n[interrupted] Stopping gracefully.")

    # end-of-day summary
    print(f"\nCompleted {iteration} iterations.")
    summary_msg = f"Worker finished: {iteration} iterations today. Check worklog.md for details."
    claw_notify(summary_msg, cfg)
    append_worklog(f"**Session ended** — {iteration} iterations completed.", cfg)
    remove_pid()


if __name__ == "__main__":
    main()
