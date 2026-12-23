"""Database base connection, session management, and schema migrations."""

import asyncio
import logging
import os
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from core.config import secure_file_permissions



DEFAULT_DB_PATH = os.environ.get("DB_PATH", "monitor.db")

# ---------------------------------------------------------------------------
# Schema versioning.
# v1 : unique (supplier_id, source_message_id), new columns, audit log,
#      fingerprint dedup.
# v2 : fingerprint index.
# v3 : intent column (AI-detected buy/sell/neutral).
# v4 : post_number column + backfilled sequential number for published posts.
# v5 : header_word column (AI buyer-framed header tagline). DORMANT since v12 \u2014
#       the header is now admin-supplied custom emoji (see the headers table).
# v6 : skips table + price-aware content fingerprint for dedup.
# v7 : ai_cache table (fingerprint-keyed AI analysis results).
# v8 : suppliers.display_name for friendly labels (IDs stay the matching key).
# v9 : pricing system removed at the application level (columns stay dormant).
# v10: destinations table + forwardings queue (bot-published -> destination groups).
# v11: listings.hold_until + listings.duplicate_of (the dedup quarantine).
# v12: headers table (admin-managed custom-emoji header pool) + listings.header_id.
# v13: received-listing crash recovery (listings.received_at) + post_counter.
# v14: forwarder accounts pool (forward_accounts).
# v15: forwardings.forwarded_by — which forwarder account sent each copy.
# v16: listings.manual_override — admin reopened a skip into manual review.
# v17: listings.photo_refs/grouped_id/published_photo_message_ids (PHOTO-1).
# v18: listings.publish_retry_at — poison-row backoff for approved publishes.
#      (Renumbered from v17 during the #40/#41 rebase: both branches claimed
#      v17. Both blocks below are unconditional + idempotent, so a DB that
#      already carries either flavour of v17 gains the missing columns.)
# ---------------------------------------------------------------------------
# NOTE: user_version reached 11 in production before SCHEMA_VERSION tracked it, so
# the marker here is deliberately bumped PAST every version that has ever been
# written to a real database. Never reuse a number a live DB may already carry.
SCHEMA_VERSION = 18

# Columns added in schema v1 to an existing (v0) listings table.
V1_LISTING_COLUMNS = {
    "platform_name": "TEXT",
    "retry_count": "INTEGER NOT NULL DEFAULT 0",
    "last_error": "TEXT",
    "reviewed_by": "INTEGER",
    "reviewed_at": "TEXT",
    "published_at": "TEXT",
    "fingerprint": "TEXT",
}

_SOURCE_HWM_PREFIX = "src_hwm:"

