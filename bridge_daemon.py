"""Keep the Kaggle bridge alive in the background and refresh OpenCode models.

This script is started automatically by a Windows scheduled task at logon
(``KaggleBridge``), so users never have to start the bridge manually before
opening OpenCode.

Behaviour:

* single instance -- a named Windows mutex prevents duplicates;
* ensures ``kaggle_bridge.py`` is running (and restarts it if it dies);
* refreshes ``~/.config/opencode/opencode.json`` every few hours;
* writes everything to ``logs/bridge-daemon.log`` next to this file.

Run it directly for debugging::

    python bridge_daemon.py --foreground --once
"""

from __future__ import annotations

import ctypes
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
HOST = os.getenv("KAGGLE_BRIDGE_HOST", "127.0.0.1")
PORT = int(os.getenv("KAGGLE_BRIDGE_PORT", "8766"))
BASE_URL = f"http://{HOST}:{PORT}"
CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0
MUTEX_NAME = "Local\\KaggleBridgeDaemon"
REFRESH_SECONDS = int(os.getenv("KAGGLE_MODEL_REFRESH_EVERY", str(6 * 60 * 60)))
HUNG_SECONDS = int(os.getenv("KAGGLE_BRIDGE_HUNG_SECONDS", "90"))
LOG_DIR = ROOT / "logs"
LOG_FILE = LOG_DIR / "bridge-daemon.log"
MAX_LOG_BYTES = 1_500_000


# ---------------------------------------------------------------------------
# logging
# ---------------------------------------------------------------------------

def _rotate_log() -> None:
    try:
        if LOG_FILE.exists() and LOG_FILE.stat().st_size > MAX_LOG_BYTES:
            backup = LOG_FILE.with_suffix(".log.1")
            if backup.exists():
                backup.unlink()
            LOG_FILE.replace(backup)
    except OSError:
        pass


def log(message: str) -> None:
    _rotate_log()
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {message}\n"
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        with LOG_FILE.open("a", encoding="utf-8") as handle:
            handle.write(line)
    except OSError:
        pass
    if os.getenv("KAGGLE_BRIDGE_DAEMON_CONSOLE") == "1":
        try:
            print(line, end="", flush=True)
        except Exception:
            pass


# ---------------------------------------------------------------------------
# single instance
# ---------------------------------------------------------------------------

def acquire_mutex():
    if os.name != "nt":
        return True
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateMutexW.restype = ctypes.c_void_p
        kernel32.CreateMutexW.argtypes = [
            ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p
        ]
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        handle = kernel32.CreateMutexW(None, False, MUTEX_NAME)
        if not handle:
            return False
        if ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS
            kernel32.CloseHandle(handle)
            return False
        return handle
    except Exception:
        return True


def release_mutex(handle) -> None:
    if os.name == "nt" and handle not in (None, True):
        try:
            ctypes.WinDLL("kernel32").CloseHandle(ctypes.c_void_p(handle))
        except Exception:
            pass


# ---------------------------------------------------------------------------
# bridge supervision
# ---------------------------------------------------------------------------

