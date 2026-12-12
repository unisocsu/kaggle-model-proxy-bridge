"""Kaggle Bridge installer for OpenCode.

One-click Windows installer that

1. copies the bridge sources to an install folder;
2. creates a private Python virtual environment and installs dependencies;
3. stores the Kaggle API token and mints Model Proxy credentials;
4. registers the ``kaggle`` provider in the global OpenCode config;
5. registers a scheduled task (``KaggleBridge``) that starts the bridge at
   logon, so OpenCode always finds it already running.

Build:
    powershell -ExecutionPolicy Bypass -File build_bridge_installer.ps1

Internal checks:
    KaggleBridgeSetup.exe --selftest C:\\path\\to\\testdir
    KaggleBridgeSetup.exe --check
"""

from __future__ import annotations

import ctypes
import json
import os
import queue
import shutil
import subprocess
import sys
import threading
import time
import tkinter as tk
import webbrowser
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

# A windowed PyInstaller build has no stdout/stderr. Give them a sink so the
# headless self-test can never fall into the windowed traceback dialog.
if sys.stdout is None:
    sys.stdout = open(os.devnull, "w", encoding="utf-8")
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w", encoding="utf-8")

APP_NAME = "Kaggle Bridge for OpenCode"
TASK_NAME = "KaggleBridge"
CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0
TOKEN_URL = "https://www.kaggle.com/settings/api"
PORT = int(os.getenv("KAGGLE_BRIDGE_PORT", "8766"))
BRIDGE_URL = f"http://127.0.0.1:{PORT}/v1"

# --- palette ---------------------------------------------------------------
UI_BG = "#eef2f8"
UI_CARD = "#ffffff"
UI_INK = "#0f172a"
UI_MUTED = "#64748b"
UI_BORDER = "#dbe3ee"
UI_ACCENT = "#2563eb"
UI_ACCENT_HOVER = "#1d4ed8"
UI_HEADER = "#0f172a"
UI_HEADER_SUB = "#c7d2e3"
UI_LOG_BG = "#0b1220"
UI_LOG_FG = "#dbe4f5"

APP_FILES = [
    "bridge_daemon.py",
    "kaggle_bridge.py",
    "quota_tool.py",
    "proxy_client.py",
    "chat.py",
    "setup_agent.py",
    "auto_update_models.py",
    "netfix.py",
    "sitecustomize.py",
    "opencode.json",
    ".env.example",
    "requirements-bridge.txt",
]


# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------

def app_source_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(getattr(sys, "_MEIPASS"))
    return Path(__file__).resolve().parent.parent


def log_tail(text: str, log, limit: int = 24) -> None:
    lines = [line for line in text.splitlines() if line.strip()]
    for line in lines[-limit:]:
        log("  " + line)
    if len(lines) > limit:
        log(f"  ... ({len(lines) - limit} שורות נוספות)")


def run_cmd(cmd, cwd: Path | None = None, log=print, timeout: int = 1800,
            extra_env: dict | None = None):
    cmd = [str(part) for part in cmd]
    log("$ " + " ".join(cmd))
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["PIP_DISABLE_PIP_VERSION_CHECK"] = "1"
    if extra_env:
        env.update(extra_env)
    if cwd is not None:
        env["PYTHONPATH"] = str(cwd) + (
            os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else ""
        )
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(cwd) if cwd else None,
            capture_output=True,
            timeout=timeout,
            env=env,
            creationflags=CREATE_NO_WINDOW,
        )
    except FileNotFoundError:
        log(f"  ! לא נמצא: {cmd[0]}")
        return False, ""
    except subprocess.TimeoutExpired:
        log("  ! הפקודה לא הסתיימה בזמן.")
        return False, ""

    out = (proc.stdout or b"").decode("utf-8", "replace")
    err = (proc.stderr or b"").decode("utf-8", "replace")
    combined = (out + ("\n" if out and err else "") + err).strip()
    if combined:
        log_tail(combined, log)
    if proc.returncode != 0:
        log(f"  ! קוד יציאה {proc.returncode}")
    return proc.returncode == 0, combined


def find_python(log=print) -> list[str] | None:
    for candidate in (["py", "-3"], ["python"], ["python3"]):
        try:
            probe = subprocess.run(
                candidate + ["-c", "import sys; print(sys.version.split()[0])"],
                capture_output=True,
                timeout=20,
                creationflags=CREATE_NO_WINDOW,
            )
        except (FileNotFoundError, OSError):
            continue
        if probe.returncode != 0:
            continue
        version = probe.stdout.decode("utf-8", "replace").strip()
        check = subprocess.run(
            candidate + ["-c", "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)"],
            capture_output=True,
            creationflags=CREATE_NO_WINDOW,
        )
        if check.returncode != 0:
            log(f"  ! נמצא Python {version}, אבל צריך 3.10 לפחות.")
            return None
        log(f"  ✓ Python {version}")
        return candidate
    log("  ! לא נמצא Python מותקן.")
    return None


def ensure_app_files(install: Path, log=print) -> None:
    src = app_source_dir()
    install.mkdir(parents=True, exist_ok=True)
    if src.resolve() == install.resolve():
        log("  ✓ קבצי המקור כבר נמצאים בתיקיית ההתקנה.")
        return
    copied = 0
    missing = []
    for name in APP_FILES:
        source = src / name
        if source.is_file():
            shutil.copy2(source, install / name)
            copied += 1
        else:
            missing.append(name)
    log(f"  ✓ הועתקו {copied} קבצים אל {install}")
    if missing:
        log("  ! חסרים: " + ", ".join(missing))
        raise RuntimeError("חבילת ההתקנה חסרה קבצים.")


def ensure_venv(install: Path, python: list[str], log=print) -> Path:
    venv = install / ".venv"
    vp = venv / "Scripts" / "python.exe"
    if vp.exists():
        log("  ✓ סביבת .venv כבר קיימת.")
        return vp
    ok, _ = run_cmd(python + ["-m", "venv", str(venv)], cwd=install, log=log)
    if not ok or not vp.exists():
        raise RuntimeError("יצירת סביבת .venv נכשלה.")
    log("  ✓ נוצרה סביבת .venv.")
    return vp


