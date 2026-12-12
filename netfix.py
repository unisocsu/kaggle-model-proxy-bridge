"""TLS compatibility for Python 3.13+ behind SSL-inspection proxies.

Python 3.13 enables ``ssl.VERIFY_X509_STRICT`` by default. Filters such as
NetFree inject a root CA that has no ``keyUsage`` extension, so every HTTPS
call fails with::

    CERTIFICATE_VERIFY_FAILED: CA cert does not include key usage extension

``apply()`` clears that single strict flag on the contexts used by urllib3
(kaggle CLI / requests) and httpx (openai SDK).  The chain, hostname and
expiry are still verified - only the RFC 5280 profile check is relaxed,
exactly like Python 3.12 behaved.
"""

from __future__ import annotations

import os
import ssl
import sys

_applied = False


def _relax(context: ssl.SSLContext) -> ssl.SSLContext:
    strict = getattr(ssl, "VERIFY_X509_STRICT", 0)
    if strict:
        try:
            context.verify_flags &= ~strict
        except (AttributeError, ValueError):
            pass
    return context


def _patch(module, attribute: str) -> None:
    original = getattr(module, attribute, None)
    if original is None:
        return

    def wrapper(*args, **kwargs):
        return _relax(original(*args, **kwargs))

    wrapper.__doc__ = getattr(original, "__doc__", None)
    wrapper.__name__ = getattr(original, "__name__", attribute)

    # Importing urllib3.util.ssl_ loads urllib3/__init__, which already binds
    # create_urllib3_context inside urllib3.connection. Replace every loaded
    # reference, not just the definition module.
    for loaded in list(sys.modules.values()):
        if loaded is None:
            continue
        try:
            if getattr(loaded, attribute, None) is original:
                setattr(loaded, attribute, wrapper)
        except Exception:
            continue


def _mode() -> str:
    return (os.getenv("KAGGLE_BRIDGE_TLS_RELAX") or "auto").strip().lower()


def apply() -> bool:
    """Patch TLS defaults once. Returns True when the fix is active.

    ``KAGGLE_BRIDGE_TLS_RELAX`` controls the behaviour:

    * ``auto`` (default) - relax only when the strict X.509 flag is on
      (Python 3.13+), which is exactly when an inspecting root without
      ``keyUsage`` would break;
    * ``0`` / ``off`` - never relax, keep stock TLS verification;
    * ``1`` / ``on`` - force the relaxation even on older Pythons.
    """
    global _applied
    if _applied:
        return True

    mode = _mode()
    if mode in ("0", "off", "false", "no"):
        _applied = True
        return False

    strict = getattr(ssl, "VERIFY_X509_STRICT", 0)
    if not strict:
        _applied = True
        return False

    forced = mode in ("1", "on", "true", "yes", "force")
    if not forced:
        try:
            needs_fix = bool(ssl.create_default_context().verify_flags & strict)
        except Exception:
            needs_fix = False
        if not needs_fix:
            _applied = True
            return False

    _patch(ssl, "create_default_context")

    try:
        import urllib3.util.ssl_ as urllib3_ssl

        _patch(urllib3_ssl, "create_urllib3_context")
    except Exception:
        pass

    for module_name in ("httpx", "httpx2"):
        try:
            module = __import__(module_name)
            _patch(module, "create_ssl_context")
        except Exception:
            pass

    # httpcore builds its context directly on non-Windows platforms.
    for module_name in ("httpcore", "httpcore2"):
        try:
            import importlib

            module = importlib.import_module(module_name + "._ssl")
            _patch(module, "default_ssl_context")
        except Exception:
            pass

    _applied = True
    return True
