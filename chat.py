"""Interactive multi-turn chat through Kaggle Model Proxy.

Used by ``python proxy_client.py --chat``; kept tiny on purpose so the bridge
installer can ship it without extra dependencies.
"""

from __future__ import annotations

import sys

from proxy_client import ask, default_model

EXIT_WORDS = {"/exit", "/quit", "exit", "quit"}


def run_chat(model: str | None = None, system: str | None = None) -> int:
    model = model or default_model()
    history: list[dict] = []
    if system:
        history.append({"role": "system", "content": system})

    print(f"chatting with {model}. Type /exit to quit.")
    while True:
        try:
            line = input("\nyou> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return 0
        if not line:
            continue
        if line.lower() in EXIT_WORDS:
            return 0

        history.append({"role": "user", "content": line})
        try:
            answer = ask("", model=model, history=history)
        except Exception as exc:  # keep the session alive on transient errors
            history.pop()
            print(f"error: {exc}", file=sys.stderr)
            continue

        print(f"\n{model}> {answer.text}")
        history.append({"role": "assistant", "content": answer.text})


if __name__ == "__main__":
    raise SystemExit(run_chat())