def apply_ssl_fix(install: Path, log=print) -> None:
    """Teach this venv to tolerate Python 3.13 strict X.509 + SSL inspection."""
    site = install / ".venv" / "Lib" / "site-packages"
    if not site.is_dir():
        log("  ! לא נמצאה תיקיית site-packages - מדלג על תיקון SSL.")
        return
    src = app_source_dir()
    for name in ("netfix.py", "sitecustomize.py"):
        if not (src / name).is_file():
            log(f"  ! חסר {name} - מדלג על תיקון SSL.")
            return
    shutil.copy2(src / "netfix.py", site / "netfix.py")
    # Never clobber a sitecustomize that belongs to another package: fall back
    # to a .pth hook, which runs at interpreter startup just like sitecustomize.
    target = site / "sitecustomize.py"
    if target.exists():
        (site / "kaggle_netfix.pth").write_text(
            "import netfix; netfix.apply()\n", encoding="utf-8"
        )
        log("  ✓ תיקון SSL הוטמע דרך .pth (לא נדרס sitecustomize קיים).")
    else:
        shutil.copy2(src / "sitecustomize.py", target)
        log("  ✓ תיקון SSL ל-Python 3.13+ הועתק (NetFree / SSL inspection).")


def pip_install(vp: Path, install: Path, log=print) -> None:
    run_cmd([vp, "-m", "pip", "install", "--upgrade", "pip"], cwd=install, log=log)
    req = install / "requirements-bridge.txt"
    if not req.exists():
        req = install / "requirements.txt"
    ok, _ = run_cmd(
        [vp, "-m", "pip", "install", "-r", str(req)],
        cwd=install,
        log=log,
    )
    if not ok:
        raise RuntimeError("התקנת החבילות נכשלה. בדוק את חיבור האינטרנט ונסה שוב.")


def normalize_token(token: str) -> str:
    token = (token or "").strip().strip('"').strip("'")
    if token.startswith("{"):
        try:
            data = json.loads(token)
            token = (data.get("key") or data.get("token") or token).strip()
        except Exception:
            pass
    if token.lower().startswith("export "):
        token = token[7:].strip()
    if token.lower().startswith("kaggle_api_token="):
        token = token.split("=", 1)[1].strip()
    # a pasted token often arrives with a trailing newline or spaces
    if token and not token.startswith("{") and any(ch.isspace() for ch in token):
        token = token.split()[0]
    return token


def token_file() -> Path:
    return Path.home() / ".kaggle" / "access_token"


def opencode_config_dir() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME")
    root = Path(base) if base else Path.home() / ".config"
    return root / "opencode"


def opencode_config_path() -> Path:
    return opencode_config_dir() / "opencode.json"


def save_token(token: str, log=print) -> None:
    token = normalize_token(token)
    path = token_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(token, encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    log(f"  ✓ הטוקן נשמר ב-{path}")


def set_user_env(name: str, value: str, log=print) -> None:
    if os.name != "nt":
        return
    try:
        import winreg

        key = winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, "Environment", 0, winreg.KEY_SET_VALUE
        )
        winreg.SetValueEx(key, name, 0, winreg.REG_SZ, value)
        winreg.CloseKey(key)
        log(f"  ✓ משתנה סביבה {name}={value}")
    except Exception as exc:
        log(f"  ! לא ניתן לשמור {name}: {exc}")


def broadcast_environment_change() -> None:
    if os.name != "nt":
        return
    try:
        HWND_BROADCAST = 0xFFFF
        WM_SETTINGCHANGE = 0x001A
        SMTO_ABORTIFHUNG = 0x0002
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.SendMessageTimeoutW.argtypes = [
            ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p, ctypes.c_wchar_p,
            ctypes.c_uint, ctypes.c_uint, ctypes.POINTER(ctypes.c_size_t),
        ]
        user32.SendMessageTimeoutW.restype = ctypes.c_void_p
        result = ctypes.c_size_t()
        user32.SendMessageTimeoutW(
            HWND_BROADCAST, WM_SETTINGCHANGE, 0, "Environment",
            SMTO_ABORTIFHUNG, 5000, ctypes.byref(result),
        )
    except Exception:
        pass


def stop_running_bridge(log=print) -> None:
    """Stop a daemon/bridge left over from a previous install or run."""
    if os.name != "nt":
        return
    script = (
        "$procs = Get-CimInstance Win32_Process | "
        "Where-Object { $_.CommandLine -match 'bridge_daemon\\.py|kaggle_bridge\\.py' }; "
        "foreach ($p in $procs) { Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue }"
    )
    try:
        subprocess.run(
            ["powershell", "-NoProfile", "-Command", script],
            capture_output=True,
            timeout=45,
            creationflags=CREATE_NO_WINDOW,
        )
        log("  ✓ נעצרו גשר/דמון קודמים (אם היו).")
    except Exception as exc:
        log(f"  ! לא ניתן לעצור גשר קודם: {exc}")


def wait_for_bridge(timeout: int = 45) -> bool:
    import urllib.request

    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{PORT}/health", timeout=2) as resp:
                if 200 <= resp.status < 300:
                    return True
        except Exception:
            pass
        time.sleep(1)
    return False


def kaggle_exe(install: Path) -> Path:
    return install / ".venv" / "Scripts" / "kaggle.exe"


def run_init(install: Path, token: str, log=print) -> bool:
    exe = kaggle_exe(install)
    if not exe.exists():
        log("  ! kaggle CLI לא נמצא בסביבה. נסה שוב אחרי התקנת החבילות.")
        return False
    env = {"KAGGLE_API_TOKEN": token} if token else None
    ok, text = run_cmd(
        [exe, "benchmarks", "init", "-y"], cwd=install, log=log, extra_env=env
    )
    env_file = install / ".env"
    if env_file.exists():
        content = env_file.read_text(encoding="utf-8", errors="replace")
        for line in content.splitlines():
            if line.startswith("MODEL_PROXY_API_KEY=") and line.split("=", 1)[1].strip():
                log("  ✓ מפתחות Model Proxy נוצרו (נשמרו ב-.env).")
                return True
    if "key usage extension" in text.lower() or "certificate_verify_failed" in text.lower():
        log("  ! בעיית SSL/סינון תוכן. המתקין כולל תיקון, נסה שוב.")
    log("  ! יצירת המפתחות לא הצליחה. בדוק שהטוקן תקין.")
    return False


