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
import errno
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Optional

import yaml

from direction_engine import DirectionEngine, init_direction_files
from knowledge import (
    BraveBudgetGuard,
    build_provider_from_env as build_brave_arxiv_provider,
)

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

ROOT = Path(__file__).resolve().parent
STATE_DIR = ROOT / ".state"
PID_FILE = STATE_DIR / "worker.pid"

# OpenClaw session storage convention.
# claw stores per-session jsonl files and a sibling .lock file:
#   ~/.openclaw/agents/main/sessions/<session-id>.jsonl
#   ~/.openclaw/agents/main/sessions/<session-id>.jsonl.lock
# When a previous claw subprocess is killed/crashes, the lock can leak and
# block all future calls until manually cleared. We probe & clean it.
OPENCLAW_SESSIONS_DIR = Path.home() / ".openclaw" / "agents" / "main" / "sessions"

# Sentinel error prefixes that claw_ask returns.
ERR_PREFIX = "[ERROR]"
ERR_LOCKED = "[ERROR_LOCKED]"
ERR_TIMEOUT = "[ERROR_TIMEOUT]"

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

def _pid_alive(pid: int) -> bool:
    """Return True iff a process with this PID is currently running."""
    try:
        os.kill(pid, 0)
        return True
    except OSError as e:
        return e.errno != errno.ESRCH


def cleanup_stale_session_lock(session_id: str) -> bool:
    """
    Remove a session .lock file if its holder PID is dead.

    Yesterday's failure mode: PID 86775 held long-worker.jsonl.lock for 40+
    minutes after dying, causing every subsequent claw call to fail with
    "session file locked (timeout 10000ms)" and burning rate-limit quota.

    Returns True if a stale lock was removed.
    """
    lock_path = OPENCLAW_SESSIONS_DIR / f"{session_id}.jsonl.lock"
    if not lock_path.exists():
        return False

    # The lock file may store the holder PID as plain text or in a small JSON
    # blob. Be lenient about either form.
    holder_pid: int | None = None
    try:
        raw = lock_path.read_text().strip()
        # Try plain integer first, then JSON object with a "pid" field.
        try:
            holder_pid = int(raw)
        except ValueError:
            try:
                data = json.loads(raw)
                if isinstance(data, dict):
                    pid_val = data.get("pid")
                    if isinstance(pid_val, int):
                        holder_pid = pid_val
                    elif isinstance(pid_val, str) and pid_val.isdigit():
                        holder_pid = int(pid_val)
            except json.JSONDecodeError:
                holder_pid = None
    except OSError:
        return False

    # If we cannot identify the holder, leave it alone — could be a live one
    # using fcntl-style locking with no body.
    if holder_pid is None:
        return False

    if _pid_alive(holder_pid):
        return False  # legitimately held

    try:
        lock_path.unlink()
        print(f"[lock-cleanup] removed stale lock for session={session_id} (dead PID {holder_pid})")
        return True
    except OSError:
        return False


def _extract_text_from_claw_json(data) -> str:
    """
    Walk the claw JSON envelope and extract human-meaningful text.

    Real shape (observed):
        {"runId": "...", "status": "ok", "summary": "completed",
         "result": {"payloads": [{"text": "...", "mediaUrl": null}, ...],
                    "meta": {...big report...}}}

    We want only the payload text — NOT the systemPromptReport, tools list,
    or other meta fields, which were polluting worklog & explored.jsonl.
    """
    if not isinstance(data, dict):
        return ""

    result = data.get("result")
    if isinstance(result, dict):
        payloads = result.get("payloads")
        if isinstance(payloads, list):
            chunks = []
            for p in payloads:
                if isinstance(p, dict):
                    txt = p.get("text")
                    if txt:
                        chunks.append(str(txt))
            if chunks:
                return "\n\n".join(chunks)
        # some envelope variants put text at result.text
        if isinstance(result.get("text"), str):
            return result["text"]

    # Legacy / fallback keys (kept for safety, but should not normally hit)
    for key in ("reply", "text", "content"):
        v = data.get(key)
        if isinstance(v, str) and v:
            return v

    return ""


def _is_lock_error(text: str) -> bool:
    return "session file locked" in text or "jsonl.lock" in text


