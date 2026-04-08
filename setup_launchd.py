#!/usr/bin/env python3
"""Generate and install a macOS launchd plist to run the worker on schedule."""

import os
import subprocess
import sys
from pathlib import Path

LABEL = "com.openclaw.long-async-worker"
WORKER_DIR = Path(__file__).resolve().parent
PYTHON = sys.executable
PLIST_DIR = Path.home() / "Library" / "LaunchAgents"

PLIST_CONTENT = f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>{LABEL}</string>

    <key>ProgramArguments</key>
    <array>
        <string>{PYTHON}</string>
        <string>{WORKER_DIR / 'worker.py'}</string>
    </array>

    <key>WorkingDirectory</key>
    <string>{WORKER_DIR}</string>

    <key>StartCalendarInterval</key>
    <dict>
        <key>Hour</key>
        <integer>9</integer>
        <key>Minute</key>
        <integer>0</integer>
    </dict>

    <key>StandardOutPath</key>
    <string>{WORKER_DIR / '.state' / 'stdout.log'}</string>

    <key>StandardErrorPath</key>
    <string>{WORKER_DIR / '.state' / 'stderr.log'}</string>

    <key>EnvironmentVariables</key>
    <dict>
        <key>PATH</key>
        <string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin</string>
    </dict>
</dict>
</plist>
"""


def main():
    PLIST_DIR.mkdir(parents=True, exist_ok=True)
    (WORKER_DIR / ".state").mkdir(exist_ok=True)

    plist_path = PLIST_DIR / f"{LABEL}.plist"

    # unload if already loaded
    subprocess.run(["launchctl", "unload", str(plist_path)], capture_output=True)

    plist_path.write_text(PLIST_CONTENT)
    print(f"Written: {plist_path}")

    subprocess.run(["launchctl", "load", str(plist_path)], check=True)
    print(f"Loaded: {LABEL}")
    print(f"\nWorker will start daily at 09:00.")
    print(f"Logs: {WORKER_DIR / '.state' / 'stdout.log'}")
    print(f"\nManual control:")
    print(f"  launchctl start {LABEL}    # run now")
    print(f"  launchctl stop  {LABEL}    # stop")
    print(f"  launchctl unload {plist_path}  # disable")


if __name__ == "__main__":
    main()