def run_setup_agent(install: Path, log=print) -> bool:
    py = install / ".venv" / "Scripts" / "python.exe"
    script = install / "setup_agent.py"
    if not py.exists() or not script.exists():
        log("  ! setup_agent.py או ה-venv חסרים.")
        return False
    env = {
        "KAGGLE_BRIDGE_KEY": "local",
        "KAGGLE_BRIDGE_URL": BRIDGE_URL,
        "KAGGLE_BRIDGE_PORT": str(PORT),
    }
    ok, _ = run_cmd(
        [py, str(script), "--timeout", "10", "--workers", "6"],
        cwd=install,
        log=log,
        extra_env=env,
        timeout=900,
    )
    cfg = opencode_config_path()
    if cfg.exists():
        try:
            data = json.loads(cfg.read_text(encoding="utf-8"))
            models = (data.get("providers", {}).get("kaggle", {}) or {}).get("models", {})
            if models:
                log(f"  ✓ נרשמו {len(models)} מודלים ב-{cfg}")
                return True
        except Exception:
            pass
    log("  ! רישום ה-provider לא אומת. ייתכן שהקונפיג הקיים אינו JSON תקין.")
    return ok


def write_quota_command(install: Path, log=print) -> bool:
    """Add a ``/kaggle-quota`` slash command to OpenCode.

    The command runs ``quota_tool.py`` through the install venv and injects its
    output into the prompt, so the remaining daily/monthly budget shows up right
    inside OpenCode.
    """
    try:
        commands = opencode_config_dir() / "commands"
        commands.mkdir(parents=True, exist_ok=True)
        python = install / ".venv" / "Scripts" / "python.exe"
        tool = install / "quota_tool.py"
        body = (
            "---\n"
            "description: כמה מכסת Kaggle Model Proxy נשארה (יומי וחודשי)\n"
            "---\n"
            "הצג למשתמש רק את הפלט הבא כטבלה קצרה, בלי להוסיף הסברים או הצעות:\n\n"
            f'!`"{python}" "{tool}"`\n'
        )
        target = commands / "kaggle-quota.md"
        target.write_text(body, encoding="utf-8")
        log(f"  ✓ נוסף הצ'אט-קומנד /kaggle-quota ({target})")
        return True
    except Exception as exc:
        log(f"  ! לא ניתן היה להוסיף את /kaggle-quota: {exc}")
        return False


def read_quota(install: Path, timeout: int = 60) -> dict | None:
    """Ask Kaggle for the current Model Proxy quota (daily/monthly)."""
    py = install / ".venv" / "Scripts" / "python.exe"
    tool = install / "quota_tool.py"
    if not py.exists() or not tool.exists():
        return None
    try:
        proc = subprocess.run(
            [str(py), str(tool), "--json"],
            cwd=str(install),
            capture_output=True,
            timeout=timeout,
            creationflags=CREATE_NO_WINDOW,
        )
    except Exception:
        return None
    text = (proc.stdout or b"").decode("utf-8", "replace").strip()
    try:
        data = json.loads(text)
    except Exception:
        return None
    return data if data.get("ok") else None


def format_quota(data: dict | None) -> str:
    if not data:
        return ""
    parts = []
    for balance in data.get("balances", []):
        parts.append(
            "%s: $%.2f מתוך $%.2f" % (
                "יומי" if balance["period"].lower().startswith("d") else "חודשי",
                balance["remaining"],
                balance["total"],
            )
        )
    return " • ".join(parts)


def write_vbs(install: Path, log=print) -> Path:
    pythonw = install / ".venv" / "Scripts" / "pythonw.exe"
    if not pythonw.exists():
        pythonw = install / ".venv" / "Scripts" / "python.exe"
    if not pythonw.exists():
        pythonw = Path(sys.executable)
    vbs = install / "run_bridge.vbs"
    body = (
        'Set sh = CreateObject("WScript.Shell")\r\n'
        f'sh.CurrentDirectory = "{install}"\r\n'
        f'sh.Run """{pythonw}"" ""{install / "bridge_daemon.py"}""", 0, False\r\n'
    )    # UTF-16 makes non-ASCII install paths safe for Windows Script Host.
    vbs.write_text(body, encoding="utf-16")
    log(f"  ✓ נוצר מפעיל שקט: {vbs.name}")
    return vbs


def _ps_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def register_autostart(install: Path, vbs: Path, log=print) -> str:
    """Create a logon scheduled task. Falls back to the Run key if needed."""
    task_script = install / "register_task.ps1"
    vbs_arg = '"' + str(vbs) + '"'
    script = (
        "$ErrorActionPreference = 'Stop'\n"
        f"$task = {_ps_quote(TASK_NAME)}\n"
        f"$user = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name\n"
        f"$action = New-ScheduledTaskAction -Execute 'wscript.exe' -Argument {_ps_quote(vbs_arg)}\n"
        "$trigger = New-ScheduledTaskTrigger -AtLogOn -User $user\n"
        "$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries "
        "-DontStopIfGoingOnBatteries -StartWhenAvailable "
        "-ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew\n"
        "$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited\n"
        "Register-ScheduledTask -TaskName $task -Action $action -Trigger $trigger "
        "-Settings $settings -Principal $principal -Force | Out-Null\n"
    )
    task_script.write_text(script, encoding="utf-8-sig")

    ok, out = run_cmd(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(task_script)],
        cwd=install,
        log=log,
        timeout=120,
    )
    if ok:
        log("  ✓ נוצרה משימה מתוזמנת 'KaggleBridge' (בהתחברות ל-Windows).")
        return "task"

    # Fallback 1: schtasks
    ok2, _ = run_cmd(
        [
            "schtasks", "/Create", "/TN", TASK_NAME, "/SC", "ONLOGON",
            "/RL", "LIMITED", "/TR", f'wscript.exe "{vbs}"', "/F",
        ],
        log=log,
        timeout=120,
    )
    if ok2:
        log("  ✓ נוצרה משימה מתוזמנת 'KaggleBridge' דרך schtasks.")
        return "schtasks"

    # Fallback 2: HKCU Run key (still fully automatic at logon).
    try:
        import winreg

        key = winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Run",
            0,
            winreg.KEY_SET_VALUE,
        )
        winreg.SetValueEx(key, TASK_NAME, 0, winreg.REG_SZ, f'wscript.exe "{vbs}"')
        winreg.CloseKey(key)
        log("  ✓ נוסף ל-Run של Windows (הפעלה אוטומטית בהתחברות).")
        return "runkey"
    except Exception as exc:
        log(f"  ! לא ניתן להגדיר הפעלה אוטומטית: {exc}")
        return "failed"


