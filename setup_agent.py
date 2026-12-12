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

        ensure_keys(wait=True)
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
        key = opencode_key(model_id)
        # Two ids can normalise to the same key (dated variants, equal tails
        # from different vendors). Suffix instead of silently overwriting.
        unique = key
        suffix = 2
        while unique in models:
            unique = f"{key}-{suffix}"
            suffix += 1
        models[unique] = {
            "modelID": model_id,
            "name": display_name(model_id),
            "capabilities": {"tools": True},
        }
    return models


def build_provider(verify: bool = True, timeout: int = PROBE_TIMEOUT, workers: int = PROBE_WORKERS) -> dict:
    # Keep the credential OpenCode sends in sync with what the bridge expects.
    bridge_key = os.getenv("KAGGLE_BRIDGE_KEY") or "local"
    return {
        "name": "Kaggle Model Proxy",
        "env": ["KAGGLE_BRIDGE_KEY"],
        "package": "@opencode/ai/providers/openai-compatible",
        # The local bridge ignores the credential when KAGGLE_BRIDGE_KEY is
        # unset; apiKey keeps OpenCode happy either way.
        "settings": {"baseURL": BRIDGE_BASE_URL, "apiKey": bridge_key},
        "models": discover_models(verify=verify, timeout=timeout, workers=workers),
    }


# ---------------------------------------------------------------------------
# writing into opencode.json
# ---------------------------------------------------------------------------

def global_config() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME")
    root = Path(base) if base else Path.home() / ".config"
    return root / "opencode" / "opencode.json"


def _skip_ws_comments(text: str, i: int) -> int:
    n = len(text)
    while i < n:
        ch = text[i]
        if ch in " \t\r\n\ufeff":
            i += 1
        elif text.startswith("//", i):
            end = text.find("\n", i + 2)
            i = n if end < 0 else end + 1
        elif text.startswith("/*", i):
            end = text.find("*/", i + 2)
            i = n if end < 0 else end + 2
        else:
            break
    return i


def _scan_string(text: str, i: int) -> int:
    i += 1
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "\\":
            i += 2
        elif ch == '"':
            return i + 1
        else:
            i += 1
    return n


def _scan_value(text: str, i: int) -> int:
    i = _skip_ws_comments(text, i)
    n = len(text)
    if i >= n:
        return n
    if text[i] == '"':
        return _scan_string(text, i)
    if text[i] in "{[":
        depth = 0
        while i < n:
            if text.startswith("//", i):
                end = text.find("\n", i + 2)
                i = n if end < 0 else end + 1
                continue
            if text.startswith("/*", i):
                end = text.find("*/", i + 2)
                i = n if end < 0 else end + 2
                continue
            ch = text[i]
            if ch == '"':
                i = _scan_string(text, i)
                continue
            if ch in "{[":
                depth += 1
            elif ch in "}]":
                depth -= 1
                if depth == 0:
                    return i + 1
            i += 1
        return n
    while i < n and text[i] not in ",}] \t\r\n":
        i += 1
    return i


def _object_members(text: str, start: int) -> list[tuple[str, int, int]]:
    """(key, value_start, value_end) for each member of the object at ``start``."""
    members: list[tuple[str, int, int]] = []
    i = start + 1
    n = len(text)
    while True:
        i = _skip_ws_comments(text, i)
        if i >= n or text[i] == "}":
            break
        if text[i] != '"':
            break
        key_end = _scan_string(text, i)
        try:
            key = json.loads(text[i:key_end])
        except Exception:
            break
        i = _skip_ws_comments(text, key_end)
        if i >= n or text[i] != ":":
            break
        value_start = _skip_ws_comments(text, i + 1)
        value_end = _scan_value(text, value_start)
        members.append((key, value_start, value_end))
        i = _skip_ws_comments(text, value_end)
        if i < n and text[i] == ",":
            i += 1
            continue
        break
    return members


def _without_comments(text: str) -> str:
    out: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        if text.startswith("//", i):
            end = text.find("\n", i + 2)
            i = n if end < 0 else end
        elif text.startswith("/*", i):
            end = text.find("*/", i + 2)
            i = n if end < 0 else end + 2
        elif text[i] == '"':
            end = _scan_string(text, i)
            out.append(text[i:end])
            i = end
        else:
            out.append(text[i])
            i += 1
    return re.sub(r",(\s*[}\]])", r"\1", "".join(out))


