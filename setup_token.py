"""Save a Kaggle API token and mint Model Proxy credentials.

The token is the one from https://www.kaggle.com/settings/api
("Generate New Token" under API) - no OAuth login needed.

Usage:
    python setup_token.py             # prompts securely for the token
    python setup_token.py --token XXX # non-interactive
"""

from __future__ import annotations

import argparse
import getpass
import os
import subprocess
import sys
from pathlib import Path


def token_path() -> Path:
    return Path.home() / ".kaggle" / "access_token"


def save_token(token: str) -> Path:
    token = token.strip()
    if not token:
        raise SystemExit("Empty token - nothing saved.")
    path = token_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(token, encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass  # Windows ACLs are inherited; file is in the user profile anyway
    return path


def main() -> int:
    parser = argparse.ArgumentParser(description="Save a Kaggle API token (no OAuth)")
    parser.add_argument("--token", help="API token; omit to be prompted")
    parser.add_argument("--no-init", action="store_true", help="Only save; don't run init")
    args = parser.parse_args()

    token = args.token or os.getenv("KAGGLE_API_TOKEN") or getpass.getpass("Kaggle API token: ")
    path = save_token(token)
    print(f"Token saved to {path}")
    print("The Kaggle CLI will now pick it up automatically (no kaggle auth login).")

    if args.no_init:
        return 0

    print("\nMinting Model Proxy credentials (writes .env)...")
    result = subprocess.run(["kaggle", "benchmarks", "init", "-y"])
    if result.returncode != 0:
        print("\ninit failed. Check that the token is valid and not expired.", file=sys.stderr)
    return result.returncode


if __name__ == "__main__":
    sys.exit(main())