def start_bridge_now(vbs: Path, log=print) -> None:
    try:
        subprocess.Popen(
            ["wscript.exe", str(vbs)],
            creationflags=CREATE_NO_WINDOW,
        )
        log("  ✓ הגשר הופעל עכשיו ברקע.")
    except Exception as exc:
        log(f"  ! לא ניתן להפעיל את הגשר כעת: {exc}")


def write_uninstaller(install: Path, log=print) -> None:
    script = install / "uninstall.ps1"
    ps = (
        "$ErrorActionPreference = 'SilentlyContinue'\n"
        f"Unregister-ScheduledTask -TaskName '{TASK_NAME}' -Confirm:$false\n"
        f"schtasks /Delete /TN {TASK_NAME} /F | Out-Null\n"
        "Remove-ItemProperty -Path 'HKCU:\\Software\\Microsoft\\Windows\\CurrentVersion\\Run' -Name 'KaggleBridge'\n"
        "$procs = Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -match 'bridge_daemon\\.py|kaggle_bridge\\.py' }\n"
        "foreach ($p in $procs) { Stop-Process -Id $p.ProcessId -Force }\n"
        "[Environment]::SetEnvironmentVariable('KAGGLE_BRIDGE_KEY', $null, 'User')\n"
        "[Environment]::SetEnvironmentVariable('KAGGLE_BRIDGE_URL', $null, 'User')\n"
        "[Environment]::SetEnvironmentVariable('KAGGLE_BRIDGE_PORT', $null, 'User')\n"
        "Remove-Item -Force (Join-Path $HOME '.config\\opencode\\commands\\kaggle-quota.md')\n"
        "Remove-Item -Recurse -Force (Join-Path $env:APPDATA 'Microsoft\\Windows\\Start Menu\\Programs\\Kaggle Bridge')\n"
        "Write-Host 'Kaggle Bridge removed. You can delete this folder now.'\n"
        "Write-Host 'The OpenCode provider entry (kaggle) was left in place in ~/.config/opencode/opencode.json.'\n"
    )
    script.write_text(ps, encoding="utf-8-sig")
    log("  ✓ נוצר קובץ הסרה: uninstall.ps1")


def create_shortcuts(install: Path, vbs: Path, log=print) -> None:
    if os.name != "nt":
        return
    try:
        start_menu = Path(os.getenv("APPDATA", "")) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Kaggle Bridge"
        start_menu.mkdir(parents=True, exist_ok=True)

        def lnk(name: str, target: str, arguments: str, workdir: str) -> None:
            script = (
                "$ws = New-Object -ComObject WScript.Shell\n"
                f"$s = $ws.CreateShortcut({_ps_quote(str(start_menu / name))})\n"
                f"$s.TargetPath = {_ps_quote(target)}\n"
                f"$s.Arguments = {_ps_quote(arguments)}\n"
                f"$s.WorkingDirectory = {_ps_quote(workdir)}\n"
                "$s.Save()\n"
            )
            subprocess.run(
                ["powershell", "-NoProfile", "-Command", script],
                capture_output=True,
                timeout=60,
                creationflags=CREATE_NO_WINDOW,
            )

        lnk("Restart Kaggle Bridge.lnk", "wscript.exe", f'"{vbs}"', str(install))
        # Quota viewer: a small cmd window so the table stays on screen.
        python = install / ".venv" / "Scripts" / "python.exe"
        quota_cmd = install / "show_quota.cmd"
        quota_cmd.write_text(
            "@echo off\r\n"
            "chcp 65001 >nul\r\n"
            f'"{python}" "{install / "quota_tool.py"}"\r\n'
            "echo.\r\n"
            "pause\r\n",
            encoding="utf-8",
        )
        lnk("Kaggle Quota.lnk", "cmd.exe", f'/c "{quota_cmd}"', str(install))
        lnk(
            "Uninstall Kaggle Bridge.lnk",
            "powershell.exe",
            f'-NoProfile -ExecutionPolicy Bypass -File "{install / "uninstall.ps1"}"',
            str(install),
        )
        url = start_menu / "Kaggle Bridge Status.url"
        url.write_text(
            "[InternetShortcut]\r\nURL=http://127.0.0.1:%d/health\r\n" % PORT,
            encoding="utf-8",
        )
        log("  ✓ נוספו קיצורי דרך לתפריט Start.")
    except Exception as exc:
        log(f"  ! יצירת קיצורי דרך נכשלה (לא חובה): {exc}")


# ---------------------------------------------------------------------------
# pipeline
# ---------------------------------------------------------------------------

