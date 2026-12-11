"""Print how much Kaggle Model Proxy quota is left (daily + monthly).

The numbers come from Kaggle's own ``kaggle benchmarks quota`` API call, which
uses the token saved in ``~/.kaggle/access_token``. Nothing is sent through the
local bridge, so this works even when the bridge is not running.

Usage:
    python quota_tool.py          # human readable
    python quota_tool.py --json   # machine readable
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")


def _bar(remaining: float, total: float, width: int = 20) -> str:
    if total <= 0:
        return " " * width
    filled = int(round(width * max(0.0, min(1.0, remaining / total))))
    return "#" * filled + "-" * (width - filled)


def main() -> int:
    parser = argparse.ArgumentParser(description="Kaggle Model Proxy quota")
    parser.add_argument("--json", action="store_true", help="Print raw JSON")
    args = parser.parse_args()

    from kaggle_bridge import fetch_quota

    data = fetch_quota(force=True)
    if not data.get("ok"):
        if args.json:
            print(json.dumps(data, ensure_ascii=False))
        else:
            print("quota error: " + (data.get("error") or "unknown error"))
            print("check the token in ~/.kaggle/access_token")
        return 1

    if args.json:
        print(json.dumps(data, ensure_ascii=False))
        return 0

    print("Kaggle Model Proxy quota")
    print("-" * 62)
    for b in data["balances"]:
        print(
            f"{b['period']:<8} {_bar(b['remaining'], b['total'])} "
            f"${b['remaining']:.2f} left of ${b['total']:.2f} "
            f"(${b['used']:.2f} used)"
        )
        if b.get("refillAt"):
            print(f"{'':<8} refill: {str(b['refillAt']).replace('T', ' ')[:19]}")
    print("-" * 62)
    return 0


if __name__ == "__main__":
    sys.exit(main())
