"""Verify that this machine can talk to Kaggle's Model Proxy.

Usage:  python check_setup.py
Exit code 0 = proxy works, 1 = something is missing/broken.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

REQUIRED = ("MODEL_PROXY_URL", "MODEL_PROXY_API_KEY")
OPTIONAL = ("MODEL_PROXY_EXPIRY_TIME", "LLM_DEFAULT", "LLM_DEFAULT_EVAL", "LLMS_AVAILABLE")


def mask(value: str | None) -> str:
    if not value:
        return "(missing)"
    if len(value) <= 12:
        return "***"
    return f"{value[:4]}...{value[-4:]}"


def cli_auth_status() -> tuple[bool, str]:
    """True if the Kaggle CLI can find an API token (env or file)."""
    token = os.getenv("KAGGLE_API_TOKEN")
    if token:
        return True, f"env KAGGLE_API_TOKEN ({mask(token)})"
    kaggle_dir = Path.home() / ".kaggle"
    for name in ("access_token", "access_token.txt"):
        path = kaggle_dir / name
        if path.exists():
            return True, f"file {path}"
    legacy = kaggle_dir / "kaggle.json"
    if legacy.exists():
        return True, f"legacy kaggle.json {legacy}"
    return False, "(missing)"


def section(title: str) -> None:
    print(f"\n== {title} ==")


def main() -> int:
    ok = True

    section("Model Proxy")
    for name in REQUIRED:
        value = os.getenv(name)
        print(f"{name:24} {mask(value)}")
        if not value:
            ok = False
    for name in OPTIONAL:
        value = os.getenv(name)
        if value:
            shown = mask(value) if "KEY" in name or "EXPIRY" in name else value
            print(f"{name:24} {shown}")

    section("Kaggle CLI auth (API token, no OAuth)")
    has_cli_auth, status = cli_auth_status()
    print(f"{'KAGGLE_API_TOKEN':24} {status}")

    kaggle = shutil.which("kaggle")
    print(f"{'kaggle executable':24} {kaggle or '(not installed)'}")
    if kaggle:
        try:
            result = subprocess.run(
                [kaggle, "benchmarks", "quota"],
                capture_output=True,
                text=True,
                timeout=60,
            )
            if result.returncode == 0:
                print((result.stdout or "").strip())
            else:
                print("(quota check failed - not logged in yet)")
        except Exception as exc:
            print(f"(could not run quota check: {exc})")

    if not ok:
        section("Next steps")
        if not has_cli_auth:
            print("1) python setup_token.py       # saves ~/.kaggle/access_token")
        else:
            print("1) (API token found - nothing to do)")
        print("2) kaggle benchmarks init -y     # writes .env with proxy keys")
        print("3) python check_setup.py")
        return 1

    section("Live test")
    try:
        from proxy_client import ask

        answer = ask("Reply with exactly: proxy ok", model=os.getenv("LLM_DEFAULT") or None)
        print(f"model: {answer.model}")
        print(f"reply: {answer.text.strip()[:200]}")
        print(f"tokens: in={answer.input_tokens} out={answer.output_tokens}")
    except Exception as exc:
        print(f"FAILED: {exc}")
        return 1

    print("\nAll good - the Model Proxy is reachable.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