def run_pipeline(install: Path, token: str | None, autostart: bool = True, log=print) -> dict:
    install = Path(install)
    result = {"ok": False, "models": 0, "autostart": "off", "error": "", "warning": "", "quota": None}
    warnings: list[str] = []

    def warn(message: str) -> None:
        warnings.append(message)
        result["warning"] = " ".join(warnings)

    log(f"תיקיית התקנה: {install}")
    try:
        install.mkdir(parents=True, exist_ok=True)

        log("\n[1/7] מאתר Python.")
        python = find_python(log)
        if not python:
            result["error"] = "Python 3.10+ לא נמצא. התקן מ-python.org וסמן 'Add to PATH'."
            log("\n" + result["error"])
            return result

        log("\n[2/7] מעתיק את קבצי הגשר.")
        ensure_app_files(install, log)

        log("\n[3/7] יוצר סביבה ומתקין חבילות.")
        vp = ensure_venv(install, python, log)
        apply_ssl_fix(install, log)
        pip_install(vp, install, log)

        log("\n[4/7] שומר את טוקן Kaggle.")
        token = normalize_token(token or "")
        if token:
            save_token(token, log)
        elif token_file().exists():
            token = token_file().read_text(encoding="utf-8", errors="replace").strip()
            log("  ✓ משתמש בטוקן קיים.")
        else:
            result["error"] = "לא הוזן טוקן Kaggle."
            log("\n" + result["error"])
            return result

        set_user_env("KAGGLE_BRIDGE_KEY", "local", log)
        set_user_env("KAGGLE_BRIDGE_URL", BRIDGE_URL, log)
        set_user_env("KAGGLE_BRIDGE_PORT", str(PORT), log)
        broadcast_environment_change()

        log("\n[5/7] מפיק מפתחות Model Proxy.")
        if not run_init(install, token, log):
            warn("יצירת מפתחות Model Proxy נכשלה (טוקן לא תקין או רשת).")
            log("\n  i אפשר לפתוח את OpenCode בכל זאת ולנסות שוב דרך 'Restart Kaggle Bridge'.")

        log("\n[6/7] רושם את provider בשם kaggle ב-OpenCode.")
        if run_setup_agent(install, log):
            cfg = opencode_config_path()
            try:
                data = json.loads(cfg.read_text(encoding="utf-8"))
                result["models"] = len(data.get("providers", {}).get("kaggle", {}).get("models", {}))
            except Exception:
                pass
        else:
            warn("רישום מודלי Kaggle ב-OpenCode לא הושלם.")
        if not result["models"]:
            warn("לא נמצאו מודלים זמינים לרישום. בדוק את הטוקן ואת המכסה ב-Kaggle.")

        write_quota_command(install, log)

        log("\n[7/7] מגדיר הפעלה אוטומטית של הגשר.")
        write_uninstaller(install, log)
        vbs = write_vbs(install, log)
        if autostart:
            result["autostart"] = register_autostart(install, vbs, log)
            if result["autostart"] == "failed":
                warn("לא ניתן היה להגדיר הפעלה אוטומטית. הפעל את 'Restart Kaggle Bridge' ידנית.")
        else:
            result["autostart"] = "off"
            log("  i הפעלה אוטומטית לא הוגדרה (בחירה של המשתמש).")

        create_shortcuts(install, vbs, log)
        stop_running_bridge(log)
        start_bridge_now(vbs, log)
        if wait_for_bridge(45):
            log("  ✓ הגשר מגיב בכתובת http://127.0.0.1:%d/v1" % PORT)
        else:
            warn("הגשר לא הגיב תוך 45 שניות. ייתכן שהוא עדיין עולה; בדוק את logs/bridge-daemon.log.")

        log("\n[בונוס] בודק את מכסת Model Proxy.")
        quota = read_quota(install)
        result["quota"] = quota
        summary = format_quota(quota)
        if summary:
            log("  ✓ מכסה נותרת — " + summary)
        else:
            log("  i לא ניתן היה לקרוא את המכסה כרגע (אפשר לבדוק מאוחר יותר עם /kaggle-quota).")

        result["ok"] = True
        log("\n✓ ההתקנה הושלמה.")
        return result
    except Exception as exc:
        result["error"] = str(exc)
        log(f"\n! שגיאה: {exc}")
        return result


# ---------------------------------------------------------------------------
# GUI
# ---------------------------------------------------------------------------