def _kaggle_state(text: str, provider: dict) -> tuple[bool, bool]:
    """(has_kaggle_block, equals_provider) for a JSONC document."""
    root = _skip_ws_comments(text, 0)
    if root >= len(text) or text[root] != "{":
        return False, False
    providers = next((m for m in _object_members(text, root) if m[0] == "providers"), None)
    if providers is None or text[providers[1]] != "{":
        return False, False
    kaggle = next((m for m in _object_members(text, providers[1]) if m[0] == "kaggle"), None)
    if kaggle is None:
        return False, False
    try:
        current = json.loads(_without_comments(text[kaggle[1]:kaggle[2]]))
    except Exception:
        return True, False
    return True, current == provider


def _merge_provider_jsonc(text: str, provider: dict) -> str | None:
    """Insert or replace ``providers.kaggle`` while keeping comments intact."""
    root = _skip_ws_comments(text, 0)
    if root >= len(text) or text[root] != "{":
        return None
    body = json.dumps(provider, ensure_ascii=False, indent=2).replace("\n", "\n    ")
    root_members = _object_members(text, root)
    providers = next((m for m in root_members if m[0] == "providers"), None)
    if providers is None:
        tail = "," if root_members else ""
        block = '\n  "providers": {\n    "kaggle": ' + body + "\n  }" + tail
        return text[: root + 1] + block + text[root + 1:]
    value_start = providers[1]
    if text[value_start] != "{":
        return None
    kaggle = next((m for m in _object_members(text, value_start) if m[0] == "kaggle"), None)
    if kaggle is not None:
        return text[: kaggle[1]] + body + text[kaggle[2]:]
    comma = "," if _object_members(text, value_start) else ""
    return text[: value_start + 1] + '\n    "kaggle": ' + body + comma + text[value_start + 1:]


def _prune_backups(path: Path, keep: int = 5) -> None:
    """Keep only the newest ``keep`` timestamped backups next to ``path``."""
    try:
        backups = sorted(path.parent.glob(path.name + ".bak-*"), key=lambda p: p.name)
        for old in backups[:-keep]:
            old.unlink()
    except OSError:
        pass


def merge_into(path: Path, provider: dict) -> str:
    """Return a short status string. Never raises for recoverable problems."""
    path.parent.mkdir(parents=True, exist_ok=True)

    if not path.exists():
        snippet = {"$schema": "https://opencode.ai/config.json", "providers": {"kaggle": provider}}
        path.write_text(json.dumps(snippet, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return f"created {path} with {len(provider['models'])} model(s)"

    raw = path.read_text(encoding="utf-8")
    try:
        data = json.loads(raw)
        jsonc = False
    except Exception:
        data = None
        jsonc = True

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup = path.with_name(path.name + f".bak-{stamp}")

    if jsonc:
        has_kaggle, up_to_date = _kaggle_state(raw, provider)
        if has_kaggle and up_to_date:
            return f"already up to date in {path} ({len(provider['models'])} model(s))"
        merged = _merge_provider_jsonc(raw, provider)
        if merged is None:
            return (
                f"cannot merge into {path}: unsupported JSON layout. "
                "Add the snippet from --print manually."
            )
        shutil.copy2(path, backup)
        path.write_text(merged, encoding="utf-8")
        _prune_backups(path)
        verb = "updated" if has_kaggle else "added"
        return (
            f"{verb} {path} with {len(provider['models'])} model(s), comments preserved "
            f"(backup: {backup.name})"
        )

    if not isinstance(data, dict):
        return f"cannot merge into {path}: top-level JSON is not an object."

    providers = data.setdefault("providers", {})
    if not isinstance(providers, dict):
        return f"cannot merge into {path}: 'providers' is not an object."

    if providers.get("kaggle") == provider:
        return f"already up to date in {path} ({len(provider['models'])} model(s))"

    shutil.copy2(path, backup)
    providers["kaggle"] = provider
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    _prune_backups(path)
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
