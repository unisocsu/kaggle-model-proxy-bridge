"""Register the Kaggle bridge as a custom provider in OpenCode.

Unlike a static snippet, this probes the Kaggle Model Proxy for the models
the current token can actually call and writes *that* list into
``providers.kaggle.models``. ``LLMS_AVAILABLE`` (what ``kaggle benchmarks
init`` grants) sometimes includes models the proxy still answers with 404
for; those are dropped so OpenCode never offers a model that cannot work.

By default this merges ``providers.kaggle`` into the global OpenCode config at
``~/.config/opencode/opencode.json`` so every project can select the models.
Use ``--print`` to only show the snippet, or ``--no-verify`` to skip the live
probe and use the raw ``LLMS_AVAILABLE`` list (faster, less accurate).

The existing config is backed up before it is rewritten, and files that contain
JSONC comments are left untouched (the script prints what to paste instead).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")

BRIDGE_BASE_URL = os.getenv("KAGGLE_BRIDGE_URL", "http://127.0.0.1:8766/v1")
PROBE_MAX_TOKENS = 1
PROBE_TIMEOUT = 25
PROBE_WORKERS = 4


# ---------------------------------------------------------------------------
# model discovery + probing
# ---------------------------------------------------------------------------

def _tail(model_id: str) -> str:
    """'google/gemini-3-flash-preview' -> 'gemini-3-flash-preview'."""
    tail = model_id.rsplit("/", 1)[-1]
    tail = tail.split("@", 1)[0]  # drop @default / @variant
    return tail


def _drop_trailing_date(tail: str) -> str:
    return re.sub(r"-\d{4}-\d{2}-\d{2}$", "", tail)


def opencode_key(model_id: str) -> str:
    cleaned = _drop_trailing_date(_tail(model_id))
    key = re.sub(r"[^a-z0-9]+", "-", cleaned.lower()).strip("-")
    return key or re.sub(r"[^a-z0-9]+", "-", model_id.lower()).strip("-")


def display_name(model_id: str) -> str:
    cleaned = _drop_trailing_date(_tail(model_id))
    words = [w for w in cleaned.split("-") if w]
    upper = {"gpt", "oss", "ibm", "r1", "h"}
    out = []
    for w in words:
        out.append(w.upper() if w.lower() in upper else w.capitalize())
    return " ".join(out) or model_id


def probe_model(client, model_id: str, timeout: int) -> tuple[str, bool, str]:
    """Return (model_id, works, note). 404 excludes the model; other errors
    are reported but the model is kept, since they are not proof it is
    unusable (could be a transient network/proxy issue)."""
    try:
        client.chat.completions.create(
            model=model_id,
            messages=[{"role": "user", "content": "ping"}],
            max_tokens=PROBE_MAX_TOKENS,
            timeout=timeout,
        )
        return model_id, True, "ok"
    except Exception as exc:
        status = getattr(exc, "status_code", None)
        if status == 404:
            return model_id, False, "404 not found"
        return model_id, True, f"unverified ({status or type(exc).__name__})"


def discover_models(verify: bool = True, timeout: int = PROBE_TIMEOUT, workers: int = PROBE_WORKERS) -> dict[str, dict]:
    """Return an opencode-style ``models`` map for everything the current
    Kaggle token can use.

    Two sources are combined so the list matches Kaggle's real catalog, not
    just the snapshot a past ``kaggle benchmarks init`` happened to grant:

    - ``LLMS_AVAILABLE`` (set by ``kaggle benchmarks init``)
    - the proxy's own ``GET /models`` catalog, which can list newer/renamed
      models (e.g. a model that graduated from "-preview") before
      ``LLMS_AVAILABLE`` is refreshed to mention them.

    Every candidate is still live-probed, so a model appearing in either
    list but rejected by the proxy (404) is dropped either way.
    """
    import proxy_client as pc

    try:
        from kaggle_bridge import ensure_keys

        ensure_keys()
    except Exception as exc:
        print(f"warning: could not refresh proxy keys ({exc})", file=sys.stderr)

    from_env = pc.available_models()
    from_catalog = pc.catalog_models()
    if from_catalog:
        print(f"  (proxy catalog reports {len(from_catalog)} model(s))", file=sys.stderr)
    else:
        print("  (could not read the proxy's /models catalog; using LLMS_AVAILABLE only)", file=sys.stderr)

    seen: set[str] = set()
    candidates: list[str] = []
    for model_id in [*from_env, *from_catalog]:
        if model_id not in seen:
            seen.add(model_id)
            candidates.append(model_id)

    if not candidates:
        print("warning: no models found; run 'kaggle benchmarks init -y'.", file=sys.stderr)
        return {}

    notes: dict[str, str] = {}
    keep = set(candidates)

    if verify:
        client = pc.build_client()
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {pool.submit(probe_model, client, m, timeout): m for m in candidates}
            for future in as_completed(futures):
                model_id, works, note = future.result()
                notes[model_id] = note
                if not works:
                    keep.discard(model_id)
                print(f"  {'OK ' if works else 'OFF'} {model_id:55s} {note}", file=sys.stderr)

    models: dict[str, dict] = {}
    for model_id in candidates:
        if model_id not in keep:
            continue
        models[opencode_key(model_id)] = {
            "modelID": model_id,
            "name": display_name(model_id),
            "capabilities": {"tools": True},
        }
    return models


def build_provider(verify: bool = True, timeout: int = PROBE_TIMEOUT, workers: int = PROBE_WORKERS) -> dict:
    return {
        "name": "Kaggle Model Proxy",
        "env": ["KAGGLE_BRIDGE_KEY"],
        "package": "@opencode/ai/providers/openai-compatible",
        # The local bridge ignores the credential; apiKey keeps OpenCode happy
        # even when KAGGLE_BRIDGE_KEY was only just added to the environment.
        "settings": {"baseURL": BRIDGE_BASE_URL, "apiKey": "local"},
        "models": discover_models(verify=verify, timeout=timeout, workers=workers),
    }


# ---------------------------------------------------------------------------
# writing into opencode.json
# ---------------------------------------------------------------------------

def global_config() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME")
    root = Path(base) if base else Path.home() / ".config"
    return root / "opencode" / "opencode.json"


def merge_into(path: Path, provider: dict) -> str:
    """Return a short status string. Never raises for recoverable problems."""
    path.parent.mkdir(parents=True, exist_ok=True)

    if not path.exists():
        snippet = {"$schema": "https://opencode.ai/config.json", "providers": {"kaggle": provider}}
        path.write_text(json.dumps(snippet, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return f"created {path} with {len(provider['models'])} model(s)"

    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return (
            f"cannot merge into {path}: it is JSONC or invalid JSON. "
            "Add the snippet from --print manually."
        )

    if not isinstance(data, dict):
        return f"cannot merge into {path}: top-level JSON is not an object."

    providers = data.setdefault("providers", {})
    if not isinstance(providers, dict):
        return f"cannot merge into {path}: 'providers' is not an object."

    if providers.get("kaggle") == provider:
        return f"already up to date in {path} ({len(provider['models'])} model(s))"

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup = path.with_name(path.name + f".bak-{stamp}")
    shutil.copy2(path, backup)
    providers["kaggle"] = provider
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return f"updated {path} with {len(provider['models'])} model(s) (backup: {backup.name})"


def main() -> int:
    parser = argparse.ArgumentParser(description="Register the Kaggle bridge in OpenCode")
    parser.add_argument("--print", action="store_true", help="Print the JSON snippet and exit")
    parser.add_argument("--path", help="Config file to write instead of the global one")
    parser.add_argument(
        "--no-verify",
        action="store_true",
        help="Use LLMS_AVAILABLE as-is instead of probing each model live",
    )
    parser.add_argument("--timeout", type=int, default=PROBE_TIMEOUT, help="Per-model probe timeout (seconds)")
    parser.add_argument("--workers", type=int, default=PROBE_WORKERS, help="Parallel probes")
    args = parser.parse_args()

    verify = not args.no_verify
    if verify:
        print("Checking which models the current proxy token can call...", file=sys.stderr)
    provider = build_provider(verify=verify, timeout=args.timeout, workers=args.workers)

    if not provider["models"]:
        print("No usable models found. Check the proxy token / quota and try again.", file=sys.stderr)
        return 1

    if args.print:
        snippet = {"$schema": "https://opencode.ai/config.json", "providers": {"kaggle": provider}}
        print(json.dumps(snippet, ensure_ascii=False, indent=2))
        return 0

    target = Path(args.path) if args.path else global_config()
    print(merge_into(target, provider))
    return 0


if __name__ == "__main__":
    sys.exit(main())