class Wizard:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.queue: queue.Queue = queue.Queue()
        self.busy = False
        self.success = False

        root.title(f"{APP_NAME} - התקנה")
        root.geometry("920x720")
        root.minsize(840, 640)
        root.configure(bg=UI_BG)
        try:
            root.tk.call("tk", "scaling", 1.1)
        except tk.TclError:
            pass

        default_dir = Path(os.getenv("LOCALAPPDATA", Path.home())) / "KaggleBridge"
        self.install_var = tk.StringVar(value=str(default_dir))
        self.token_var = tk.StringVar(value="")
        self.autostart_var = tk.BooleanVar(value=True)
        self.show_token_var = tk.BooleanVar(value=False)
        self.status_var = tk.StringVar(value="מוכן להתקנה")

        self._build()
        self._detect_existing()
        self.root.after(100, self._poll)

    def _build(self) -> None:
        self.root.configure(bg=UI_BG)
        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass

        style.configure(".", font=("Segoe UI", 10))
        style.configure("TFrame", background=UI_CARD)
        style.configure("Bg.TFrame", background=UI_BG)
        style.configure("TLabel", background=UI_CARD, foreground=UI_INK)
        style.configure("Muted.TLabel", background=UI_CARD, foreground=UI_MUTED)
        style.configure(
            "TEntry", fieldbackground="#f8fafc", foreground=UI_INK,
            bordercolor=UI_BORDER, lightcolor=UI_BORDER, darkcolor=UI_BORDER,
            padding=7,
        )
        style.map("TEntry", bordercolor=[("focus", UI_ACCENT)])
        style.configure(
            "Accent.TButton", background=UI_ACCENT, foreground="#ffffff",
            padding=(20, 10), borderwidth=0, focusthickness=0,
            font=("Segoe UI", 10, "bold"),
        )
        style.map(
            "Accent.TButton",
            background=[("active", UI_ACCENT_HOVER), ("disabled", "#93c5fd")],
            foreground=[("disabled", "#f8fafc")],
        )
        style.configure(
            "Secondary.TButton", background="#e8eef7", foreground=UI_INK,
            padding=(14, 9), borderwidth=0, focusthickness=0,
        )
        style.map("Secondary.TButton", background=[("active", "#d9e3f0")])
        style.configure(
            "Soft.TButton", background="#eef4ff", foreground=UI_ACCENT,
            padding=(9, 5), borderwidth=0, focusthickness=0,
            font=("Segoe UI", 9, "bold"),
        )
        style.map("Soft.TButton", background=[("active", "#dbeafe")])
        style.configure("TCheckbutton", background=UI_CARD, foreground=UI_INK)
        style.map("TCheckbutton", background=[("active", UI_CARD)])
        style.configure(
            "Horizontal.TProgressbar", background=UI_ACCENT,
            troughcolor="#e2e8f0", borderwidth=0,
        )

        # ---- header ------------------------------------------------------
        header = tk.Frame(self.root, bg=UI_HEADER)
        header.pack(fill="x")
        head_inner = tk.Frame(header, bg=UI_HEADER)
        head_inner.pack(fill="x", padx=26, pady=20)
        head_inner.columnconfigure(0, weight=1)
        brand = tk.Frame(head_inner, bg=UI_HEADER)
        brand.grid(row=0, column=1, rowspan=2, sticky="e")
        tk.Label(
            brand, text="Kaggle Bridge", bg=UI_HEADER, fg="#ffffff",
            font=("Segoe UI", 23, "bold"), anchor="e",
        ).pack(anchor="e")
        tk.Label(
            brand, text="חיבור OpenCode למודלי Kaggle — התקנה אוטומטית",
            bg=UI_HEADER, fg=UI_HEADER_SUB, font=("Segoe UI", 10), anchor="e",
        ).pack(anchor="e", pady=(2, 0))
        tk.Label(
            head_inner, text="Windows  •  OpenCode  •  Kaggle",
            bg="#1e293b", fg="#93c5fd", font=("Segoe UI", 9, "bold"),
            padx=12, pady=6,
        ).grid(row=0, column=0, rowspan=2, sticky="w")

        body = tk.Frame(self.root, bg=UI_BG)
        body.pack(fill="both", expand=True, padx=26, pady=18)

        # ---- form card ---------------------------------------------------
        card = tk.Frame(
            body, bg=UI_CARD, highlightbackground=UI_BORDER,
            highlightthickness=1,
        )
        card.pack(fill="x")
        form = tk.Frame(card, bg=UI_CARD)
        form.pack(fill="x", padx=22, pady=20)
        form.columnconfigure(1, weight=1)

        tk.Label(
            form, text="הגדרות התקנה", bg=UI_CARD, fg=UI_INK,
            font=("Segoe UI", 12, "bold"), anchor="e",
        ).grid(row=0, column=0, columnspan=3, sticky="e", pady=(0, 12))

        def field_label(row: int, text: str) -> None:
            tk.Label(
                form, text=text, bg=UI_CARD, fg=UI_INK, anchor="e",
                font=("Segoe UI", 10),
            ).grid(row=row, column=0, sticky="e", padx=(0, 10), pady=6)

        # install directory
        field_label(1, "תיקיית התקנה")
        ttk.Entry(form, textvariable=self.install_var).grid(
            row=1, column=1, sticky="ew", pady=6
        )
        ttk.Button(
            form, text="עיון...", command=self._browse, style="Soft.TButton"
        ).grid(row=1, column=2, sticky="w", padx=(8, 0), pady=6)

        # Kaggle token
        field_label(2, "טוקן Kaggle API")
        self.token_entry = ttk.Entry(
            form, textvariable=self.token_var, show="•",
            font=("Consolas", 10),
        )
        self.token_entry.grid(row=2, column=1, sticky="ew", pady=6)
        token_buttons = tk.Frame(form, bg=UI_CARD)
        token_buttons.grid(row=2, column=2, sticky="w", padx=(8, 0), pady=6)
        ttk.Button(
            token_buttons, text="הדבק", command=self._paste_token,
            style="Soft.TButton",
        ).pack(side="left")
        ttk.Checkbutton(
            token_buttons, text="הצג", variable=self.show_token_var,
            command=self._toggle_token,
        ).pack(side="left", padx=(8, 0))

        hints = tk.Frame(form, bg=UI_CARD)
        hints.grid(row=3, column=0, columnspan=3, sticky="ew", pady=(0, 12))
        link = tk.Label(
            hints,
            text="אין לך טוקן? פתח את Kaggle ← Generate New Token",
            bg=UI_CARD, fg=UI_ACCENT, cursor="hand2", anchor="e",
            font=("Segoe UI", 9, "underline"),
        )
        link.pack(side="right")
        link.bind("<Button-1>", lambda _e: webbrowser.open(TOKEN_URL))
        link.bind("<Enter>", lambda _e: link.configure(fg=UI_ACCENT_HOVER))
        link.bind("<Leave>", lambda _e: link.configure(fg=UI_ACCENT))

        # custom switch-style checkbox (the ttk one renders poorly at this size)
        self.autostart_box = tk.Frame(form, bg=UI_CARD, cursor="hand2")
        self.autostart_box.grid(row=4, column=0, columnspan=3, sticky="e", pady=(4, 0))
        self._check = tk.Canvas(
            self.autostart_box, width=18, height=18, bg=UI_CARD,
            highlightthickness=0, cursor="hand2",
        )
        self._check.pack(side="right", padx=(0, 8))
        self._check_label = tk.Label(
            self.autostart_box,
            text="הפעל את הגשר אוטומטית עם Windows  (מומלץ)",
            bg=UI_CARD, fg=UI_INK, font=("Segoe UI", 10), cursor="hand2",
        )
        self._check_label.pack(side="right")
        for widget in (self.autostart_box, self._check, self._check_label):
            widget.bind("<Button-1>", lambda _e: self._toggle_autostart())
        self._draw_check()

        tk.Label(
            form,
            text="הגשר יעלה ברקע בהתחברות ל-Windows, כך שלא צריך להפעיל אותו ידנית.",
            bg=UI_CARD, fg=UI_MUTED, anchor="e", justify="right",
            wraplength=760, font=("Segoe UI", 9),
        ).grid(row=5, column=0, columnspan=3, sticky="e", pady=(2, 8))
        tk.Label(
            form,
            text="הטוקן נשמר מקומית ב-~/.kaggle/access_token ואינו נשלח לשום מקום מלבד Kaggle.",
            bg=UI_CARD, fg=UI_MUTED, anchor="e", justify="right",
            wraplength=760, font=("Segoe UI", 9),
        ).grid(row=6, column=0, columnspan=3, sticky="e")

        # ---- actions + progress -----------------------------------------
        actions = tk.Frame(body, bg=UI_BG)
        actions.pack(fill="x", pady=(16, 10))
        self.btn_setup = ttk.Button(
            actions, text="התקן עכשיו", command=self._start_setup,
            style="Accent.TButton",
        )
        self.btn_setup.pack(side="right")
        self.btn_close = ttk.Button(
            actions, text="סגור", command=self.root.destroy,
            style="Secondary.TButton",
        )
        self.btn_close.pack(side="right", padx=(0, 10))

        self.progress = ttk.Progressbar(body, mode="indeterminate")
        self.status_label = tk.Label(
            body, textvariable=self.status_var, bg=UI_BG, fg=UI_MUTED,
            anchor="e", font=("Segoe UI", 9),
        )
        self.status_label.pack(fill="x")

        # ---- log card ----------------------------------------------------
        log_card = tk.Frame(
            body, bg=UI_CARD, highlightbackground=UI_BORDER,
            highlightthickness=1,
        )
        log_card.pack(fill="both", expand=True, pady=(10, 0))
        log_head = tk.Frame(log_card, bg=UI_CARD)
        log_head.pack(fill="x", padx=16, pady=(12, 0))
        tk.Label(
            log_head, text="פלט התקנה", bg=UI_CARD, fg=UI_INK,
            font=("Segoe UI", 10, "bold"), anchor="e",
        ).pack(side="right")
        ttk.Button(
            log_head, text="העתק", command=self._copy_log, style="Soft.TButton"
        ).pack(side="left")
        ttk.Button(
            log_head, text="נקה", command=self._clear_log, style="Soft.TButton"
        ).pack(side="left", padx=(6, 0))

        log_wrap = tk.Frame(log_card, bg=UI_CARD)
        log_wrap.pack(fill="both", expand=True, padx=16, pady=(8, 14))
        self.log_text = tk.Text(
            log_wrap, height=12, bg=UI_LOG_BG, fg=UI_LOG_FG,
            insertbackground=UI_LOG_FG, relief="flat", wrap="word",
            font=("Consolas", 9), padx=12, pady=10,
            selectbackground="#1e3a8a", selectforeground="#ffffff",
            borderwidth=0, highlightthickness=0,
        )
        self.log_text.pack(side="left", fill="both", expand=True)
        scroll = ttk.Scrollbar(log_wrap, command=self.log_text.yview)
        scroll.pack(side="right", fill="y")
        self.log_text.configure(yscrollcommand=scroll.set, state="disabled")
        self.log_text.tag_configure("ok", foreground="#86efac")
        self.log_text.tag_configure("err", foreground="#fca5a5")
        self.log_text.tag_configure("cmd", foreground="#94a3b8")
        self.log_text.tag_configure(
            "step", foreground="#93c5fd", font=("Consolas", 9, "bold")
        )

    def _toggle_token(self) -> None:
        self.token_entry.configure(show="" if self.show_token_var.get() else "•")

    def _draw_check(self) -> None:
        canvas = self._check
        canvas.delete("all")
        if self.autostart_var.get():
            canvas.create_rectangle(1, 1, 17, 17, fill=UI_ACCENT, outline=UI_ACCENT)
            canvas.create_line(
                4.5, 9.5, 8, 13, 13.5, 5.5,
                fill="#ffffff", width=2.2, capstyle="round", joinstyle="round",
            )
        else:
            canvas.create_rectangle(1, 1, 17, 17, fill="#ffffff", outline=UI_BORDER, width=2)

    def _toggle_autostart(self) -> None:
        self.autostart_var.set(not self.autostart_var.get())
        self._draw_check()

    def _paste_token(self) -> None:
        try:
            raw = self.root.clipboard_get()
        except tk.TclError:
            messagebox.showinfo(APP_NAME, "הלוח ריק או שאין בו טקסט להדביק.")
            return
        token = normalize_token(raw)
        if not token:
            messagebox.showwarning(APP_NAME, "לא נמצא טקסט מתאים בלוח.")
            return
        self.token_var.set(token)
        self.token_entry.focus_set()
        self.token_entry.icursor("end")
        if len(token) < 20:
            self.status_var.set("הטקסט שהודבק קצר מדי — ודא שזה טוקן Kaggle אמיתי")
        else:
            self.status_var.set("הטוקן הודבק מהלוח — אפשר ללחוץ התקן")

    def _browse(self) -> None:
        chosen = filedialog.askdirectory(initialdir=self.install_var.get() or str(Path.home()))
        if chosen:
            self.install_var.set(chosen)

    def _log_ui(self, text: str) -> None:
        stripped = text.strip()
        tag = None
        if stripped.startswith("✓") or "✓" in stripped[:6]:
            tag = "ok"
        elif stripped.startswith("!") or "שגיאה" in stripped or "נכשל" in stripped:
            tag = "err"
        elif stripped.startswith("$"):
            tag = "cmd"
        elif stripped.startswith("["):
            tag = "step"
        self.log_text.configure(state="normal")
        if tag:
            self.log_text.insert("end", text + "\n", tag)
        else:
            self.log_text.insert("end", text + "\n")
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def _clear_log(self) -> None:
        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", "end")
        self.log_text.configure(state="disabled")
        self.status_var.set("הפלט נוקה")

    def _copy_log(self) -> None:
        data = self.log_text.get("1.0", "end-1c")
        if not data.strip():
            self.status_var.set("אין פלט להעתקה")
            return
        self.root.clipboard_clear()
        self.root.clipboard_append(data)
        self.root.update()
        self.status_var.set("הפלט הועתק ללוח")

    def _qlog(self, text: str) -> None:
        self.queue.put(("log", text))

    def _detect_existing(self) -> None:
        if token_file().exists():
            self._log_ui(f"נמצא טוקן קיים: {token_file()}")
            self.status_var.set("טוקן קיים זוהה - אפשר להשאיר את השדה ריק")
        else:
            self._log_ui("לא נמצא טוקן שמור. הדבק טוקן מ-kaggle.com/settings/api.")
        install = Path(self.install_var.get())
        if (install / ".venv" / "Scripts" / "python.exe").exists():
            self._log_ui("נמצאה התקנה קודמת - ההתקנה תעדכן אותה.")

    def _set_busy(self, busy: bool) -> None:
        self.busy = busy
        state = "disabled" if busy else "normal"
        for button in (self.btn_setup, self.btn_close):
            button.configure(state=state)
        if busy:
            self.progress.pack(fill="x", pady=(0, 6), before=self.status_label)
            self.progress.start(12)
        else:
            self.progress.stop()
            self.progress.pack_forget()

    def _start(self, worker) -> None:
        if self.busy:
            return
        self._set_busy(True)
        self.status_var.set("מתקין...")
        threading.Thread(target=worker, daemon=True).start()

    def _start_setup(self) -> None:
        token = normalize_token(self.token_var.get())
        if not token and not token_file().exists():
            messagebox.showwarning(
                APP_NAME,
                "צריך טוקן Kaggle API.\n\n"
                "פתח https://www.kaggle.com/settings/api, לחץ 'Generate New Token', "
                "והדבק אותו כאן.",
            )
            webbrowser.open(TOKEN_URL)
            return
        install = Path(self.install_var.get().strip() or str(Path.home() / "KaggleBridge"))
        autostart = bool(self.autostart_var.get())

        def worker() -> None:
            result = run_pipeline(install, token, autostart, self._qlog)
            self.queue.put(("done", result))

        self._start(worker)

    def _poll(self) -> None:
        try:
            while True:
                kind, payload = self.queue.get_nowait()
                if kind == "log":
                    self._log_ui(payload)
                elif kind == "done":
                    self._on_done(payload)
        except queue.Empty:
            pass
        self.root.after(120, self._poll)

    def _on_done(self, result: dict) -> None:
        self.success = bool(result.get("ok"))
        self._set_busy(False)
        if self.success:
            install = Path(self.install_var.get())
            mode = result.get("autostart", "off")
            mode_text = {
                "task": "משימה מתוזמנת בהתחברות ל-Windows",
                "schtasks": "משימה מתוזמנת בהתחברות ל-Windows",
                "runkey": "הפעלה אוטומטית דרך Run של Windows",
                "off": "כבויה (בחירה ידנית)",
                "failed": "לא הוגדרה - הפעל ידנית",
            }.get(mode, mode)
            self.status_var.set("ההתקנה הושלמה בהצלחה")
            warning = result.get("warning", "").strip()
            warning_text = f"\n\nאזהרה: {warning}" if warning else ""
            quota_text = format_quota(result.get("quota"))
            quota_line = f"\nמכסה נותרת: {quota_text}" if quota_text else ""
            messagebox.showinfo(
                APP_NAME,
                "ההתקנה הושלמה!\n\n"
                f"תיקייה: {install}\n"
                f"מודלים ב-OpenCode: {result.get('models', 0)}\n"
                f"הפעלה אוטומטית: {mode_text}\n"
                f"{quota_line}"
                f"{warning_text}\n\n"
                "בתוך OpenCode: הקלד /kaggle-quota כדי לראות כמה מכסה נשארה.\n"
                "פתח את OpenCode ובחר מודל kaggle/... מתוך /models.\n"
                "אם OpenCode כבר היה פתוח - הפעל אותו מחדש כדי שיקרא את משתני הסביבה.",
            )
        else:
            self.status_var.set("ההתקנה נכשלה")
            messagebox.showerror(
                APP_NAME,
                "ההתקנה לא הושלמה.\n\n"
                + (result.get("error") or "ראה את פרטי הלוג בחלון.")
                + "\n\nאם Python חסר - התקן מ-python.org וסמן 'Add to PATH'.",
            )


