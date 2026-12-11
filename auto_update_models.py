"""Continuously refresh OpenCode Kaggle model list while OpenCode is running.

Behavior:
- Every 30 seconds, probe Kaggle via the local bridge and rewrite
  ~/.config/opencode/opencode.json providers.kaggle.models.
- Runs until no OpenCode process is detected anymore.

This script is safe to run in the background.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time


OPEN_CODE_EXE_NAMES = {
    "OpenCode.exe",
    "opencode.exe",
    "opencode2.exe",
}


def is_open_code_running() -> bool:
    # Explicit override always wins, regardless of how detection behaves
    # (including when wmic runs fine but simply doesn't see OpenCode).
    if os.getenv("KAGGLE_MODEL_REFRESH_IGNORE_RUNNING") == "1":
        return True

    # Query processes via WMIC for compatibility.
    # If WMIC is unavailable, fall back to a conservative "not running".
    try:
        out = subprocess.check_output(
            ["cmd", "/c", "wmic process get Name"],
            stderr=subprocess.DEVNULL,
            text=True,
        )
        names = {line.strip().lower() for line in out.splitlines() if line.strip()}
        return any(n.lower() in names for n in OPEN_CODE_EXE_NAMES)
    except Exception:
        return False


def main() -> int:
    interval_s = int(os.getenv("KAGGLE_MODEL_REFRESH_EVERY", "30"))
    root = os.path.dirname(os.path.abspath(__file__))
    setup_agent = os.path.join(root, "setup_agent.py")

    def log(msg: str) -> None:
        print(msg, flush=True)

    # Only run while OpenCode is open.
    if not is_open_code_running():
        log(
            "OpenCode not detected (wmic may be blocked). "
            "You can force it with: "
            "set KAGGLE_MODEL_REFRESH_IGNORE_RUNNING=1"
        )
        return 0

    log(f"Auto-update loop started. interval={interval_s}s")
    while True:
        if not is_open_code_running():
            log("OpenCode closed; stopping auto-update.")
            return 0

        try:
            # Runs the live probe + writes opencode.json.
            # We keep output minimal; errors are printed.
            proc = subprocess.run(
                [sys.executable, setup_agent],
                cwd=root,
                capture_output=True,
                text=True,
            )
            if proc.returncode != 0:
                log("setup_agent failed:")
                if proc.stderr:
                    log(proc.stderr[-2000:])
            else:
                # print a tiny heartbeat
                log("updated models (OK)")
        except Exception as exc:
            log(f"auto-update error: {exc}")

        time.sleep(interval_s)


if __name__ == "__main__":
    raise SystemExit(main())