def bridge_healthy(timeout: float = 3.0) -> bool:
    # /health sits behind the bridge's auth guard, so send the same key the
    # bridge expects. Without it the check gets 401 and the daemon thinks the
    # bridge is hung, killing in-flight streams every HUNG_SECONDS.
    key = (os.getenv("KAGGLE_BRIDGE_KEY") or "local").strip()
    request = urllib.request.Request(
        f"{BASE_URL}/health",
        headers={"Authorization": f"Bearer {key}"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as resp:
            return 200 <= resp.status < 300
    except (urllib.error.URLError, OSError, ValueError):
        return False


def _bridge_log_handle():
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    return open(LOG_DIR / "bridge.log", "ab", buffering=0)


def spawn_bridge() -> subprocess.Popen | None:
    script = ROOT / "kaggle_bridge.py"
    if not script.exists():
        log(f"missing bridge script: {script}")
        return None
    creationflags = CREATE_NO_WINDOW
    # DETACHED_PROCESS would hide the child from the daemon's process tree;
    # keeping it attached lets us notice crashes and restart it.
    handle = None
    try:
        handle = _bridge_log_handle()
        proc = subprocess.Popen(
            [sys.executable, str(script), "--port", str(PORT)],
            cwd=str(ROOT),
            stdin=subprocess.DEVNULL,
            stdout=handle,
            stderr=subprocess.STDOUT,
            creationflags=creationflags,
        )
        log(f"started bridge (pid={proc.pid})")
        return proc
    except Exception as exc:
        log(f"could not start bridge: {exc}")
        return None
    finally:
        # The child inherited its own copy of the handle; close ours so a
        # restart does not leak a file handle per spawn.
        if handle is not None:
            try:
                handle.close()
            except OSError:
                pass


def wait_until_healthy(seconds: int = 60) -> bool:
    deadline = time.time() + seconds
    while time.time() < deadline:
        if bridge_healthy():
            return True
        time.sleep(1.0)
    return bridge_healthy()


# ---------------------------------------------------------------------------
# model refresh
# ---------------------------------------------------------------------------

def refresh_models() -> None:
    script = ROOT / "setup_agent.py"
    if not script.exists():
        return
    env = os.environ.copy()
    env["KAGGLE_BRIDGE_KEY"] = env.get("KAGGLE_BRIDGE_KEY", "local")
    env["KAGGLE_BRIDGE_URL"] = env.get("KAGGLE_BRIDGE_URL", f"{BASE_URL}/v1")
    env["KAGGLE_BRIDGE_PORT"] = str(PORT)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONPATH"] = str(ROOT) + (
        os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else ""
    )
    try:
        proc = subprocess.run(
            [sys.executable, str(script), "--timeout", "10", "--workers", "6"],
            cwd=str(ROOT),
            capture_output=True,
            timeout=300,
            env=env,
            creationflags=CREATE_NO_WINDOW,
        )
        tail = (proc.stdout or b"").decode("utf-8", "replace").strip()
        err = (proc.stderr or b"").decode("utf-8", "replace").strip()
        log(f"model refresh rc={proc.returncode} {tail or err}".strip())
    except Exception as exc:
        log(f"model refresh failed: {exc}")


# ---------------------------------------------------------------------------
# main loop
# ---------------------------------------------------------------------------

def run(once: bool = False) -> int:
    log("daemon starting")
    child: subprocess.Popen | None = None
    if not bridge_healthy():
        child = spawn_bridge()
    if wait_until_healthy(75):
        log("bridge is healthy")
    else:
        log("bridge is not healthy yet (will keep retrying)")

    refresh_models()
    last_refresh = time.time()

    if once:
        log("single run complete")
        if child is not None and child.poll() is None:
            try:
                child.terminate()
            except Exception:
                pass
        return 0

    unhealthy_since: float | None = None
    while True:
        try:
            if bridge_healthy():
                unhealthy_since = None
            else:
                if unhealthy_since is None:
                    unhealthy_since = time.time()
                # A bridge that is alive but has stopped answering is worse
                # than a crashed one: kill and respawn it after HUNG_SECONDS.
                stuck = (
                    child is not None
                    and child.poll() is None
                    and time.time() - unhealthy_since >= HUNG_SECONDS
                )
                if stuck:
                    log(f"bridge unresponsive for {HUNG_SECONDS}s; restarting (pid={child.pid})")
                    try:
                        child.terminate()
                        child.wait(timeout=10)
                    except Exception:
                        try:
                            child.kill()
                        except Exception:
                            pass
                    child = None
                    unhealthy_since = None

                if child is None or child.poll() is not None:
                    if child is not None:
                        log(f"bridge exited (code={child.returncode})")
                        child = None
                    child = spawn_bridge()

                if not wait_until_healthy(90):
                    log("bridge still not healthy; retrying")

            if time.time() - last_refresh >= REFRESH_SECONDS:
                refresh_models()
                last_refresh = time.time()
        except Exception as exc:  # keep the daemon alive no matter what
            log(f"daemon loop error: {exc}")
        time.sleep(20)


def main() -> int:
    once = "--once" in sys.argv
    handle = acquire_mutex()
    if handle is False:
        log("another daemon instance is already running; exiting")
        return 0
    try:
        return run(once=once)
    except KeyboardInterrupt:
        return 0
    finally:
        release_mutex(handle)


if __name__ == "__main__":
    raise SystemExit(main())
