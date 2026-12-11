"""Loaded automatically by Python at startup (installed inside the app venv).

Relaxes Python 3.13+ strict X.509 checks so TLS-inspection roots without a
keyUsage extension (e.g. NetFree) keep working. See netfix.py.
"""

try:
    from netfix import apply
except Exception:  # pragma: no cover - never break interpreter startup
    apply = None

if apply is not None:
    try:
        apply()
    except Exception:  # pragma: no cover
        pass
