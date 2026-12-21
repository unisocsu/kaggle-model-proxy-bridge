"""OpenAI-compatible local bridge for Kaggle Model Proxy.

An open-source agent (OpenCode, Cline, Continue, ...) talks to
``http://127.0.0.1:8766/v1`` with any API key, and this bridge forwards the
request to Kaggle with the real Model Proxy key.

What it adds on top of a plain proxy:

* mints a fresh proxy key before it expires (``kaggle benchmarks init -y``)
  and retries once on 401/403;
* exposes ``/v1/models`` from ``LLMS_AVAILABLE``;
* streams SSE and forwards ``tools`` unchanged, so agents get function
  calling;
* maps proxy errors to OpenAI-shaped errors the agent can display.

Run:  python kaggle_bridge.py
Check: python kaggle_bridge.py --check
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent
ENV_FILE = ROOT / ".env"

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

load_dotenv(ENV_FILE, override=False)

from proxy_client import _clean_base_url, available_models, default_model, missing_vars  # noqa: E402

from openai import OpenAI  # noqa: E402

DEFAULT_PORT = int(os.getenv("KAGGLE_BRIDGE_PORT", "8766"))
DEFAULT_HOST = "127.0.0.1"
REFRESH_MARGIN = 180  # seconds before expiry to mint new keys
MAX_BODY = 32 * 1024 * 1024
CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0

# Fields forwarded to the proxy. Everything else an agent may send (temperature,
# top_p, penalties, ...) is dropped because Model Proxy rejects many of them.
ALLOWED_FIELDS = {
    "model",
    "messages",
    "tools",
    "tool_choice",
    "parallel_tool_calls",
    "max_tokens",
    "max_completion_tokens",
    "stop",
    "stream",
    "stream_options",
    "response_format",
    "reasoning_effort",
}

_lock = threading.Lock()
_client: OpenAI | None = None
_verbose = False

_quota_lock = threading.Lock()
_quota_cache: dict | None = None
_quota_cache_at = 0.0
QUOTA_CACHE_SECONDS = 60


# ---------------------------------------------------------------------------
# keys
# ---------------------------------------------------------------------------

def python_exe() -> str:
    exe = Path(sys.executable)
    if exe.name.lower() == "pythonw.exe":
        alt = exe.with_name("python.exe")
        if alt.exists():
            return str(alt)
    return sys.executable


def run_kaggle(args: list[str], timeout: int = 180) -> tuple[bool, str]:
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONPATH"] = str(ROOT) + (
        os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else ""
    )
    try:
        proc = subprocess.run(
            [python_exe(), "-m", "kaggle", *args],
            cwd=str(ROOT),
            capture_output=True,
            timeout=timeout,
            env=env,
            creationflags=CREATE_NO_WINDOW,
        )
    except Exception as exc:
        return False, f"failed to run kaggle: {exc}"
    out = (proc.stdout or b"").decode("utf-8", "replace")
    err = (proc.stderr or b"").decode("utf-8", "replace")
    text = (out + ("\n" if out and err else "") + err).strip()
    return proc.returncode == 0, text


def expiry_timestamp() -> float | None:
    raw = (os.getenv("MODEL_PROXY_EXPIRY_TIME") or "").strip()
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def key_needs_refresh(margin: int = REFRESH_MARGIN) -> bool:
    if missing_vars():
        return True
    expiry = expiry_timestamp()
    if expiry is None:
        return False
    return expiry - time.time() < margin


def _build_client() -> OpenAI:
    url = _clean_base_url(os.environ["MODEL_PROXY_URL"]) + "/openapi"
    return OpenAI(
        api_key=os.environ["MODEL_PROXY_API_KEY"],
        base_url=url,
        timeout=900.0,
        max_retries=1,
    )


def get_client(force_new: bool = False) -> OpenAI:
    global _client
    with _lock:
        if _client is None or force_new:
            _client = _build_client()
        return _client


def refresh_keys(force: bool = False) -> dict:
    """Mint new proxy keys when the current ones are about to expire."""
    global _client
    with _lock:
        if not force and not key_needs_refresh():
            return {"refreshed": False, "expiry": os.getenv("MODEL_PROXY_EXPIRY_TIME")}

        ok, text = run_kaggle(["benchmarks", "init", "-y"])
        if ENV_FILE.exists():
            load_dotenv(ENV_FILE, override=True)
        _client = None

        fresh = bool(os.getenv("MODEL_PROXY_API_KEY")) and not missing_vars()
        tail = "\n".join(line for line in text.splitlines() if line.strip())[-600:]
        if _verbose and text:
            print(tail, file=sys.stderr)
        if not fresh:
            return {
                "refreshed": False,
                "error": "key minting failed: " + (tail[-300:] or "unknown error"),
            }
        return {"refreshed": ok, "expiry": os.getenv("MODEL_PROXY_EXPIRY_TIME")}


_refresh_state = threading.Lock()
_refresh_running = False


def ensure_keys(wait: bool = False) -> None:
    """Make sure the proxy keys are fresh.

    By default the refresh runs in the background so a request never blocks for
    the minutes ``kaggle benchmarks init`` can take. Call with ``wait=True``
    from one-shot setup scripts that need the new keys before they continue.
    """
    global _refresh_running
    if not key_needs_refresh():
        return

    if wait:
        result = refresh_keys()
        if result.get("error"):
            print("bridge: " + result["error"], file=sys.stderr)
        return

    with _refresh_state:
        if _refresh_running:
            return
        _refresh_running = True

    def _worker() -> None:
        global _refresh_running
        try:
            result = refresh_keys()
            if result.get("error"):
                print("bridge: " + result["error"], file=sys.stderr)
        finally:
            with _refresh_state:
                _refresh_running = False

    threading.Thread(target=_worker, daemon=True, name="kaggle-key-refresh").start()


def fetch_quota(force: bool = False) -> dict:
    """Return Kaggle's Model Proxy quota balances (daily + monthly), cached."""
    global _quota_cache, _quota_cache_at
    with _quota_lock:
        if not force and _quota_cache is not None and time.time() - _quota_cache_at < QUOTA_CACHE_SECONDS:
            return _quota_cache
        try:
            from kaggle.api.kaggle_api_extended import KaggleApi

            api = KaggleApi()
            api.authenticate()
            response = api.benchmarks_quota()
            balances = []
            for balance in response.quota_balances or []:
                used = float(balance.quota_used)
                total = float(balance.total_quota_allowed)
                balances.append(
                    {
                        "period": str(balance.refill_period).rsplit(".", 1)[-1].capitalize(),
                        "used": round(used, 2),
                        "total": round(total, 2),
                        "remaining": round(max(0.0, total - used), 2),
                        "refillAt": balance.refill_time.isoformat() if balance.refill_time else None,
                    }
                )
            result = {"ok": True, "balances": balances}
        except Exception as exc:
            result = {"ok": False, "error": str(exc)}
        _quota_cache = result
        _quota_cache_at = time.time()
        return result


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def sanitize(body: dict) -> dict:
    out = {k: v for k, v in body.items() if k in ALLOWED_FIELDS}
    if not out.get("tools"):
        out.pop("tools", None)
        out.pop("tool_choice", None)
        out.pop("parallel_tool_calls", None)
    if not out.get("messages"):
        raise ValueError("messages is required")
    return out