def claw_ask(message: str, cfg: dict, dry_run: bool = False) -> str:
    """
    Send a message to OpenClaw agent and return the agent's text reply.

    On error, returns a sentinel string starting with one of:
        ERR_LOCKED   — session lockfile contention (will be auto-cleaned + retried once)
        ERR_TIMEOUT  — subprocess hit configured timeout
        ERR_PREFIX   — generic non-zero exit
    """
    claw_cfg = cfg["openclaw"]
    session_id = claw_cfg["session_id"]
    cmd = [
        claw_cfg["bin"], "agent",
        "--message", message,
        "--session-id", session_id,
        "--json",
    ]
    for flag in claw_cfg.get("agent_flags", []):
        cmd.append(flag)

    if dry_run:
        print(f"[dry-run] would call: {' '.join(cmd[:6])}...")
        return "(dry-run: no response)"

    # Proactive cleanup: if a previous run leaked a lock file, remove it now
    # before we even spawn claw. This avoids burning a fallback model chain.
    cleanup_stale_session_lock(session_id)

    timeout = cfg["openclaw"].get("timeout", 600)

    def _run_once() -> tuple[int, str, str]:
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
            return r.returncode, r.stdout, r.stderr
        except subprocess.TimeoutExpired:
            return -1, "", "TIMEOUT"
        except FileNotFoundError:
            return -2, "", f"openclaw binary not found at: {claw_cfg['bin']}"

    rc, stdout, stderr = _run_once()

    # Special-case lock errors: try to clean and retry exactly once.
    if rc != 0 and _is_lock_error(stderr + stdout):
        if cleanup_stale_session_lock(session_id):
            print("[claw-ask] retrying after stale-lock cleanup")
            rc, stdout, stderr = _run_once()
        else:
            return f"{ERR_LOCKED} session file locked and holder still alive"

    if rc == -1:
        return f"{ERR_TIMEOUT} claw timed out after {timeout}s"
    if rc == -2:
        return f"{ERR_PREFIX} {stderr}"
    if rc != 0:
        first_line = (stderr.strip().splitlines() or [""])[0][:200]
        return f"{ERR_PREFIX} claw returned {rc}: {first_line}"

    # Parse the JSON envelope and pull out only the payload text.
    try:
        data = json.loads(stdout)
    except json.JSONDecodeError:
        # claw didn't give us JSON for some reason — return raw stdout but cap it
        return stdout.strip()[:8000]

    text = _extract_text_from_claw_json(data)
    if not text:
        # Empty payload typically means agent stopped early; surface as error
        # so the main loop can apply cooldown instead of writing a useless entry.
        stop_reason = ""
        if isinstance(data, dict):
            stop_reason = (data.get("result", {}) or {}).get("meta", {}).get("stopReason", "")
        return f"{ERR_PREFIX} empty payload (stopReason={stop_reason or 'unknown'})"

    return text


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
    """Generic appender for session-level events (BLOCKED, FATAL, Session
    ended, Direction Review). Preserves the entry body verbatim under a
    timestamped Event header.

    For per-iteration logging use append_iteration_log() — that one writes
    a structured Prompt+Response section.
    """
    path = ROOT / cfg["worker"]["worklog_file"]
    now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with open(path, "a") as f:
        f.write(f"\n\n---\n## Event [{now}]\n\n{entry}\n")


def append_iteration_log(
    iteration: int,
    prompt: str,
    response: str,
    cfg: dict,
    stimulus: Optional[dict] = None,
) -> None:
    """
    Write one iteration to worklog in a clean, navigable format:

        ---
        ## Iteration N — YYYY-MM-DD HH:MM:SS
        stimulus: <kind> <meta>

        ### Prompt sent

        <full prompt>

        ### Response received

        <claw response or error>

    The stimulus header line lets you `grep '^## Iteration\|^stimulus:'`
    to skim what was injected each round without reading the full body.
    """
    path = ROOT / cfg["worker"]["worklog_file"]
    now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    if stimulus is None:
        stim_line = "stimulus: none"
    else:
        kind = stimulus.get("kind", "?")
        meta = stimulus.get("meta", {})
        if kind == "knowledge":
            q = meta.get("query", "?")
            cached = " (cached)" if meta.get("cached") else ""
            stim_line = f"stimulus: knowledge — query: {q}{cached}"
        else:
            stim_line = f"stimulus: text — {meta.get('source', '?')}"

    block = (
        f"\n\n---\n"
        f"## Iteration {iteration} — {now}\n"
        f"{stim_line}\n\n"
        f"### Prompt sent\n\n"
        f"{prompt}\n\n"
        f"### Response received\n\n"
        f"{response}\n"
    )
    with open(path, "a") as f:
        f.write(block)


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

    now = datetime.datetime.now()
    start = now.replace(hour=sched["start_hour"], minute=sched.get("start_minute", 0), second=0)
    stop = now.replace(hour=sched["stop_hour"], minute=sched.get("stop_minute", 0), second=0)
    return start <= now < stop

