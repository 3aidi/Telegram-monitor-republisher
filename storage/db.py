"""Database layer for Telegram Monitor & Republisher using SQLite.

This module serves as the primary facade, re-exporting domain repositories:
- storage.repositories.base (Connection, sessions, and schema management)
- storage.repositories.suppliers (Suppliers and source channels)
- storage.repositories.listings (Listings lifecycle, quarantine, dedup, and publish claims)
- storage.repositories.destinations (Destinations and forwarding queue)
- storage.repositories.headers (Custom emoji headers pool)
- storage.repositories.audit (Audit logs, skips, settings, and cache)
"""

from storage.repositories.base import *  # noqa: F401, F403
from storage.repositories.audit import *  # noqa: F401, F403
from storage.repositories.suppliers import *  # noqa: F401, F403
from storage.repositories.headers import *  # noqa: F401, F403
from storage.repositories.destinations import *  # noqa: F401, F403
from storage.repositories.listings import *  # noqa: F401, F403
from storage.repositories.forward_accounts import *  # noqa: F401, F403

# Explicitly re-export module-private migration entrypoint used by tests
from storage.repositories.base import _migrate  # noqa: F401
