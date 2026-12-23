"""Hermetic test environment.

The deploy script runs the suite on the production box, where a real
``.env`` sits next to the code. ``main``/``admin_bot`` call
``load_dotenv()`` at import, so ambient production settings used to leak
into tests: configured forwarder sessions made ``_drain_forward_queue``
defer every row (no healthy pool in tests), and live AI keys made the
edit-gate tests call the real provider. CI has no ``.env``, so it stayed
green while deploys failed.

Pin every known setting to its code default BEFORE any test module (and
therefore any app module) is imported. ``load_dotenv()`` does not
override variables already present in the environment, so the production
``.env`` can no longer change test behaviour. Tests that need a specific
value still set it themselves.
"""

import os as _os

try:
    from core.config import Settings as _Settings
except Exception:  # pragma: no cover - config import must not break tests
    _Settings = None

if _Settings is not None:
    for _field in _Settings.model_fields.values():
        _alias = _field.alias
        if not _alias:
            continue
        _default = _field.default
        # SecretStr defaults must become empty, never their repr.
        _value = "" if hasattr(_default, "get_secret_value") else str(_default)
        _os.environ[_alias] = _value

# Legacy aliases read directly from the environment (not in Settings).
for _legacy in ("ADMIN_ID", "ADMIN_CHAT_ID"):
    _os.environ[_legacy] = ""
