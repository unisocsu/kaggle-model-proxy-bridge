"""Minimal client for Kaggle's Model Proxy (OpenAI-compatible endpoint)."""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass

# Windows consoles default to cp1252 and crash on Hebrew output.
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")

# Python 3.13+ strict X.509 breaks NetFree-style SSL-inspection roots.
try:
    from netfix import apply as _apply_netfix

    _apply_netfix()
except Exception:
    pass

from dotenv import load_dotenv
from openai import OpenAI

load_dotenv()

REQUIRED_VARS = ("MODEL_PROXY_URL", "MODEL_PROXY_API_KEY")
DEFAULT_MODEL = "google/gemini-2.5-flash"


def _clean_base_url(url: str) -> str:
    url = url.rstrip("/")
    for suffix in ("/openapi", "/genai"):
        if url.endswith(suffix):
            url = url[: -len(suffix)]
    return url


def missing_vars() -> list[str]:
    return [name for name in REQUIRED_VARS if not os.getenv(name)]


def build_client() -> OpenAI:
    missing = missing_vars()
    if missing:
        raise RuntimeError(
            "Missing environment variables: "
            + ", ".join(missing)
            + "\nRun:  kaggle auth login  &&  kaggle benchmarks init -y"
        )
    return OpenAI(
        api_key=os.environ["MODEL_PROXY_API_KEY"],
        base_url=_clean_base_url(os.environ["MODEL_PROXY_URL"]) + "/openapi",
    )


def default_model() -> str:
    return os.getenv("LLM_DEFAULT") or DEFAULT_MODEL


def available_models() -> list[str]:
    """Models this local proxy token may call (LLMS_AVAILABLE from init)."""
    raw = os.getenv("LLMS_AVAILABLE", "")
    return [m.strip() for m in raw.split(",") if m.strip()]


def catalog_models(timeout: float = 10) -> list[str]:
    """Full model catalog straight from the proxy's own ``GET /models``.

    This can list models that ``LLMS_AVAILABLE`` does not mention yet (new
    stable releases of a model that was granted under a ``-preview`` name,
    for example), so callers that want "every model Kaggle currently offers"
    should combine this with ``available_models()`` instead of relying on
    either alone.
    """
    import json
    import urllib.request

    missing = missing_vars()
    if missing:
        return []

    url = _clean_base_url(os.environ["MODEL_PROXY_URL"]) + "/openapi/models"
    req = urllib.request.Request(
        url, headers={"Authorization": f"Bearer {os.environ['MODEL_PROXY_API_KEY']}"}
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read())
    except Exception:
        return []

    return [m["id"] for m in data.get("data", []) if m.get("id")]


@dataclass
class Answer:
    text: str
    model: str
    input_tokens: int | None = None
    output_tokens: int | None = None


def ask(
    prompt: str,
    *,
    model: str | None = None,
    system: str | None = None,
    history: list[dict] | None = None,
    **kwargs,
) -> Answer:
    """Send one chat completion through the proxy and return the answer."""
    client = build_client()
    model = model or default_model()

    messages: list[dict] = list(history or [])
    if system:
        messages.append({"role": "system", "content": system})
    if prompt:
        messages.append({"role": "user", "content": prompt})

    # Model Proxy rejects `temperature` for many models; omit unless asked.
    kwargs.pop("temperature", None)

    response = client.chat.completions.create(model=model, messages=messages, **kwargs)
    usage = response.usage
    text = response.choices[0].message.content or ""
    return Answer(
        text=text,
        model=model,
        input_tokens=getattr(usage, "prompt_tokens", None),
        output_tokens=getattr(usage, "completion_tokens", None),
    )


if __name__ == "__main__":
    import argparse
    import sys

    parser = argparse.ArgumentParser(description="Ask a model through Kaggle Model Proxy")
    parser.add_argument("prompt", nargs="*", help="Prompt text (or use --chat)")
    parser.add_argument("--model", help="Model slug, e.g. google/gemini-3-flash-preview")
    parser.add_argument("--system", help="Optional system prompt")
    parser.add_argument("--chat", action="store_true", help="Interactive multi-turn chat")
    parser.add_argument(
        "--list-models",
        action="store_true",
        help="Show models allowed for the local proxy token",
    )
    args = parser.parse_args()

    if args.list_models:
        models = available_models()
        print("\n".join(models) if models else "(empty - run: kaggle benchmarks init -y)")
        raise SystemExit(0)

    if args.chat:
        from chat import run_chat

        run_chat(model=args.model, system=args.system)
    else:
        question = " ".join(args.prompt).strip() or "Say hello in Hebrew, one short sentence."
        try:
            answer = ask(question, model=args.model, system=args.system)
        except Exception as exc:
            if "not found" in str(exc).lower() or "404" in str(exc):
                print(f"error: model '{args.model}' is not available to your proxy token.", file=sys.stderr)
                models = available_models()
                if models:
                    print("available models:\n  " + "\n  ".join(models), file=sys.stderr)
                print("see: python proxy_client.py --list-models", file=sys.stderr)
                raise SystemExit(2)
            raise
        print(answer.text)
        if answer.input_tokens is not None:
            print(
                f"\n[{answer.model}] tokens: in={answer.input_tokens} "
                f"out={answer.output_tokens}"
            )