async def run_async(func: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Run a blocking DB call off the event loop (the one async-DB idiom).

    Writes contend on SQLite's single writer lock; a call that hits
    busy_timeout would otherwise freeze the whole event loop. Every database
    WRITE from async code must go through this helper. WAL-mode reads never
    block on the writer, so read-only lookups may stay synchronous (ASYNC-1).
    """
    return await asyncio.to_thread(func, *args, **kwargs)

def _get_default_db_path() -> str:
    import sys
    db_mod = sys.modules.get('storage.db') or sys.modules.get('db')
    if db_mod is not None and hasattr(db_mod, 'DEFAULT_DB_PATH'):
        return db_mod.DEFAULT_DB_PATH
    return DEFAULT_DB_PATH

def get_db_connection(db_path: Optional[str] = None) -> sqlite3.Connection:
    path = db_path or _get_default_db_path()
    conn = sqlite3.connect(path, timeout=15.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=15000;")
    conn.execute("PRAGMA journal_mode=WAL;")
    # SQLite does NOT enforce foreign keys by default; enable per connection so
    # supplier_id/listing_id references are actually validated (DB-1).
    conn.execute("PRAGMA foreign_keys = ON;")
    if path != ":memory:":
        secure_file_permissions(path)
    return conn

def _commit_with_retry(conn, retries: int = 5, base_delay: float = 0.1) -> None:
    """Commit, retrying briefly on SQLITE_BUSY / database-is-locked errors."""
    for attempt in range(retries):
        try:
            conn.commit()
            return
        except sqlite3.OperationalError:
            if attempt >= retries - 1:
                raise
            time.sleep(base_delay * (attempt + 1))

# ---------------------------------------------------------------------------
# Connection strategy (PERF-1).
# Each db_session() uses a short-lived, per-call connection. Reusing pooled
# connections across await boundaries / threads caused unbounded SELECT hangs
# that stalled the whole asyncio event loop on Windows, so pooling is removed
# in favour of fresh connections with a bounded busy_timeout (a locked DB now
# raises instead of freezing the process).
# ---------------------------------------------------------------------------
@contextmanager
def db_session(db_path: Optional[str] = None, immediate: bool = False):
    """Context manager: opens a fresh connection, commits, and closes."""
    conn = get_db_connection(db_path)
    try:
        if immediate:
            conn.execute("BEGIN IMMEDIATE")
        yield conn
        _commit_with_retry(conn)
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        conn.close()

# ---------------------------------------------------------------------------
# Initialization & migrations
# ---------------------------------------------------------------------------
def init_db(db_path: Optional[str] = None) -> None:
    """Initialize SQLite tables/indexes and migrate an existing schema."""
    with db_session(db_path) as conn:
        cursor = conn.cursor()

        # 1. Suppliers table
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS suppliers (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                channel_username TEXT UNIQUE,
                channel_id INTEGER UNIQUE,
                display_name TEXT,
                active INTEGER NOT NULL DEFAULT 1,
                added_at TEXT NOT NULL
            );
            """
        )

        # 2. Listings table (full schema; old DBs get missing columns migrated)
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS listings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                supplier_id INTEGER,
                source_message_id INTEGER NOT NULL,
                game_name TEXT,
                rank_tier TEXT,
                status TEXT NOT NULL,
                raw_text TEXT,
                clean_text TEXT,
                published_message_id INTEGER,
                post_number INTEGER,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                platform_name TEXT,
                retry_count INTEGER NOT NULL DEFAULT 0,
                last_error TEXT,
                reviewed_by INTEGER,
                reviewed_at TEXT,
                published_at TEXT,
                fingerprint TEXT,
                intent TEXT,
                received_at TEXT,
                manual_override INTEGER NOT NULL DEFAULT 0,
                photo_refs TEXT,
                grouped_id INTEGER,
                published_photo_message_ids TEXT,
                publish_retry_at TEXT,
                FOREIGN KEY(supplier_id) REFERENCES suppliers(id)
            );
            """
        )

        # 3. Blocklist hits table
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS blocklist_hits (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                listing_id INTEGER,
                matched_keyword TEXT NOT NULL,
                FOREIGN KEY(listing_id) REFERENCES listings(id)
            );
            """
        )

        # 4. Audit log
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS audit_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                action TEXT NOT NULL,
                listing_id INTEGER,
                actor_id INTEGER,
                detail TEXT,
                created_at TEXT NOT NULL
            );
            """
        )

        # 5. App settings (key/value) for runtime toggles like the pause switch
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS app_settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            """
        )

        # 6. Skip log â€” every filtered-away message with its reason so the daily
        #    report can break skipped stats down per reason and per supplier.
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS skips (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                supplier_id INTEGER,
                message_id INTEGER,
                reason TEXT NOT NULL,
                raw_text TEXT,
                timestamp TEXT NOT NULL,
                FOREIGN KEY(supplier_id) REFERENCES suppliers(id)
            );
            """
        )

        # 7. AI analysis cache â€” fingerprint-keyed, so the same listing content
        #    is never re-analyzed (edits, restarts, re-deliveries, rephrase sweep).
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS ai_cache (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                fingerprint TEXT NOT NULL UNIQUE,
                analysis_json TEXT NOT NULL,
                model_name TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            """
        )
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_ai_cache_created ON ai_cache(created_at);"
        )

        # 8. Destinations â€” groups/chats that receive forwarded bot publications.
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS destinations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id TEXT NOT NULL UNIQUE,
                title TEXT,
                active INTEGER NOT NULL DEFAULT 1,
                invite_link TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            """
        )

        # 9. Forwardings queue â€” one row per (bot-published message, destination).
        #    UNIQUE(...) makes re-queuing idempotent: publishing bookkeeping or a
        #    restart can never enqueue the same forward twice (DEST-1).
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS forwardings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                listing_id INTEGER,
                published_chat_id TEXT NOT NULL,
                published_message_id INTEGER NOT NULL,
                destination_id INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                error TEXT,
                retry_count INTEGER NOT NULL DEFAULT 0,
                retry_at TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                forwarded_at TEXT,
                destination_message_id INTEGER,
                forwarded_by TEXT,
                UNIQUE(published_chat_id, published_message_id, destination_id)
            );
            """
        )
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_forwardings_pending ON forwardings(status, id);"
        )
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_forwardings_dest ON forwardings(destination_id);"
        )
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_forwardings_listing ON forwardings(listing_id);"
        )

        # 10. Forwarder accounts — multiple Telethon sessions for cascading destination forwarding
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS forward_accounts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_name TEXT NOT NULL UNIQUE,
                phone TEXT,
                username TEXT,
                display_name TEXT,
                active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            """
        )
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_forward_accounts_active ON forward_accounts(active);"
        )

        # Safe indexes on columns present in both v0 and v1 schemas
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_suppliers_channel_id ON suppliers(channel_id);"
        )
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_suppliers_username ON suppliers(channel_username);"
        )
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_listings_supplier_msg ON listings(supplier_id, source_message_id);"
        )
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_listings_status ON listings(status);"
        )
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_listings_created_at ON listings(created_at);"
        )
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_blocklist_listing ON blocklist_hits(listing_id);"
        )
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_audit_listing ON audit_log(listing_id);"
        )
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_skips_reason_ts ON skips(reason, timestamp);"
        )
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_skips_ts ON skips(timestamp);"
        )
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_skips_supplier_ts ON skips(supplier_id, timestamp);"
        )

        _migrate(conn)

def _migrate(conn: sqlite3.Connection) -> None:
    """Migrate older schemas to the current version."""
    cursor = conn.cursor()
    version = cursor.execute("PRAGMA user_version").fetchone()[0]

    if version < 1:
        table_names = {
            r["name"]
            for r in cursor.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        if "listings" in table_names:
            existing_cols = {
                r["name"] for r in cursor.execute("PRAGMA table_info(listings)").fetchall()
            }
            for col, decl in V1_LISTING_COLUMNS.items():
                if col not in existing_cols:
                    cursor.execute(
                        f"ALTER TABLE listings ADD COLUMN {col} {decl}"
                    )

            # Deduplicate any pre-existing duplicates (keep the latest row).
            cursor.execute(
                """
                DELETE FROM listings WHERE id NOT IN (
                    SELECT MAX(id)
                    FROM listings
                    GROUP BY supplier_id, source_message_id
                )
                """
            )

        cursor.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_listings_unique "
            "ON listings(supplier_id, source_message_id)"
        )
        cursor.execute("PRAGMA user_version = 1")

    if version < 2:
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_listings_fingerprint ON listings(fingerprint)"
        )
        cursor.execute("PRAGMA user_version = 2")

    if version < 3:
        table_info = cursor.execute("PRAGMA table_info(listings)").fetchall()
        cols = {r["name"] for r in table_info}
        if "intent" not in cols:
            cursor.execute("ALTER TABLE listings ADD COLUMN intent TEXT")
        cursor.execute("PRAGMA user_version = 3")

    if version < 4:
        table_info = cursor.execute("PRAGMA table_info(listings)").fetchall()
        cols = {r["name"] for r in table_info}
        if "post_number" not in cols:
            cursor.execute("ALTER TABLE listings ADD COLUMN post_number INTEGER")

        # Backfill a sequential number for every already-published post (in
        # publish order), so the admin can reference past posts the same way.
        published = cursor.execute(
            """
            SELECT id FROM listings
            WHERE status = 'published' AND post_number IS NULL
            ORDER BY coalesce(published_at, created_at), id
            """
        ).fetchall()
        for n, row in enumerate(published, start=1):
            cursor.execute(
                "UPDATE listings SET post_number = ? WHERE id = ?",
                (n, row["id"]),
            )
        if published:
            cursor.execute(
                "INSERT OR REPLACE INTO app_settings (key, value, updated_at) "
                "VALUES ('post_seq', ?, ?)",
                (str(len(published)), datetime.now(timezone.utc).isoformat()),
            )
        cursor.execute("PRAGMA user_version = 4")

    if version < 5:
        table_info = cursor.execute("PRAGMA table_info(listings)").fetchall()
        cols = {r["name"] for r in table_info}
        if "header_word" not in cols:
            cursor.execute("ALTER TABLE listings ADD COLUMN header_word TEXT")
        # No backfill â€” NULL falls back to the buyer default header at render.
        cursor.execute("PRAGMA user_version = 5")

    if version < 6:
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS skips (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                supplier_id INTEGER,
                message_id INTEGER,
                reason TEXT NOT NULL,
                raw_text TEXT,
                timestamp TEXT NOT NULL,
                FOREIGN KEY(supplier_id) REFERENCES suppliers(id)
            );
            """
        )
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_skips_reason_ts ON skips(reason, timestamp);"
        )
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_skips_ts ON skips(timestamp);"
        )
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_skips_supplier_ts ON skips(supplier_id, timestamp);"
        )
        cursor.execute("PRAGMA user_version = 6")

    if version < 7:
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS ai_cache (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                fingerprint TEXT NOT NULL UNIQUE,
                analysis_json TEXT NOT NULL,
                model_name TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            """
        )
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_ai_cache_created ON ai_cache(created_at);"
        )
        cursor.execute("PRAGMA user_version = 7")

    if version < 8:
        table_info = cursor.execute("PRAGMA table_info(suppliers)").fetchall()
        cols = {r["name"] for r in table_info}
        if "display_name" not in cols:
            cursor.execute("ALTER TABLE suppliers ADD COLUMN display_name TEXT")
        cursor.execute("PRAGMA user_version = 8")

    if version < 9:
        # PRIC-1: the pricing system is removed at the application level. Source
        # price is still read from the message text transiently for the dedup
        # fingerprint only; no price is stored, computed, or rendered. Legacy
        # columns (listings.original_price/our_price, suppliers.markup_multiplier)
        # are intentionally LEFT in place so existing databases migrate without a
        # risky table rebuild â€” new databases never create them, and no code in
        # the application reads or writes them anymore. Fresh installs created
        # after v8 have no such columns (see CREATE TABLE above).
        cursor.execute("PRAGMA user_version = 9")

    if version < 10:
        # DEST-1: destinations config + the persistent forwarding queue. Pure
        # additive schema â€” existing v9 databases gain two new tables and their
        # indexes; no existing table is touched.
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS destinations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id TEXT NOT NULL UNIQUE,
                title TEXT,
                active INTEGER NOT NULL DEFAULT 1,
                invite_link TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            """
        )
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS forwardings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                listing_id INTEGER,
                published_chat_id TEXT NOT NULL,
                published_message_id INTEGER NOT NULL,
                destination_id INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                error TEXT,
                retry_count INTEGER NOT NULL DEFAULT 0,
                retry_at TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                forwarded_at TEXT,
                UNIQUE(published_chat_id, published_message_id, destination_id)
            );
            """
        )
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_forwardings_pending ON forwardings(status, id);"
        )
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_forwardings_dest ON forwardings(destination_id);"
        )
        cursor.execute("PRAGMA user_version = 10")

    # QUARANTINE: the dedup hold. Purely additive — two nullable columns and
    # one index, no existing row is read, rewritten, or deleted, so this is
    # safe on a live database mid-burst.
    #
    # hold_until  : when the held-listings worker may evaluate this listing.
    # duplicate_of: the listing id that won the dedup race, so every
    #              suppressed twin is traceable to the copy that shipped.
    #
    # RECONCILE (MIGRATION-1): this block deliberately does NOT sit behind
    # `if version < 11`. A production database was found carrying
    # user_version=11 with neither column present, and the old version guard
    # therefore skipped this migration forever: ingest failed on every insert
    # and the held worker crash-looped, with no way for the code to recover.
    # A version marker is not proof of schema state, so the actual columns are
    # inspected on every startup and anything missing is added. The statements
    # are idempotent, so this is a no-op once the schema is correct.
    #
    # user_version is advanced only AFTER the columns exist, so the marker can
    # never lead the schema again.
    _QUARANTINE_COLUMNS = (
        ("hold_until", "TEXT"),
        ("duplicate_of", "INTEGER"),
    )
    _table_info = cursor.execute("PRAGMA table_info(listings)").fetchall()
    if _table_info:  # only reconcile when the table actually exists
        _cols = {r["name"] for r in _table_info}
        for _col, _decl in _QUARANTINE_COLUMNS:
            if _col not in _cols:
                cursor.execute(f"ALTER TABLE listings ADD COLUMN {_col} {_decl}")
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_listings_hold "
            "ON listings(status, hold_until)"
        )
        # The idempotency index insert_listing()'s ON CONFLICT clause depends on.
        # It used to be created only in the `version < 1` block, so a database
        # that had diverged from its version marker would reject every insert
        # with "ON CONFLICT clause does not match any PRIMARY KEY or UNIQUE
        # constraint". Recreated unconditionally for the same reason as the
        # columns above. IF NOT EXISTS makes it free when the index is present.
        cursor.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_listings_unique "
            "ON listings(supplier_id, source_message_id)"
        )
    if version < 11:
        cursor.execute("PRAGMA user_version = 11")

    # HEADERS (v12): the pool of admin-managed custom-emoji headers. Each row is
    # one "WTB" drawn as three custom emoji, stored as the exact glyph Telegram
    # uses (alts) plus their document ids, so a render never has to go back to
    # the API to resolve them. listings.header_id is the STICKY pick: whichever
    # header a listing was assigned is reused by every later render of it
    # (preview, edit, stale-claim recovery), so the admin preview can never
    # disagree with the post that actually shipped.
    #
    # Like the quarantine reconcile above, this runs UNCONDITIONALLY and
    # inspects real schema state rather than trusting the version marker \u2014 a
    # database in the wild was already found carrying user_version=11 with none
    # of the v11 columns (MIGRATION-1), so a bare `if version < 12` guard is
    # not trustworthy here. Every statement is idempotent, so this is a cheap
    # no-op once the schema is correct.
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS headers (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            text TEXT NOT NULL,
            emoji_json TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        """
    )
    _header_table_info = cursor.execute("PRAGMA table_info(listings)").fetchall()
    if _header_table_info:  # only reconcile when the table actually exists
        _header_cols = {r["name"] for r in _header_table_info}
        if "header_id" not in _header_cols:
            cursor.execute("ALTER TABLE listings ADD COLUMN header_id INTEGER")
    _fwd_table_info = cursor.execute("PRAGMA table_info(forwardings)").fetchall()
    if _fwd_table_info:
        _fwd_cols = {r["name"] for r in _fwd_table_info}
        if "destination_message_id" not in _fwd_cols:
            cursor.execute("ALTER TABLE forwardings ADD COLUMN destination_message_id INTEGER")
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_forwardings_listing ON forwardings(listing_id);"
        )
    _dest_table_info = cursor.execute("PRAGMA table_info(destinations)").fetchall()
    if _dest_table_info:
        _dest_cols = {r["name"] for r in _dest_table_info}
        if "invite_link" not in _dest_cols:
            cursor.execute("ALTER TABLE destinations ADD COLUMN invite_link TEXT")
    if version < 12:
        cursor.execute("PRAGMA user_version = 12")

    # v13: Crash recovery for received listings + post_counter persistence
    _v13_listings_info = cursor.execute("PRAGMA table_info(listings)").fetchall()
    if _v13_listings_info:
        _v13_cols = {r["name"] for r in _v13_listings_info}
        if "received_at" not in _v13_cols:
            cursor.execute("ALTER TABLE listings ADD COLUMN received_at TEXT")
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_listings_received_at ON listings(status, received_at);"
            )

    # Initialize post_counter in app_settings from MAX(post_number) or post_seq
    _post_counter_row = cursor.execute(
        "SELECT value FROM app_settings WHERE key = 'post_counter'"
    ).fetchone()
    if not _post_counter_row:
        _cur_max = 0
        if "post_number" in _v13_cols:
            _max_row = cursor.execute(
                "SELECT MAX(post_number) AS mx FROM listings"
            ).fetchone()
            _cur_max = _max_row["mx"] if _max_row and _max_row["mx"] is not None else 0
        _seq_row = cursor.execute(
            "SELECT value FROM app_settings WHERE key = 'post_seq'"
        ).fetchone()
        if _seq_row and _seq_row["value"]:
            try:
                _cur_max = max(int(_cur_max), int(_seq_row["value"]))
            except (ValueError, TypeError):
                pass
        cursor.execute(
            "INSERT INTO app_settings (key, value, updated_at) VALUES ('post_counter', ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (str(_cur_max), datetime.now(timezone.utc).isoformat()),
        )
    if version < 13:
        cursor.execute("PRAGMA user_version = 13")

    # v14: Forwarder accounts pool
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS forward_accounts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_name TEXT NOT NULL UNIQUE,
            phone TEXT,
            username TEXT,
            display_name TEXT,
            active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        """
    )
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_forward_accounts_active ON forward_accounts(active);"
    )
    if version < 14:
        cursor.execute("PRAGMA user_version = 14")

    # v15: forwardings.forwarded_by records WHICH forwarder account sent each
    # forwarded copy (its Telethon session name). SOLD cleanup deletes a copy
    # with the account that sent it: a group member cannot delete another
    # account's message, so deleting every copy with the first pool account
    # left copies behind as soon as the pool had more than one (DEST-ROUTE).
    # Unconditional + idempotent for the same reason as v12: a live database
    # was already found carrying a version marker without the matching columns
    # (MIGRATION-1), so the real schema state decides, not the marker.
    _v15_fwd_info = cursor.execute("PRAGMA table_info(forwardings)").fetchall()
    if _v15_fwd_info:
        _v15_fwd_cols = {r["name"] for r in _v15_fwd_info}
        if "forwarded_by" not in _v15_fwd_cols:
            cursor.execute("ALTER TABLE forwardings ADD COLUMN forwarded_by TEXT")
    if version < 15:
        cursor.execute("PRAGMA user_version = 15")

    # v16: manual_override — admin explicitly sent a skipped listing back to
    # manual review. That human decision overrides duplicate-content dedup at
    # publish time (the once-only publish claim still applies). Unconditional
    # + idempotent, same MIGRATION-1 reasoning as v12/v15.
    _v16_listings_info = cursor.execute("PRAGMA table_info(listings)").fetchall()
    if _v16_listings_info:
        _v16_cols = {r["name"] for r in _v16_listings_info}
        if "manual_override" not in _v16_cols:
            cursor.execute(
                "ALTER TABLE listings ADD COLUMN manual_override INTEGER NOT NULL DEFAULT 0"
            )
    if version < 16:
        cursor.execute("PRAGMA user_version = 16")

    # v17: PHOTO-1 — photo listings route to manual review and publish with
    # their photo. photo_refs is a JSON list of Telegram media references
    # (id/access_hash/file_reference/source_message_id per photo; no bytes
    # on disk), grouped_id is the album id siblings are absorbed by, and
    # published_photo_message_ids records the extra album/photo message ids
    # of a published post so forwarding + SOLD cleanup cover every copy.
    # Unconditional + idempotent, same MIGRATION-1 reasoning as v12/v15/v16.
    _v17_listings_info = cursor.execute("PRAGMA table_info(listings)").fetchall()
    if _v17_listings_info:
        _v17_cols = {r["name"] for r in _v17_listings_info}
        for _col in ("photo_refs", "grouped_id", "published_photo_message_ids"):
            if _col not in _v17_cols:
                _decl = "INTEGER" if _col == "grouped_id" else "TEXT"
                cursor.execute(f"ALTER TABLE listings ADD COLUMN {_col} {_decl}")
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_listings_grouped "
            "ON listings(supplier_id, grouped_id)"
        )
    if version < 17:
        cursor.execute("PRAGMA user_version = 17")

    # v18: listings.publish_retry_at — when a failed approved publish may be
    # retried. One poison approved row used to raise inside the worker loop
    # every second and stall every listing behind it; now failures back off
    # exponentially and quarantine after a bounded number of attempts.
    # (Originally v17 on feat/forwarding-reliability; renumbered because
    # PHOTO-1 took v17 on main. Unconditional + idempotent, so a DB already
    # at either v17 flavour — photos-only or retry-only — upgrades safely.)
    _v18_listings_info = cursor.execute("PRAGMA table_info(listings)").fetchall()
    if _v18_listings_info:
        _v18_cols = {r["name"] for r in _v18_listings_info}
        if "publish_retry_at" not in _v18_cols:
            cursor.execute("ALTER TABLE listings ADD COLUMN publish_retry_at TEXT")
    if version < 18:
        cursor.execute("PRAGMA user_version = 18")

# Schema objects the running code depends on. Used by verify_schema() so a
# diverged database is reported loudly at startup instead of failing later
# inside a worker, where the traceback is easy to miss.
_REQUIRED_LISTINGS_COLUMNS = (
    "hold_until", "duplicate_of", "header_id", "received_at", "manual_override",
    "photo_refs", "grouped_id", "published_photo_message_ids", "publish_retry_at",
)

def verify_schema(db_path: str = None) -> list:
    """Return the list of required columns missing from `listings` (empty = ok).

    Read-only. Does not raise on a missing file or table so it is safe to call
    straight after init_db() in the startup path.
    """
    path = db_path or _get_default_db_path()
    try:
        with db_session(path) as conn:
            rows = conn.execute("PRAGMA table_info(listings)").fetchall()
            if not rows:
                return list(_REQUIRED_LISTINGS_COLUMNS)
            cols = {r["name"] for r in rows}
            return [c for c in _REQUIRED_LISTINGS_COLUMNS if c not in cols]
    except sqlite3.Error:
        return list(_REQUIRED_LISTINGS_COLUMNS)

# ---------------------------------------------------------------------------
# Suppliers
# ---------------------------------------------------------------------------
def is_numeric_identifier(value: Optional[str]) -> bool:
    """True if the value looks like a numeric Telegram chat id (e.g. -1003340459479)."""
    v = (value or "").strip()
    return bool(v) and v.lstrip("-").isdigit()

# ---------------------------------------------------------------------------
# Canonical chat-id form
#
# Telegram has two equivalent ids for the same chat:
#   * bare form  (entity.id)  -> channels: 4331866910
#   * marked form             -> channels: -1004331866910
# event.chat_id / telethon.utils.get_peer_id() ALWAYS report the marked form,
# so every channel_id persisted MUST be the marked form. Storing entity.id (bare)
# silently breaks resolve_supplier_for_event() matching for those suppliers.
# ---------------------------------------------------------------------------
TELEGRAM_CHANNEL_MARK = 1000000000000

def normalize_channel_id(value: Any) -> Optional[int]:
    """Return the canonical marked chat id for storage/matching.

    Accepts an int (bare or marked), a numeric string, or a Telethon entity / peer
    object. Idempotent: already-marked ids pass through unchanged; bare channel
    ids are re-marked with the -100 prefix Telethon events report.
    """
    if value is None:
        return None
    if isinstance(value, str):
        raw = (value or "").strip()
        if not is_numeric_identifier(raw):
            return None
        value = int(raw)
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        if value < 0:
            return value
        return -(TELEGRAM_CHANNEL_MARK + value)
    # Telethon entity / peer -> the authoritative marked form
    try:
        from telethon import utils

        return int(utils.get_peer_id(value))
    except Exception:
        bare = getattr(value, "id", None)
        if bare is None:
            return None
        return normalize_channel_id(int(bare))

def to_peer_reference(chat_id: Any) -> Any:
    """Convert a stored chat/channel reference to the type expected by Telethon.

    Telethon expects integer IDs as `int` (bare or -100 marked) so it can look
    them up in its session entity cache. Passing numeric strings (e.g. '-1004444128274')
    causes Telethon to attempt username/phone string lookup and fail with
    'Cannot find any entity corresponding to ...'. Public usernames ('@handle')
    remain strings.
    """
    if chat_id is None:
        return None
    if isinstance(chat_id, int):
        return chat_id
    if isinstance(chat_id, str):
        s = chat_id.strip()
        if is_numeric_identifier(s):
            return int(s)
        return s
    return chat_id


def backup_database(
    db_path: Optional[str] = None,
    backup_dir: str = "backups",
    retention_days: int = 7,
) -> Optional[str]:
    """Perform a zero-downtime point-in-time online backup of SQLite database.

    Creates timestamped copies in `backup_dir` using SQLite's backup API and
    prunes backups older than `retention_days`. Returns destination path on success.
    """
    path = db_path or _get_default_db_path()
    if not os.path.exists(path):
        return None
    try:
        os.makedirs(backup_dir, exist_ok=True)
        timestamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        dest_filename = f"monitor_backup_{timestamp}.db"
        dest_path = os.path.join(backup_dir, dest_filename)

        with sqlite3.connect(path) as src_conn:
            with sqlite3.connect(dest_path) as dst_conn:
                src_conn.backup(dst_conn, pages=100)
        secure_file_permissions(dest_path)

        if retention_days > 0:
            cutoff = time.time() - (retention_days * 86400)
            for fname in os.listdir(backup_dir):
                if fname.startswith("monitor_backup_") and fname.endswith(".db"):
                    fpath = os.path.join(backup_dir, fname)
                    try:
                        if os.path.getmtime(fpath) < cutoff:
                            os.remove(fpath)
                    except OSError:
                        pass
        return dest_path
    except Exception as exc:
        logging.getLogger("db").error("Database backup failed: %s", exc)
        return None