def error_status(exc: Exception) -> int:
    status = getattr(exc, "status_code", None)
    if status in (401, 403):
        return 401
    if status in (400, 404, 422, 429):
        return int(status)
    text = str(exc).lower()
    if "key usage extension" in text or "certificate_verify_failed" in text:
        return 502
    if "timeout" in text or "connection" in text:
        return 504
    return 502


def error_message(exc: Exception) -> str:
    text = str(exc).lower()
    if "key usage extension" in text or "certificate_verify_failed" in text:
        return (
            "SSL certificate rejected (content filter / SSL inspection on Python 3.13+). "
            "Reinstall the updated app; it ships the TLS fix."
        )
    if "missing environment variables" in text:
        return "Proxy keys are missing. Open the app Settings and mint keys."
    status = getattr(exc, "status_code", None)
    if status in (401, 403):
        return "Proxy key expired or invalid. The bridge refreshed it; retry."
    if status == 404:
        return "This model is not available to your proxy token. Pick another model."
    if status == 429:
        return "Quota exhausted or the proxy is busy. Retry later."
    return str(exc)


def sse(obj) -> bytes:
    return b"data: " + json.dumps(obj, ensure_ascii=False).encode("utf-8") + b"\n\n"


# ---------------------------------------------------------------------------
# HTTP handler
# ---------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    server_version = "KaggleBridge/1.0"

    def log_message(self, fmt: str, *args) -> None:
        if _verbose:
            super().log_message(fmt, *args)

    # -- local-only access -------------------------------------------------
    def _cors_origin(self) -> str | None:
        """Reflect the Origin only when it is this same local bridge.

        A wildcard here would let any website the user visits call this proxy
        (and spend their Kaggle quota), so only localhost origins pass.
        """
        origin = self.headers.get("Origin")
        if not origin:
            return None
        host, port = self.server.server_address[0], self.server.server_address[1]
        allowed = {
            f"http://127.0.0.1:{port}",
            f"http://localhost:{port}",
            f"http://{host}:{port}",
        }
        return origin if origin in allowed else None

    def _origin_allowed(self) -> bool:
        return self.headers.get("Origin") is None or self._cors_origin() is not None

    def _authorized(self) -> bool:
        expected = (os.getenv("KAGGLE_BRIDGE_KEY") or "").strip()
        if not expected:
            return True
        header = (self.headers.get("Authorization") or "").strip()
        if header.lower().startswith("bearer "):
            header = header[7:].strip()
        return header == expected

    def _guard(self) -> bool:
        if not self._origin_allowed():
            self._error(403, "cross-origin requests are not allowed", "forbidden")
            return False
        if not self._authorized():
            self._error(
                401,
                "missing or wrong KAGGLE_BRIDGE_KEY (send it as a Bearer token)",
                "invalid_api_key",
            )
            return False
        return True

    def _send_cors(self) -> None:
        origin = self._cors_origin()
        if origin:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")

    # -- output helpers ----------------------------------------------------
    def _json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self._send_cors()
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _error(self, status: int, message: str, kind: str = "upstream_error", code: str | None = None) -> None:
        self._json(status, {"error": {"message": message, "type": kind, "code": code}})

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        if length > MAX_BODY:
            raise ValueError("request body too large")
        raw = self.rfile.read(length)
        return json.loads(raw.decode("utf-8", "replace") or "{}")

    # -- routes ------------------------------------------------------------
    def do_OPTIONS(self) -> None:  # noqa: N802
        if not self._origin_allowed():
            self._error(403, "cross-origin requests are not allowed", "forbidden")
            return
        self.send_response(204)
        self._send_cors()
        self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.end_headers()

    def do_GET(self) -> None:  # noqa: N802
        if not self._guard():
            return
        path = self.path.split("?", 1)[0].rstrip("/") or "/"

        if path == "/health":
            self._json(
                200,
                {
                    "ok": not missing_vars(),
                    "models": available_models(),
                    "count": len(available_models()),
                    "expiry": os.getenv("MODEL_PROXY_EXPIRY_TIME"),
                },
            )
            return

        if path == "/quota":
            self._json(200, fetch_quota())
            return

        if path in ("/v1/models", "/models"):
            data = [
                {"id": model, "object": "model", "owned_by": "kaggle"}
                for model in available_models()
            ]
            self._json(200, {"object": "list", "data": data})
            return

        if path == "/":
            self._json(
                200,
                {
                    "name": "Kaggle Bridge",
                    "endpoint": "http://%s:%s/v1" % self.server.server_address,
                    "models": len(available_models()),
                },
            )
            return

        self._error(404, "not found", "not_found")

    def do_POST(self) -> None:  # noqa: N802
        if not self._guard():
            return
        path = self.path.split("?", 1)[0].rstrip("/")

        if path not in ("/v1/chat/completions", "/chat/completions"):
            self._error(404, "not found", "not_found")
            return

        try:
            body = self._read_json()
        except ValueError as exc:
            self._error(400, str(exc), "invalid_request_error")
            return

        try:
            self._chat(body)
        except Exception as exc:  # pragma: no cover - defensive
            self._error(error_status(exc), error_message(exc))

    # -- chat --------------------------------------------------------------
    def _chat(self, body: dict) -> None:
        ensure_keys()

        try:
            clean = sanitize(body)
        except ValueError as exc:
            self._error(400, str(exc), "invalid_request_error")
            return

        clean.setdefault("model", default_model())
        stream = bool(clean.pop("stream", False))

        try:
            if stream:
                self._stream(clean)
            else:
                self._complete(clean)
            return
        except Exception as exc:
            status = getattr(exc, "status_code", None)
            if status not in (401, 403):
                raise
            # Key rotated between ensure_keys() and the call: refresh and retry once.
            refresh_keys(force=True)
            if stream:
                self._stream(clean)
            else:
                self._complete(clean)

    def _complete(self, body: dict) -> None:
        response = get_client().chat.completions.create(**body)
        self._json(200, response.model_dump())

    def _stream(self, body: dict) -> None:
        chunks = get_client().chat.completions.create(stream=True, **body)

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self._send_cors()
        self.end_headers()

        try:
            try:
                # Kaggle's proxy stamps finish_reason onto every tool-call chunk
                # and closes with a second, empty "stop" chunk. OpenCode's
                # OpenAI-chat adapter treats a tool-call delta that arrives
                # after a chunk that already carried finish_reason as a
                # protocol error and drops the whole step ("received content
                # after the finish reason"). Delay finish_reason to a single
                # synthetic final chunk, like a standard OpenAI-compatible
                # server does.
                template = None
                last_usage = None
                final_finish = None
                saw_tool_call = False
                for chunk in chunks:
                    payload = chunk.model_dump()
                    choices = payload.get("choices") or []
                    if payload.get("usage") is not None:
                        last_usage = payload["usage"]
                    if not choices:
                        continue
                    template = payload
                    for choice in choices:
                        delta = choice.get("delta") or {}
                        if delta.get("tool_calls") or delta.get("function_call"):
                            saw_tool_call = True
                        reason = choice.get("finish_reason")
                        if reason:
                            if reason in ("tool_calls", "function_call"):
                                final_finish = reason
                            elif reason in ("length", "content_filter") or final_finish is None:
                                final_finish = reason
                            choice["finish_reason"] = None
                    self.wfile.write(sse(payload))
                    self.wfile.flush()

                if final_finish is None:
                    final_finish = "tool_calls" if saw_tool_call else "stop"
                final_chunk = {
                    "id": (template or {}).get("id", ""),
                    "object": "chat.completion.chunk",
                    "created": (template or {}).get("created", 0),
                    "model": (template or {}).get("model") or body.get("model", ""),
                    "choices": [
                        {
                            "index": 0,
                            "delta": {},
                            "finish_reason": final_finish,
                            "logprobs": None,
                        }
                    ],
                }
                if last_usage is not None:
                    final_chunk["usage"] = last_usage
                self.wfile.write(sse(final_chunk))
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                return
            except Exception as exc:
                try:
                    self.wfile.write(sse({"error": {"message": error_message(exc), "type": "upstream_error"}}))
                    self.wfile.write(b"data: [DONE]\n\n")
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    pass
        finally:
            # Close the upstream stream even when the client disconnected
            # mid-response, otherwise the httpx connection leaks per abort.
            try:
                chunks.close()
            except Exception:
                pass