# ---------------------------------------------------------------------------
# Main Loop
# ---------------------------------------------------------------------------

LEGACY_PROMPT = """You are a long-running async worker. Your job is to continuously optimize toward the direction given by the human.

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


_RESPONSE_HEADER = "### Response received"
_NEXT_SECTION_RE = re.compile(r"\n---\n## Iteration ", re.MULTILINE)


def _get_recent_work(cfg: dict, max_chars: int = 3000) -> str:
    """
    Extract only the recent **agent responses** from worklog.

    We deliberately do NOT return raw worklog tail — that would re-feed our
    own prompt template (Objective/Constraints/...) into the next prompt's
    "Recent Work" slot, creating self-referential noise. The agent only
    needs to see what *it* wrote last.

    Walks backwards through "### Response received" sections, accumulating
    until max_chars is hit.
    """
    worklog_path = ROOT / cfg["worker"]["worklog_file"]
    if not worklog_path.exists():
        return ""
    content = worklog_path.read_text()

    # Find all positions of the response header
    parts = content.split("\n" + _RESPONSE_HEADER + "\n")
    if len(parts) <= 1:
        return ""  # no responses yet

    # parts[0] = preamble; parts[1:] each begin with one response body
    bodies = []
    for body in parts[1:]:
        # cut at the next iteration header if any
        m = _NEXT_SECTION_RE.search(body)
        if m:
            body = body[: m.start()]
        bodies.append(body.strip())

    # Walk newest → oldest, take what fits
    result = []
    total = 0
    for body in reversed(bodies):
        if total + len(body) > max_chars:
            # take a tail slice of the oldest body that fits
            remaining = max_chars - total
            if remaining > 200:  # only worth slicing if meaningful chunk left
                result.insert(0, "...\n" + body[-remaining:])
            break
        result.insert(0, body)
        total += len(body)

    return "\n\n---\n\n".join(result)


def _extract_approach(response: str) -> tuple[str, str]:
    """Extract approach and outcome from agent response for explored path logging."""
    approach = ""
    outcome = "unknown"

    approach_match = re.search(r'\*\*Approach:\*\*\s*(.+?)(?:\n|$)', response)
    if approach_match:
        approach = approach_match.group(1).strip()

    result_match = re.search(r'\*\*Result:\*\*\s*(.+?)(?:\n\*\*|$)', response, re.DOTALL)
    if result_match:
        result_text = result_match.group(1).strip()[:200]
        if any(w in result_text.lower() for w in ["error", "fail", "bug", "broken"]):
            outcome = "failed"
        elif any(w in result_text.lower() for w in ["pass", "success", "work", "done", "created"]):
            outcome = "success"
        else:
            outcome = "partial"

    return approach, outcome


def _is_error_response(response: str) -> bool:
    return response.startswith(ERR_PREFIX) or response.startswith(ERR_LOCKED) or response.startswith(ERR_TIMEOUT)


def run_iteration(iteration: int, cfg: dict, rate_limiter: RateLimiter,
                  dry_run: bool, engine: DirectionEngine = None) -> str:
    recent_work = _get_recent_work(cfg)

    # Generate prompt: engine mode or legacy mode
    stimulus: Optional[dict] = None
    if engine:
        prompt = engine.generate_prompt(iteration, recent_work)
        stimulus = engine.last_stimulus  # whatever sample_perturbation() set
    else:
        direction = read_direction(cfg)
        prompt = LEGACY_PROMPT.format(direction=direction, recent_work=recent_work)

    # rate limit
    waited = rate_limiter.wait_if_needed()
    if waited > 0:
        print(f"  (waited {waited:.0f}s for rate limit)")

    print(f"[iter {iteration}] asking claw... (remaining quota: {rate_limiter.remaining})")
    response = claw_ask(prompt, cfg, dry_run=dry_run)

    # Only count successful calls against the rate limit. Yesterday's failure
    # mode burned 3 iterations of quota on locked-session errors that never
    # actually reached a model — never repeat that.
    if not _is_error_response(response):
        rate_limiter.record()

    # log explored path (engine mode only) — and only on real responses
    if engine and not dry_run and not _is_error_response(response):
        approach, outcome = _extract_approach(response)
        summary = approach or response[:100].replace("\n", " ")
        engine.record_explored(summary=summary, outcome=outcome, approach=approach)

    # Structured iteration log: prompt + response, navigable by header
    append_iteration_log(iteration, prompt, response, cfg, stimulus=stimulus)

    return response


def run_review(cfg: dict, engine: DirectionEngine, rate_limiter: RateLimiter) -> str:
    """Run a direction review using the current worklog (for strong model feedback)."""
    recent_work = _get_recent_work(cfg, max_chars=6000)
    review_prompt = engine.generate_review_prompt(recent_work)

    waited = rate_limiter.wait_if_needed()
    if waited > 0:
        print(f"  (waited {waited:.0f}s for rate limit)")

    print("[review] asking strong model to review direction...")
    response = claw_ask(review_prompt, cfg)
    rate_limiter.record()

    # extract and apply amendments
    amendments = re.findall(r'AMENDMENT:\s*(.+?)(?=AMENDMENT:|NO_AMENDMENT|$)', response, re.DOTALL)
    for amendment in amendments:
        amendment = amendment.strip()
        if amendment:
            engine.append_amendment(amendment, source="review_model")
            print(f"  [amendment added] {amendment[:80]}...")

    append_worklog(f"**Direction Review**\n\n{response}", cfg)
    return response


def main():
    parser = argparse.ArgumentParser(description="Long Async Worker")
    parser.add_argument("--once", action="store_true", help="Run a single iteration")
    parser.add_argument("--dry-run", action="store_true", help="Don't actually call claw")
    parser.add_argument("--ignore-schedule", action="store_true", help="Run regardless of time")
    parser.add_argument("--init-direction", action="store_true",
                        help="Initialize direction engine files from existing direction.md")
    args = parser.parse_args()

    cfg = load_config()
    STATE_DIR.mkdir(exist_ok=True)

    # --- Direction Engine setup ---
    engine_cfg = cfg.get("direction_engine", {})
    engine_enabled = engine_cfg.get("enabled", False)
    engine = None

    if args.init_direction:
        direction_dir = ROOT / cfg["worker"].get("direction_dir", "./direction")
        old_direction = read_direction(cfg)
        init_direction_files(direction_dir, old_direction)
        print("\nNext steps:")
        print("  1. Edit direction/objective.md — remove HOW, keep only WHAT")
        print("  2. Edit direction/constraints.md — add hard boundaries")
        print("  3. Edit direction/evaluation.md — add measurable success criteria")
        print("  4. Set direction_engine.enabled: true in config.yaml")
        return

    if engine_enabled:
        direction_dir = ROOT / cfg["worker"].get("direction_dir", "./direction")
        if not direction_dir.exists():
            print(f"[error] direction engine enabled but {direction_dir} not found.")
            print(f"  Run: python worker.py --init-direction")
            sys.exit(1)

        # Optional: external knowledge perturbation provider with budget guard
        knowledge_provider = None
        budget_guard = None
        knowledge_cfg = engine_cfg.get("knowledge_perturbation", {}) or {}
        if knowledge_cfg.get("enabled"):
            provider_name = knowledge_cfg.get("provider", "brave_arxiv")
            if provider_name == "brave_arxiv":
                monthly_cap = int(knowledge_cfg.get("monthly_budget_requests", 0))
                if monthly_cap > 0:
                    budget_guard = BraveBudgetGuard(
                        state_file=STATE_DIR / "brave_usage.json",
                        monthly_cap=monthly_cap,
                    )
                knowledge_provider = build_brave_arxiv_provider(
                    knowledge_cfg, budget_guard=budget_guard
                )
                if knowledge_provider is None:
                    print("[warn] BRAVE_API_KEY not set; knowledge perturbation disabled")
            else:
                print(f"[warn] unknown knowledge provider: {provider_name!r}, disabling")

        engine = DirectionEngine(
            direction_dir=direction_dir,
            noise_rate=engine_cfg.get("noise_rate", 0.25),
            knowledge_provider=knowledge_provider,
            knowledge_weight=float(knowledge_cfg.get("weight", 0.0)),
            knowledge_queries=knowledge_cfg.get("queries", []) or [],
            cache_ttl_seconds=knowledge_cfg.get("cache_ttl_seconds"),
        )

        kp_status = "off"
        if knowledge_provider:
            ttl = engine.cache_ttl_seconds
            ttl_desc = f"ttl={ttl}s" if ttl else "ttl=infinite"
            if budget_guard:
                snap = budget_guard.snapshot()
                kp_status = (f"on ({ttl_desc}, budget {snap['requests']}/{snap['cap']} "
                             f"used this month)")
            else:
                kp_status = f"on ({ttl_desc}, no budget cap)"
        print(f"[engine] Direction Engine active (noise_rate={engine.noise_rate}, knowledge={kp_status})")

    review_interval = engine_cfg.get("review_interval", 15)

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
    error_cooldown = cfg.get("rate_limit", {}).get("cooldown_after_error_seconds", 60)
    max_consecutive_errors = cfg.get("worker", {}).get("max_consecutive_errors", 8)

    direction_source = "engine" if engine else ROOT / cfg['worker']['direction_file']
    print(f"=== Long Async Worker ===")
    print(f"Direction: {direction_source}")
    print(f"Worklog:   {ROOT / cfg['worker']['worklog_file']}")
    print(f"Rate:      {rate_limiter.remaining}/{cfg['rate_limit']['max_requests_per_5h']} remaining in window")
    sched = cfg['schedule']
    stop_min = sched.get('stop_minute', 0)
    print(f"Schedule:  {sched['start_hour']}:00 - {sched['stop_hour']}:{stop_min:02d}")
    print()

    if not args.ignore_schedule and not is_within_schedule(cfg):
        print(f"Outside schedule. Use --ignore-schedule to override.")
        if not args.once:
            sys.exit(0)

    write_day_header(cfg)
    write_pid()

    if args.once:
        response = run_iteration(1, cfg, rate_limiter, args.dry_run, engine=engine)
        print(f"\n--- Response ---\n{response}")
        return

    # main loop
    iteration = 0  # only successful iterations are counted
    consecutive_errors = 0
    try:
        while iteration < max_iters and not _stop.is_set():
            if not args.ignore_schedule and not is_within_schedule(cfg):
                print(f"\n[schedule] Work hours ended. Stopping.")
                break

            next_iter = iteration + 1

            # periodic direction review (engine mode only) — only on real iters
            if engine and review_interval > 0 and next_iter % review_interval == 0 and consecutive_errors == 0:
                run_review(cfg, engine, rate_limiter)

            response = run_iteration(next_iter, cfg, rate_limiter, args.dry_run, engine=engine)

            if _stop.is_set():
                break

            if _is_error_response(response):
                consecutive_errors += 1
                # Exponential-ish backoff: 1x, 2x, 4x ... capped at 10x cooldown
                backoff = error_cooldown * min(2 ** (consecutive_errors - 1), 10)
                print(f"  [error #{consecutive_errors}] {response[:120]}")
                print(f"  cooling down {backoff}s before retry...")

                if consecutive_errors >= max_consecutive_errors:
                    msg = (f"Worker giving up after {consecutive_errors} consecutive errors. "
                           f"Last: {response[:200]}")
                    print(f"\n[fatal] {msg}")
                    append_worklog(f"**FATAL**: {msg}", cfg)
                    claw_notify(msg, cfg)
                    sys.exit(2)  # non-zero so a supervisor (ctl.sh) will restart

                _interruptible_sleep(backoff)
                continue  # do NOT advance iteration counter on error

            # success path
            iteration = next_iter
            consecutive_errors = 0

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