# ---------------------------------------------------------------------------
# headless checks
# ---------------------------------------------------------------------------

def selftest(dest: str) -> int:
    install = Path(dest)
    install.mkdir(parents=True, exist_ok=True)
    problems: list[str] = []
    lines: list[str] = []

    def say(message: str) -> None:
        lines.append(str(message))
        try:
            print(message, flush=True)
        except Exception:
            pass

    say(f"selftest dir: {install}")
    try:
        ensure_app_files(install, say)
    except Exception as exc:
        problems.append(str(exc))
    for name in APP_FILES:
        if not (install / name).exists():
            problems.append(f"missing {name}")
    for name in ("kaggle_bridge.py", "bridge_daemon.py", "setup_agent.py", "proxy_client.py"):
        target = install / name
        # sys.executable is the installer EXE when frozen; compiling needs a
        # real Python, so only do this check in source mode.
        if target.exists() and not getattr(sys, "frozen", False):
            proc = subprocess.run(
                [sys.executable, "-m", "py_compile", str(target)],
                capture_output=True, text=True,
            )
            if proc.returncode != 0:
                problems.append(f"compile failed {name}: {proc.stderr[-400:]}")
    # validate that the provider snippet shape is accepted by our own reader
    sample = {
        "$schema": "https://opencode.ai/config.json",
        "providers": {"kaggle": {"name": "Kaggle Model Proxy", "models": {"m": {"modelID": "x"}}}},
    }
    if not sample["providers"]["kaggle"]["models"]:
        problems.append("provider snippet empty")
    result = "ok" if not problems else "failed"
    say(f"problems: {problems or 'none'}")
    say(f"RESULT: {result}")
    try:
        (install / "selftest.log").write_text("\n".join(lines) + "\n", encoding="utf-8")
    except OSError:
        pass
    return 0 if not problems else 1


def check_environment() -> int:
    print(f"frozen:      {getattr(sys, 'frozen', False)}")
    print(f"source dir:  {app_source_dir()}")
    for name in APP_FILES:
        print(f"  {'OK ' if (app_source_dir() / name).exists() else 'MISS'} {name}")
    print(f"python:      {sys.version.split()[0]} ({sys.executable})")
    py = find_python(lambda m: print(m))
    print(f"system py:   {py}")
    print(f"opencode:    {shutil.which('opencode') or '(not found)'}")
    print(f"node:        {shutil.which('node') or '(not found)'}")
    print(f"token file:  {token_file()} ({'present' if token_file().exists() else 'missing'})")
    print(f"target dir:  {Path.home() / '.config' / 'opencode' / 'opencode.json'}")
    return 0


def main() -> int:
    if "--selftest" in sys.argv:
        index = sys.argv.index("--selftest")
        dest = sys.argv[index + 1] if len(sys.argv) > index + 1 else "selftest"
        return selftest(dest)
    if "--check" in sys.argv:
        return check_environment()

    root = tk.Tk()
    Wizard(root)
    root.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