# ---------------------------------------------------------------------------
# entry point
# ---------------------------------------------------------------------------

def main() -> int:
    global _verbose

    parser = argparse.ArgumentParser(description="OpenAI-compatible bridge for Kaggle Model Proxy")
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--check", action="store_true", help="Verify keys and models, then exit")
    parser.add_argument("--quota", action="store_true", help="Print Model Proxy quota balances, then exit")
    parser.add_argument("--no-refresh", action="store_true", help="Do not mint keys automatically")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args()
    _verbose = args.verbose

    if args.quota:
        result = fetch_quota(force=True)
        if not result.get("ok"):
            print("ERROR " + result.get("error", "unknown error"))
            return 1
        for b in result["balances"]:
            print(f"{b['period']:8s} used=${b['used']:.2f} remaining=${b['remaining']:.2f} total=${b['total']:.2f} refill={b['refillAt']}")
        return 0

    if args.check:
        if not args.no_refresh:
            result = refresh_keys()
            if result.get("error"):
                print("ERROR " + result["error"])
                return 1
        models = available_models()
        print(f"proxy ok: {not missing_vars()}")
        print(f"expiry:   {os.getenv('MODEL_PROXY_EXPIRY_TIME')}")
        print(f"models:   {len(models)}")
        for model in models:
            print("  " + model)
        return 0

    if not args.no_refresh:
        ensure_keys()

    try:
        server = ThreadingHTTPServer((args.host, args.port), Handler)
    except OSError as exc:
        print(f"cannot listen on {args.host}:{args.port}: {exc}", file=sys.stderr)
        return 1
    server.daemon_threads = True

    print(f"Kaggle Bridge -> http://{args.host}:{args.port}/v1")
    print(f"models: {', '.join(available_models()) or '(none)'}")
    if not (os.getenv("KAGGLE_BRIDGE_KEY") or "").strip():
        print("warning: KAGGLE_BRIDGE_KEY is not set - local request auth is disabled.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
