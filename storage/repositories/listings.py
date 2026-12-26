"""Listings lifecycle, quarantine, deduplication, and publishing claims repository."""

import hashlib
import json
import os
import re
import unicodedata
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List, Optional, Tuple


from .base import db_session, _SOURCE_HWM_PREFIX
from core.config import get_float_env, get_int_env

# ---------------------------------------------------------------------------
# Fingerprinting (canonical, shared between store + dedup lookup)
# ---------------------------------------------------------------------------
# REJECT-MEM: how long an admin rejection/skip keeps blocking the same fingerprint.
# Separate from (and much shorter than) the publish dedup window, because a
# rejection is a judgement call about ONE post, not a standing statement that
# the content is worthless for a whole day. Overridable via REJECT_MEMORY_MINUTES.
_REJECT_MEMORY_MINUTES = get_int_env("REJECT_MEMORY_MINUTES", 180)
_REJECT_DEDUP_STATUSES = ("rejected", "skipped_admin")

# PENDING-MAX-AGE: Maximum lifetime for pending approval / review listings (in hours).
# Listings older than this threshold are auto-expired to 'skipped_expired' so they
# do not linger in the review queue indefinitely.
PENDING_MAX_AGE_HOURS: float = get_float_env("PENDING_MAX_AGE_HOURS", 4)

# QUARANTINE: statuses that represent a listing the system is actively holding
# or has decided about. A held listing blocks nothing on its own — only the
# atomic claim turns 'held' into a decision — but it must be in this set so a
# twin arriving during the hold window is visible to the claim's NOT EXISTS.
_ACTIVE_DEDUP_STATUSES = (
    "held",
    "claimed",
    "publishing",
    "published",
    "pending_approval",
    "pending_review",
    "approved",
)

DEDUP_IGNORE_PRICE = os.environ.get("DEDUP_IGNORE_PRICE", "1").strip().lower() in ("1", "true", "yes")

def make_listing_fingerprint(
    clean_text: str,
    price: Optional[float] = None,
    platform: Optional[str] = None,
    ignore_price: Optional[bool] = None,
) -> str:
    """Hash of the normalized listing content.

    When DEDUP_IGNORE_PRICE=1 (default), price is omitted and numbers that look
    like prices are removed so re-posts with changed prices or formatting are
    recognized as duplicates. When DEDUP_IGNORE_PRICE=0, price is folded in.
    """
    if ignore_price is None:
        should_ignore = os.environ.get("DEDUP_IGNORE_PRICE", "1").strip().lower() in ("1", "true", "yes")
    else:
        should_ignore = ignore_price
    norm = unicodedata.normalize("NFKC", (clean_text or "").strip().lower())
    # DEDUP-FN: collapse the punctuation variants that are visually identical to
    # readers — em/en/2-em dashes and the minus sign become '-', smart quotes
    # become straight ASCII, non-breaking spaces fold to a space.
    norm = norm.replace("\u2212", "-").replace("--", "-")
    norm = norm.replace("\u2018", "'").replace("\u2019", "'")
    norm = norm.replace("\u201c", '"').replace("\u201d", '"')
    norm = re.sub(r"[\s\u00a0]+", " ", norm)

    if should_ignore:
        # Lowercased, whitespace and punctuation collapsed, numbers that look like prices removed
        norm = re.sub(r"(?:[\$€£]|usd|usdt|eur)\s*\d+[\d.,]*", "", norm, flags=re.IGNORECASE)
        norm = re.sub(r"\d+[\d.,]*\s*(?:[\$€£]|usd|usdt|eur)\b", "", norm, flags=re.IGNORECASE)
        norm = re.sub(r"\b(?:price|rate|cost|budget)\s*[:=]?\s*\d+[\d.,]*", "", norm, flags=re.IGNORECASE)
        norm = re.sub(r"[^\w\s]", " ", norm)
        norm = re.sub(r"\s+", " ", norm).strip()
        if platform:
            norm = f"{platform.strip().lower()} {norm}"
    else:
        if price is not None:
            norm = f"{norm} | {price:g}"
    return hashlib.sha1(norm.encode("utf-8")).hexdigest()

# ---------------------------------------------------------------------------
# Listings
# ---------------------------------------------------------------------------
def insert_listing(
    supplier_id: Optional[int],
    source_message_id: int,
    game_name: Optional[str],
    rank_tier: Optional[str],
    status: str,
    raw_text: str,
    clean_text: str,
    published_message_id: Optional[int] = None,
    published_chat_id: Optional[str] = None,
    fingerprint: Optional[str] = None,
    hold_until: Optional[str] = None,
    photo_refs: Optional[str] = None,
    grouped_id: Optional[int] = None,
    db_path: Optional[str] = None,
) -> int:
    """Insert a captured listing record (idempotent per supplier+message).

    ``fingerprint`` must be set at insert time (CONC-2 race fix): the dedup
    query reads it from the DB, so writing it later left a window in which two
    identical concurrent messages could both pass the duplicate check.

    ``hold_until`` (QUARANTINE) marks the row as one the held-listings worker
    must wait for before evaluating. It is stored rather than kept in memory so
    a restart cannot lose the hold and re-introduce the publish-before-twins-
    arrive race.
    """
    now_iso = datetime.now(timezone.utc).isoformat()
    with db_session(db_path) as conn:
        cursor = conn.cursor()
        cursor.execute(
            """
            INSERT INTO listings (
                supplier_id, source_message_id, game_name, rank_tier,
                status, raw_text, clean_text,
                fingerprint, published_message_id, published_chat_id,
                created_at, updated_at, hold_until, photo_refs, grouped_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(supplier_id, source_message_id) DO NOTHING
            """,
            (
                supplier_id,
                source_message_id,
                game_name,
                rank_tier,
                status,
                raw_text,
                clean_text,
                fingerprint,
                published_message_id,
                published_chat_id,
                now_iso,
                now_iso,
                hold_until,
                photo_refs,
                grouped_id,
            ),
        )
        row = cursor.execute(
            "SELECT id FROM listings WHERE supplier_id = ? AND source_message_id = ?",
            (supplier_id, source_message_id),
        ).fetchone()
        return row["id"] if row else cursor.lastrowid

def update_listing_status(
    listing_id: int,
    status: str,
    published_message_id: Optional[int] = None,
    post_number: Optional[int] = None,
    db_path: Optional[str] = None,
    published_chat_id: Optional[str] = None,
) -> None:
    """Update listing status, and optionally the published post identity.

    ``published_chat_id`` (F1) pins WHICH channel the post went to, so Sold /
    Edit / View keep addressing the original channel after the main channel
    changes. When a caller records a published message without naming the
    channel, the currently configured main channel is captured — that is
    the channel it just published to.
    """
    now_iso = datetime.now(timezone.utc).isoformat()
    with db_session(db_path) as conn:
        # published_at is stamped when transitioning to a published state.
        publish_ts = None
        if status == "published":
            publish_ts = now_iso
            if published_message_id is not None and not published_chat_id:
                row = conn.execute(
                    "SELECT value FROM app_settings WHERE key = 'dest_channel'"
                ).fetchone()
                if row and (row["value"] or "").strip():
                    published_chat_id = row["value"].strip()
                else:
                    published_chat_id = (
                        os.environ.get("DEST_CHANNEL", "") or ""
                    ).strip() or None
        conn.execute(
            """
            UPDATE listings
            SET status = ?,
                published_message_id = coalesce(?, published_message_id),
                published_chat_id = coalesce(?, published_chat_id),
                post_number = coalesce(?, post_number),
                published_at = coalesce(?, published_at),
                updated_at = ?
            WHERE id = ?
            """,
            (
                status, published_message_id, published_chat_id, post_number,
                publish_ts, now_iso, listing_id,
            ),
        )


def touch_publish_claim(
    listing_id: int, db_path: Optional[str] = None
) -> bool:
    """Heartbeat a 'publishing' claim (F6).

    A publish can sleep in FloodWait far longer than the stale-claim grace;
    the owner touches ``updated_at`` periodically so recovery only ever
    reclaims claims whose owner actually died.
    """
    now_iso = datetime.now(timezone.utc).isoformat()
    with db_session(db_path) as conn:
        cur = conn.execute(
            "UPDATE listings SET updated_at = ? "
            "WHERE id = ? AND status = 'publishing'",
            (now_iso, listing_id),
        )
        return cur.rowcount > 0

def send_to_manual_review(
    listing_id: int, db_path: Optional[str] = None
) -> None:
    """Move a listing to pending_approval as an explicit human override.

    Sets manual_override so the publish-time duplicate gates let it through:
    the admin already saw it was skipped (e.g. as a duplicate) and chose to
    review/approve it anyway. The once-only publish claim still prevents
    double-publishing the same row.
    """
    now_iso = datetime.now(timezone.utc).isoformat()
    with db_session(db_path) as conn:
        # Only skipped rows may be resurrected: a stale button on a
        # published/sold/pending row must not move it back to the queue.
        # created_at refreshes so a reopened old skip does not instantly
        # expire again under the pending max-age sweep.
        conn.execute(
            "UPDATE listings SET status = 'pending_approval', manual_override = 1, "
            "duplicate_of = NULL, created_at = ?, updated_at = ? "
            "WHERE id = ? AND status LIKE 'skipped%'",
            (now_iso, now_iso, listing_id),
        )

def update_listing_content(
    listing_id: int,
    clean_text: str,
    rank_tier: Optional[str] = None,
    db_path: Optional[str] = None,
) -> None:
    """Update content when source message is edited."""
    now_iso = datetime.now(timezone.utc).isoformat()
    with db_session(db_path) as conn:
        conn.execute(
            """
            UPDATE listings
            SET clean_text = ?,
                rank_tier = coalesce(?, rank_tier),
                updated_at = ?
            WHERE id = ?
            """,
            (clean_text, rank_tier, now_iso, listing_id),
        )

def update_listing_fields(
    listing_id: int,
    platform_name: Optional[str] = None,
    intent: Optional[str] = None,
    header_id: Optional[int] = None,
    db_path: Optional[str] = None,
) -> None:
    """Persist parsed listing fields (platform) and the assigned header.

    ``header_id`` is the sticky custom-emoji header chosen for this listing (see
    resolve_header_for_listing). Every argument is coalesce()'d so a caller that
    only knows one field can never clobber the others.
    """
    now_iso = datetime.now(timezone.utc).isoformat()
    with db_session(db_path) as conn:
        conn.execute(
            """
            UPDATE listings
            SET platform_name = coalesce(?, platform_name),
                intent = coalesce(?, intent),
                header_id = coalesce(?, header_id),
                updated_at = ?
            WHERE id = ?
            """,
            (platform_name, intent, header_id, now_iso, listing_id),
        )

def set_listing_fingerprint(
    listing_id: int,
    clean_text: str,
    price: Optional[float] = None,
    platform: Optional[str] = None,
    db_path: Optional[str] = None,
) -> None:
    """Store the content dedup fingerprint."""
    with db_session(db_path) as conn:
        if platform is None:
            r = conn.execute("SELECT platform_name FROM listings WHERE id = ?", (listing_id,)).fetchone()
            if r:
                platform = r["platform_name"]
        fingerprint = make_listing_fingerprint(clean_text, price=price, platform=platform)
        conn.execute(
            "UPDATE listings SET fingerprint = ? WHERE id = ?",
            (fingerprint, listing_id),
        )

def update_listing_raw_text(
    listing_id: int, raw_text: str, db_path: Optional[str] = None
) -> None:
    """Update raw_text and updated_at for an edited listing."""
    now_iso = datetime.now(timezone.utc).isoformat()
    with db_session(db_path) as conn:
        conn.execute(
            "UPDATE listings SET raw_text = ?, updated_at = ? WHERE id = ?",
            (raw_text, now_iso, listing_id),
        )

def mark_listing_failed(
    listing_id: int, error_message: str, db_path: Optional[str] = None
) -> None:
    """Move a listing to the failed/DLQ state and record the error."""
    now_iso = datetime.now(timezone.utc).isoformat()
    with db_session(db_path) as conn:
        conn.execute(
            """
            UPDATE listings
            SET status = 'failed',
                last_error = ?,
                retry_count = retry_count + 1,
                updated_at = ?
            WHERE id = ?
            """,
            ((error_message or "")[:500], now_iso, listing_id),
        )

def record_approved_publish_failure(
    listing_id: int,
    error_message: str,
    max_attempts: int = 5,
    base_seconds: int = 30,
    cap_seconds: int = 3600,
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Bounded retry/backoff for one approved listing that failed to publish.

    Increments the attempt count and either returns the row to 'approved'
    with an exponential ``publish_retry_at`` backoff (30s, 60s, 120s, ...
    capped), or — once ``max_attempts`` is reached — quarantines it in the
    terminal 'failed' queue so it can never stall the publish queue again.
    Rows that already published or left the approved/publishing states are
    untouched. Returns ``{recorded, attempts, quarantined, retry_at}``.
    """
    now = datetime.now(timezone.utc)
    now_iso = now.isoformat()
    with db_session(db_path) as conn:
        row = conn.execute(
            "SELECT status, retry_count, published_message_id FROM listings WHERE id = ?",
            (listing_id,),
        ).fetchone()
        if (
            row is None
            or row["published_message_id"] is not None
            or row["status"] not in ("approved", "publishing")
        ):
            return {
                "recorded": False,
                "attempts": int(row["retry_count"]) if row else 0,
                "quarantined": False,
                "retry_at": None,
            }
        attempts = int(row["retry_count"] or 0) + 1
        quarantined = attempts >= max(1, int(max_attempts))
        if quarantined:
            retry_at = None
            status = "failed"
            last_error = (
                f"quarantined after {attempts} publish attempts: {error_message or ''}"
            )[:500]
        else:
            delay = min(
                max(1, int(base_seconds)) * (2 ** (attempts - 1)),
                max(1, int(cap_seconds)),
            )
            retry_at = (now + timedelta(seconds=delay)).isoformat()
            status = "approved"
            last_error = (error_message or "")[:500]
        cur = conn.execute(
            """
            UPDATE listings
            SET status = ?, retry_count = ?, last_error = ?,
                publish_retry_at = ?, updated_at = ?
            WHERE id = ? AND status IN ('approved', 'publishing')
              AND published_message_id IS NULL
            """,
            (status, attempts, last_error, retry_at, now_iso, listing_id),
        )
        return {
            "recorded": cur.rowcount > 0,
            "attempts": attempts,
            "quarantined": quarantined and cur.rowcount > 0,
            "retry_at": retry_at,
        }

def get_listing_by_source(
    supplier_id: Optional[int],
    source_message_id: int,
    db_path: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Retrieve existing listing by supplier_id and source_message_id."""
    with db_session(db_path) as conn:
        if supplier_id is not None:
            row = conn.execute(
                "SELECT * FROM listings WHERE supplier_id = ? AND source_message_id = ?",
                (supplier_id, source_message_id),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT * FROM listings WHERE source_message_id = ?",
                (source_message_id,),
            ).fetchone()
        return dict(row) if row else None

def get_listing_by_id(
    listing_id: int, db_path: Optional[str] = None
) -> Optional[Dict[str, Any]]:
    query = """
        SELECT l.*, s.channel_username as supplier_username,
               s.channel_id as supplier_channel_id,
               s.display_name as supplier_display_name
        FROM listings l
        LEFT JOIN suppliers s ON l.supplier_id = s.id
        WHERE l.id = ?
    """
    with db_session(db_path) as conn:
        row = conn.execute(query, (listing_id,)).fetchone()
        return dict(row) if row else None

def get_listing_by_grouped(
    supplier_id: Optional[int],
    grouped_id: int,
    db_path: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """The listing an album belongs to (PHOTO-1), oldest first, or None.

    Album items arrive as separate messages sharing ``grouped_id``; the
    first one creates the listing and every sibling is absorbed into it, so
    this lookup is how ingest finds the row to attach the next photo to.
    """
    if grouped_id is None:
        return None
    with db_session(db_path) as conn:
        row = conn.execute(
            "SELECT * FROM listings WHERE supplier_id IS ? AND grouped_id = ? "
            "ORDER BY id ASC LIMIT 1",
            (supplier_id, grouped_id),
        ).fetchone()
        return dict(row) if row else None


def append_listing_photo_ref(
    listing_id: int, ref: dict, db_path: Optional[str] = None
) -> bool:
    """Attach one album photo reference to a listing (idempotent).

    Dedupes on (kind, id, source_message_id) so a re-delivered album item
    or a backfill re-ingest never stores the same photo twice. Returns
    True when the ref was newly added.
    """
    now_iso = datetime.now(timezone.utc).isoformat()
    with db_session(db_path, immediate=True) as conn:
        row = conn.execute(
            "SELECT photo_refs FROM listings WHERE id = ?", (listing_id,)
        ).fetchone()
        if row is None:
            return False
        try:
            refs = json.loads(row["photo_refs"]) if row["photo_refs"] else []
        except (TypeError, ValueError):
            refs = []
        if not isinstance(refs, list):
            refs = []
        key = (ref.get("kind"), ref.get("id"), ref.get("source_message_id"))
        if any(
            (r.get("kind"), r.get("id"), r.get("source_message_id")) == key
            for r in refs
            if isinstance(r, dict)
        ):
            return False
        refs.append(ref)
        conn.execute(
            "UPDATE listings SET photo_refs = ?, updated_at = ? WHERE id = ?",
            (json.dumps(refs), now_iso, listing_id),
        )
        return True


def set_listing_photo_refs(
    listing_id: int,
    photo_refs: Optional[str],
    grouped_id: Optional[int] = None,
    db_path: Optional[str] = None,
) -> None:
    """Replace a listing's photo references (source edit added a photo)."""
    now_iso = datetime.now(timezone.utc).isoformat()
    with db_session(db_path) as conn:
        conn.execute(
            "UPDATE listings SET photo_refs = ?, "
            "grouped_id = coalesce(?, grouped_id), updated_at = ? WHERE id = ?",
            (photo_refs, grouped_id, now_iso, listing_id),
        )


def set_published_photo_message_ids(
    listing_id: int,
    message_ids: List[int],
    db_path: Optional[str] = None,
) -> None:
    """Record the extra album/photo message ids of a published post.

    Forwarding and SOLD cleanup iterate these alongside
    ``published_message_id`` so every copy of a photo post is covered.
    """
    now_iso = datetime.now(timezone.utc).isoformat()
    with db_session(db_path) as conn:
        conn.execute(
            "UPDATE listings SET published_photo_message_ids = ?, "
            "updated_at = ? WHERE id = ?",
            (json.dumps([int(i) for i in message_ids]) if message_ids else None,
             now_iso, listing_id),
        )


def add_published_photo_message_ids(
    listing_id: int,
    message_ids: List[int],
    db_path: Optional[str] = None,
) -> List[int]:
    """Merge extra photo ids into the stored set, incrementally (F27).

    Called the moment an overflow/album send lands — before the text post
    exists — so a crash in between still knows exactly which photo messages
    are on the channel (forwarding/SOLD/cleanup can cover them, and a retry
    never re-sends them). Returns the full stored set, order preserved.
    """
    now_iso = datetime.now(timezone.utc).isoformat()
    with db_session(db_path, immediate=True) as conn:
        row = conn.execute(
            "SELECT published_photo_message_ids FROM listings WHERE id = ?",
            (listing_id,),
        ).fetchone()
        existing = get_published_photo_message_ids(
            {"published_photo_message_ids": row[0]} if row else None
        )
        merged = list(existing)
        for mid in message_ids or []:
            try:
                mid = int(mid)
            except (TypeError, ValueError):
                continue
            if mid not in merged:
                merged.append(mid)
        conn.execute(
            "UPDATE listings SET published_photo_message_ids = ?, "
            "updated_at = ? WHERE id = ?",
            (json.dumps(merged) if merged else None, now_iso, listing_id),
        )
        return merged


def get_published_photo_message_ids(
    listing: Optional[Dict[str, Any]],
) -> List[int]:
    """Extra published photo message ids stored on a listing row."""
    if not listing:
        return []
    raw = listing.get("published_photo_message_ids")
    if not raw:
        return []
    try:
        ids = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        return []
    if not isinstance(ids, list):
        return []
    out = []
    for i in ids:
        try:
            out.append(int(i))
        except (TypeError, ValueError):
            continue
    return out


def get_post_by_number(
    post_number: int, db_path: Optional[str] = None
) -> Optional[Dict[str, Any]]:
    """Fetch a published or sold post by its sequential post number, joined with its supplier."""
    query = """
        SELECT l.*, s.channel_username as supplier_username,
               s.channel_id as supplier_channel_id,
               s.display_name as supplier_display_name
        FROM listings l
        LEFT JOIN suppliers s ON l.supplier_id = s.id
        WHERE l.status IN ('published', 'sold')
          AND l.published_message_id IS NOT NULL
          AND l.post_number = ?
    """
    with db_session(db_path) as conn:
        row = conn.execute(query, (post_number,)).fetchone()
        return dict(row) if row else None

def get_last_source_message_id(
    supplier_id: Optional[int], db_path: Optional[str] = None
) -> int:
    """Highest source message id already recorded for a supplier (for backfill).

    Also consults the high-water mark saved by purge_expired_data(): once old
    listings are deleted, MAX(source_message_id) alone would fall back to 0 and
    the backfill sweep would re-ingest (and re-publish) old history."""
    if supplier_id is None:
        return 0
    with db_session(db_path) as conn:
        row = conn.execute(
            "SELECT COALESCE(MAX(source_message_id), 0) FROM listings WHERE supplier_id = ?",
            (supplier_id,),
        ).fetchone()
        hwm_rows = conn.execute(
            "SELECT value FROM app_settings WHERE key IN (?, ?)",
            (f"{_SOURCE_HWM_PREFIX}{supplier_id}", f"src_hwm:{supplier_id}"),
        ).fetchall()
        hwm = 0
        for hwm_row in hwm_rows:
            try:
                hwm = max(hwm, int(hwm_row["value"]))
            except (TypeError, ValueError):
                pass
        return max(int(row[0]), hwm)


def check_fuzzy_similarity_warning(
    clean_text: str,
    platform: Optional[str] = None,
    hours: int = 8,
    exclude_listing_id: Optional[int] = None,
    threshold: float = 88.0,
    db_path: Optional[str] = None,
) -> Optional[Tuple[int, float]]:
    """Advisory-only fuzzy matching for admin review cards (never auto-rejects).

    Scans recent listings from the last N hours for near-duplicate text using
    token_sort_ratio. Returns (matched_listing_id, similarity_score) if a match
    is >= threshold, or None.
    """
    text = (clean_text or "").strip().lower()
    if not text or len(text) < 10:
        return None
    try:
        from rapidfuzz import fuzz
    except ImportError:
        return None

    now = datetime.now(timezone.utc)
    cutoff = (now - timedelta(hours=hours)).isoformat()
    query = """
        SELECT id, clean_text, raw_text FROM listings
        WHERE created_at >= ?
          AND status IN ('published', 'approved', 'pending_approval', 'pending_review')
    """
    params: List[Any] = [cutoff]
    if platform and platform.lower() != "unknown":
        query += " AND platform_name = ?"
        params.append(platform.strip().lower())
    if exclude_listing_id is not None:
        query += " AND id != ?"
        params.append(exclude_listing_id)
    query += " ORDER BY id DESC LIMIT 50"

    with db_session(db_path) as conn:
        rows = conn.execute(query, params).fetchall()

    for r in rows:
        cand_text = (r["clean_text"] or r["raw_text"] or "").strip().lower()
        if not cand_text or len(cand_text) < 10:
            continue
        score = fuzz.token_sort_ratio(text, cand_text)
        if score >= threshold:
            return (r["id"], float(score))
    return None


def get_held_listings_due(
    limit: int = 10, db_path: Optional[str] = None
) -> List[Dict[str, Any]]:
    """Held listings whose quarantine has expired, oldest arrival first.

    Ordering by id is what makes the winner of a burst deterministic: the
    first-arrived copy is always claimed first, so the suppressed twins can name
    it as their ``duplicate_of``. Rows stranded in 'held' by a hard kill are
    already past ``hold_until``, so the next tick picks them up with no separate
    repair path needed.
    """
    now_iso = datetime.now(timezone.utc).isoformat()
    with db_session(db_path) as conn:
        rows = conn.execute(
            """
            SELECT l.*,
                   s.channel_username AS supplier_username,
                   s.channel_id       AS supplier_channel_id,
                   s.display_name     AS supplier_display_name
            FROM listings l
            LEFT JOIN suppliers s ON l.supplier_id = s.id
            WHERE l.status = 'held'
              AND l.hold_until IS NOT NULL
              AND l.hold_until <= ?
            ORDER BY l.id ASC
            LIMIT ?
            """,
            (now_iso, limit),
        ).fetchall()
        return [dict(r) for r in rows]

def claim_held_listing(
    listing_id: int,
    hours: int = 8,
    db_path: Optional[str] = None,
    reject_memory_minutes: Optional[int] = None,
) -> Optional[int]:
    """Atomically claim a held listing for evaluation, or report the winner.

    Returns the listing's own id when the claim WON (proceed with filtering,
    AI and publishing), or the older twin's id when it LOST — in which case the
    caller must mark this listing ``skipped_duplicate`` and must NOT publish it.

    The single-statement ``UPDATE ... WHERE NOT EXISTS`` IS the claim. SQLite
    runs one UPDATE as one write transaction, so two concurrent claims on the
    same fingerprint serialize: the second sees the first's committed row and its
    NOT EXISTS is satisfied, so its rowcount is 0. This replaces the old
    read-then-write check, where a sync read was followed by an await-ed write
    and a twin arriving in that gap published too.

    Only strictly OLDER rows (``x.id < listings.id``) can beat a listing, so the
    earliest arrival in any burst always wins and the outcome does not depend on
    drain order or timing.

    REJECT-MEM: older rows with status ``rejected`` or ``skipped_admin`` also
    block identical held re-posts for ``reject_memory_minutes`` (default
    ``REJECT_MEMORY_MINUTES``, 180 min).
    """
    now = datetime.now(timezone.utc)
    now_iso = now.isoformat()
    cutoff = (now - timedelta(hours=hours)).isoformat()
    reject_mins = (
        _REJECT_MEMORY_MINUTES
        if reject_memory_minutes is None
        else int(reject_memory_minutes)
    )
    active_placeholders = ",".join("?" for _ in _ACTIVE_DEDUP_STATUSES)
    if reject_mins > 0:
        reject_cutoff = (now - timedelta(minutes=reject_mins)).isoformat()
        reject_placeholders = ",".join("?" for _ in _REJECT_DEDUP_STATUSES)
        match_clause = (
            f"((x.created_at >= ? AND x.status IN ({active_placeholders})) "
            f"OR (x.created_at >= ? AND x.status IN ({reject_placeholders})))"
        )
        match_params: Tuple[Any, ...] = (
            cutoff,
            *_ACTIVE_DEDUP_STATUSES,
            reject_cutoff,
            *_REJECT_DEDUP_STATUSES,
        )
    else:
        match_clause = f"(x.created_at >= ? AND x.status IN ({active_placeholders}))"
        match_params = (cutoff, *_ACTIVE_DEDUP_STATUSES)

    with db_session(db_path) as conn:
        cursor = conn.execute(
            f"""
            UPDATE listings
            SET status = 'claimed', updated_at = ?, received_at = ?
            WHERE id = ?
              AND status = 'held'
              AND (
                    fingerprint IS NULL
                    OR NOT EXISTS (
                        SELECT 1 FROM listings x
                        WHERE x.fingerprint = listings.fingerprint
                          AND x.id < listings.id
                          AND {match_clause}
                      )
                  )
            """,
            (now_iso, now_iso, listing_id, *match_params),
        )
        if cursor.rowcount > 0:
            # Quarantine guarantee: immediately mark any other concurrent 'held'
            # rows with the same fingerprint as skipped_duplicate, even if their
            # hold_until has not expired yet.
            row_fp = conn.execute(
                "SELECT fingerprint FROM listings WHERE id = ?", (listing_id,)
            ).fetchone()
            if row_fp and row_fp["fingerprint"]:
                conn.execute(
                    """
                    UPDATE listings
                    SET status = 'skipped_duplicate',
                        duplicate_of = ?,
                        updated_at = ?
                    WHERE fingerprint = ?
                      AND id != ?
                      AND status = 'held'
                    """,
                    (listing_id, now_iso, row_fp["fingerprint"], listing_id),
                )
            return listing_id

        row = conn.execute(
            f"""
            SELECT x.id FROM listings x
            WHERE x.fingerprint = (
                    SELECT fingerprint FROM listings WHERE id = ?
                 )
              AND x.id < ?
              AND {match_clause}
            ORDER BY x.id ASC
            LIMIT 1
            """,
            (listing_id, listing_id, *match_params),
        ).fetchone()
        return row["id"] if row else None

def mark_duplicate_of(
    listing_id: int, winner_id: int, db_path: Optional[str] = None
) -> None:
    """Record that ``listing_id`` lost the dedup claim to ``winner_id``."""
    now_iso = datetime.now(timezone.utc).isoformat()
    with db_session(db_path) as conn:
        conn.execute(
            "UPDATE listings SET status = 'skipped_duplicate', duplicate_of = ?, "
            "updated_at = ? WHERE id = ? AND status IN "
            "('held', 'received', 'claimed', 'pending_approval', 'pending_review')",
            (winner_id, now_iso, listing_id),
        )

def get_duplicate_suppressed_ids(
    winner_id: int, db_path: Optional[str] = None
) -> List[int]:
    """Ids of the twins that were suppressed in favour of ``winner_id``.

    Lets the alert name the whole burst ("published #1, dropped #2 #3 #4") so a
    five-post burst produces ONE admin message instead of five separate
    notifications — which is what flooded the review queue.
    """
    with db_session(db_path) as conn:
        rows = conn.execute(
            "SELECT id FROM listings WHERE duplicate_of = ? ORDER BY id ASC",
            (winner_id,),
        ).fetchall()
        return [r["id"] for r in rows]

def assert_still_unique(
    listing_id: int, hours: int = 8, db_path: Optional[str] = None
) -> Tuple[bool, Optional[int]]:
    """Final pre-publish duplicate guard. Returns ``(ok, winner_id)``.

    Dedup historically ran at exactly ONE place: ingest. Nothing re-checked
    before an actual publish, so a listing that sat in the review queue for
    hours — or was revived from the skipped list by restore_skipped_to_pending
    — would publish with no duplicate check at all, even if an identical copy
    had already shipped in the meantime.

    Both publish paths (the approved-listings worker and the admin's approve
    button) call this immediately before sending and fail closed: on ``False``
    the listing is marked ``skipped_duplicate`` instead of published.

    Only COMMITTED states block — ``claimed``/``publishing``/``published``, i.e.
    content that is out or provably on its way out. Two rows merely awaiting the
    admin do not block each other: that is a legitimate review queue, and
    blocking on it would wedge the queue so an approved listing could never
    publish. Arrival order is deliberately NOT considered — a copy that published
    while this listing sat in review always has a higher id than it, so
    restricting the search to newer rows would miss precisely the case this
    guard exists to catch.
    """
    committed = ("claimed", "publishing", "published")
    with db_session(db_path) as conn:
        row = conn.execute(
            "SELECT fingerprint, manual_override FROM listings WHERE id = ?",
            (listing_id,),
        ).fetchone()
        if row is None:
            return False, None
        if row["manual_override"]:
            # Admin reopened this from skipped/manual review: human override
            # beats duplicate-content dedup (claim still guards double-send).
            return True, None
        fingerprint = row["fingerprint"]
        if not fingerprint:
            return True, None
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
        placeholders = ",".join("?" for _ in committed)
        twin = conn.execute(
            f"""
            SELECT id FROM listings
            WHERE fingerprint = ?
              AND id != ?
              AND created_at >= ?
              AND status IN ({placeholders})
            ORDER BY id ASC
            LIMIT 1
            """,
            (fingerprint, listing_id, cutoff, *committed),
        ).fetchone()
        if twin is None:
            return True, None
        return False, twin["id"]

def get_earlier_duplicate_twin(
    listing_id: int, hours: int = 8, db_path: Optional[str] = None
) -> Optional[int]:
    """Id of an identical listing already COMMITTED (claimed/publishing/published).

    Same twin rule as ``assert_still_unique``, but returns the id instead of a
    (ok, id) pair. Used to tell a *failed publish claim* apart from a *duplicate*:
    ``claim_listing_for_publish`` now returns False for both "another path already
    owns this row" and "an identical copy won the race to the channel", and only
    the second one deserves a skipped_duplicate verdict and an admin alert.

    Returns None when no committed twin exists (a plain claim race) and when the
    listing has no fingerprint (null fingerprints never dedup).
    """
    committed = ("claimed", "publishing", "published")
    with db_session(db_path) as conn:
        row = conn.execute(
            "SELECT fingerprint FROM listings WHERE id = ?", (listing_id,)
        ).fetchone()
        if row is None:
            return None
        fingerprint = row["fingerprint"]
        if not fingerprint:
            return None
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
        placeholders = ",".join("?" for _ in committed)
        twin = conn.execute(
            f"""
            SELECT id FROM listings
            WHERE fingerprint = ?
              AND id != ?
              AND created_at >= ?
              AND status IN ({placeholders})
            ORDER BY id ASC
            LIMIT 1
            """,
            (fingerprint, listing_id, cutoff, *committed),
        ).fetchone()
        return twin["id"] if twin else None

def expire_stale_pending_listings(
    max_age_hours: Optional[float] = None,
    db_path: Optional[str] = None,
) -> int:
    """Transition pending listings older than max_age_hours to 'skipped_expired'.

    Records skip logs (reason='expired') and audit log entries.
    Returns the number of listings expired.
    """
    hours = PENDING_MAX_AGE_HOURS if max_age_hours is None else float(max_age_hours)
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
    now_iso = datetime.now(timezone.utc).isoformat()
    with db_session(db_path) as conn:
        rows = conn.execute(
            """
            SELECT l.id,
                   CASE WHEN s.id IS NOT NULL THEN l.supplier_id ELSE NULL END AS supplier_id,
                   l.source_message_id, l.raw_text, l.clean_text
            FROM listings l
            LEFT JOIN suppliers s ON l.supplier_id = s.id
            WHERE l.status IN ('pending_approval', 'pending_review', 'received', 'claimed')
              AND l.created_at < ?
            """,
            (cutoff,),
        ).fetchall()
        if not rows:
            return 0

        ids = [row["id"] for row in rows]
        placeholders = ",".join("?" for _ in ids)
        conn.execute(
            f"""
            UPDATE listings
            SET status = 'skipped_expired',
                updated_at = ?
            WHERE id IN ({placeholders})
              AND status IN ('pending_approval', 'pending_review', 'received', 'claimed')
            """,
            (now_iso, *ids),
        )
        for row in rows:
            raw_text = (row["raw_text"] or row["clean_text"] or "")[:4000]
            conn.execute(
                """
                INSERT INTO skips (supplier_id, message_id, reason, raw_text, timestamp)
                VALUES (?, ?, 'expired', ?, ?)
                """,
                (row["supplier_id"], row["source_message_id"], raw_text, now_iso),
            )
            conn.execute(
                """
                INSERT INTO audit_log (action, listing_id, actor_id, detail, created_at)
                VALUES ('pending_expired', ?, NULL, ?, ?)
                """,
                (row["id"], f"expired after {hours}h", now_iso),
            )
        return len(ids)

def skip_all_pending_listings(
    actor_id: Optional[int] = None,
    db_path: Optional[str] = None,
) -> int:
    """Transition ALL currently pending listings to 'skipped_admin'.

    Records audit logs and skips table entries for every listing skipped.
    Returns the number of listings skipped.
    """
    now_iso = datetime.now(timezone.utc).isoformat()
    with db_session(db_path) as conn:
        rows = conn.execute(
            """
            SELECT l.id,
                   CASE WHEN s.id IS NOT NULL THEN l.supplier_id ELSE NULL END AS supplier_id,
                   l.source_message_id, l.raw_text, l.clean_text
            FROM listings l
            LEFT JOIN suppliers s ON l.supplier_id = s.id
            WHERE l.status IN ('pending_approval', 'pending_review')
            """
        ).fetchall()
        if not rows:
            return 0

        ids = [row["id"] for row in rows]
        placeholders = ",".join("?" for _ in ids)
        conn.execute(
            f"""
            UPDATE listings
            SET status = 'skipped_admin',
                updated_at = ?
            WHERE id IN ({placeholders})
              AND status IN ('pending_approval', 'pending_review')
            """,
            (now_iso, *ids),
        )
        for row in rows:
            raw_text = (row["raw_text"] or row["clean_text"] or "")[:4000]
            conn.execute(
                """
                INSERT INTO skips (supplier_id, message_id, reason, raw_text, timestamp)
                VALUES (?, ?, 'admin_skip', ?, ?)
                """,
                (row["supplier_id"], row["source_message_id"], raw_text, now_iso),
            )
            conn.execute(
                """
                INSERT INTO audit_log (action, listing_id, actor_id, detail, created_at)
                VALUES ('skipped_admin', ?, ?, 'skip_all_pending', ?)
                """,
                (row["id"], actor_id, now_iso),
            )
        return len(ids)

def get_pending_listings(
    limit: int = 10,
    offset: int = 0,
    db_path: Optional[str] = None,
    max_age_hours: Optional[float] = None,
) -> List[Dict[str, Any]]:
    """Retrieve listings pending admin approval (auto-expires listings > max_age_hours old)."""
    hours = PENDING_MAX_AGE_HOURS if max_age_hours is None else float(max_age_hours)
    expire_stale_pending_listings(hours, db_path=db_path)
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
    query = """
        SELECT l.*, s.channel_username as supplier_username,
               s.channel_id as supplier_channel_id,
               s.display_name as supplier_display_name
        FROM listings l
        LEFT JOIN suppliers s ON l.supplier_id = s.id
        WHERE l.status IN ('pending_approval', 'pending_review')
          AND l.created_at >= ?
        ORDER BY l.id ASC
        LIMIT ? OFFSET ?
    """
    with db_session(db_path) as conn:
        rows = conn.execute(query, (cutoff, limit, offset)).fetchall()
        return [dict(row) for row in rows]

def count_pending_listings(
    db_path: Optional[str] = None,
    max_age_hours: Optional[float] = None,
) -> int:
    """Total listings pending approval (auto-expires listings > max_age_hours old)."""
    hours = PENDING_MAX_AGE_HOURS if max_age_hours is None else float(max_age_hours)
    expire_stale_pending_listings(hours, db_path=db_path)
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
    with db_session(db_path) as conn:
        row = conn.execute(
            """
            SELECT COUNT(*) AS c FROM listings
            WHERE status IN ('pending_approval', 'pending_review')
              AND created_at >= ?
            """,
            (cutoff,),
        ).fetchone()
        return int(row["c"])

def get_unpublished_listings(
    limit: Optional[int] = None,
    min_age_seconds: Optional[int] = None,
    db_path: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Listings that have not been published yet (received / pending review / approval).

    ``limit`` bounds the sweep â€” startup recovery must be a bounded pass, never
    an unbounded AI batch. ``min_age_seconds`` skips listings created too
    recently so the sweep never races a message the live pipeline is still
    holding in-flight (REPHR-1).
    """
    where = ["status IN ('received', 'pending_approval', 'pending_review')"]
    params: List[Any] = []
    if min_age_seconds:
        cutoff = (
            datetime.now(timezone.utc) - timedelta(seconds=min_age_seconds)
        ).isoformat()
        where.append("created_at <= ?")
        params.append(cutoff)
    query = f"SELECT * FROM listings WHERE {' AND '.join(where)} ORDER BY id ASC"
    if limit is not None:
        query += " LIMIT ?"
        params.append(limit)
    with db_session(db_path) as conn:
        rows = conn.execute(query, params).fetchall()
        return [dict(row) for row in rows]

def get_approved_listings_to_publish(
    limit: int = 10, db_path: Optional[str] = None
) -> List[Dict[str, Any]]:
    """Listings approved by admin that still need publishing (never double-publish).

    Rows in poison-row backoff (``publish_retry_at`` in the future) are
    excluded, so one repeatedly failing approved listing can neither hot-loop
    every worker tick nor block the listings queued behind it.
    """
    now_iso = datetime.now(timezone.utc).isoformat()
    query = """
        SELECT l.*, s.channel_username as supplier_username,
               s.channel_id as supplier_channel_id,
               s.display_name as supplier_display_name
        FROM listings l
        LEFT JOIN suppliers s ON l.supplier_id = s.id
        WHERE l.status = 'approved'
          AND l.published_message_id IS NULL
          AND (l.publish_retry_at IS NULL OR l.publish_retry_at <= ?)
        ORDER BY l.id ASC
        LIMIT ?
    """
    with db_session(db_path) as conn:
        rows = conn.execute(query, (now_iso, limit)).fetchall()
        return [dict(row) for row in rows]

def claim_listing_for_publish(
    listing_id: int,
    post_number: int,
    hours: int = 8,
    db_path: Optional[str] = None,
) -> bool:
    """Atomically claim a listing for one external Telegram publish (once-only).

    The single-statement transition to the transient status 'publishing' IS the
    claim (F3): the guard ``status IN ('approved','pending_approval',
    'pending_review') AND published_message_id IS NULL`` means a second claimer
    — a second worker, an admin double-tap, or a post-crash retry — sees the row
    in a non-claimable state and returns False, so it cannot send another copy.

    The reserved post number is persisted on the row at claim time so a crash
    after the claim but before bookkeeping can be reconstructed byte-for-byte
    during stale-claim recovery (same inputs -> same deterministic message).

    DEDUP (concurrency): the claim is ALSO the authoritative final duplicate
    gate. ``assert_still_unique`` used to be a separate read that both publish
    paths called just before this claim, leaving a TOCTOU window: two paths
    (admin Approve + the approved worker) could both read "no twin" and then both
    claim and send. Folding the twin check into this one UPDATE makes the
    decision atomic — SQLite serialises the write, so whichever transaction lands
    first moves its row to 'publishing' and the loser's NOT EXISTS sees it and
    returns False. The loser is then marked skipped_duplicate and never sent.

    Only COMMITTED states block (see _ACTIVE_DEDUP_STATUSES); two rows merely
    awaiting the admin do not block each other, matching assert_still_unique so
    the pre-check and the gate can never disagree about a legitimate queue.

    Returns True only for the single winner.
    """
    now_iso = datetime.now(timezone.utc).isoformat()
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
    committed = ("claimed", "publishing", "published")
    placeholders = ",".join("?" for _ in committed)
    with db_session(db_path) as conn:
        # F1/F6: pin the intended publish channel at claim time so stale
        # recovery verifies the channel the send targeted, even if the
        # main channel changes while the claim is in flight.
        main_row = conn.execute(
            "SELECT value FROM app_settings WHERE key = 'dest_channel'"
        ).fetchone()
        intended_channel = (
            (main_row["value"].strip() if main_row and main_row["value"] else "")
            or (os.environ.get("DEST_CHANNEL", "") or "").strip()
            or None
        )
        cursor = conn.execute(
            f"""
            UPDATE listings
            SET status = 'publishing',
                post_number = COALESCE(post_number, ?),
                published_chat_id = COALESCE(?, published_chat_id),
                publish_retry_at = NULL,
                updated_at = ?
            WHERE id = ?
              AND status IN ('approved', 'pending_approval', 'pending_review', 'claimed', 'received')
              AND published_message_id IS NULL
              AND (listings.manual_override = 1 OR NOT EXISTS (
                    SELECT 1 FROM listings AS twin
                    WHERE twin.fingerprint IS NOT NULL
                      AND twin.fingerprint = listings.fingerprint
                      AND twin.id != listings.id
                      AND twin.created_at >= ?
                      AND twin.status IN ({placeholders})
              ))
            """,
            (post_number, intended_channel, now_iso, listing_id, cutoff, *committed),
        )
        return cursor.rowcount > 0

def get_stale_publish_claims(
    grace_seconds: int = 300, limit: int = 10, db_path: Optional[str] = None
) -> List[Dict[str, Any]]:
    """Claims stuck in 'publishing' longer than ``grace_seconds``.

    ``updated_at`` is the claim timestamp (set by claim_listing_for_publish).
    Recovery runs in the approved-listings worker: each stale row is verified
    against the destination channel and either recorded as published (the send
    actually landed) or released back to 'approved' (the send provably did not).
    """
    cutoff = (datetime.now(timezone.utc) - timedelta(seconds=grace_seconds)).isoformat()
    with db_session(db_path) as conn:
        rows = conn.execute(
            """
            SELECT * FROM listings
            WHERE status = 'publishing'
              AND updated_at <= ?
            ORDER BY id ASC
            LIMIT ?
            """,
            (cutoff, limit),
        ).fetchall()
        return [dict(row) for row in rows]

def release_publish_claim(
    listing_id: int, status: str = "approved", db_path: Optional[str] = None
) -> bool:
    """Abandon a 'publishing' claim when the send provably did NOT reach the channel.

    Used by the ambiguous-failure path (after destination verification returned
    nothing) and by stale-claim recovery. Releasing puts the listing back where
    the worker can claim it again on the next drain.
    """
    now_iso = datetime.now(timezone.utc).isoformat()
    with db_session(db_path) as conn:
        cursor = conn.execute(
            """
            UPDATE listings
            SET status = ?, updated_at = ?
            WHERE id = ? AND status = 'publishing'
            """,
            (status, now_iso, listing_id),
        )
        return cursor.rowcount > 0

def get_published_listings(
    limit: int = 10, offset: int = 0, db_path: Optional[str] = None
) -> List[Dict[str, Any]]:
    """
    Recently published listings (with channel post ids) plus their supplier,
    so every post can be traced back to its source message.
    """
    query = """
        SELECT l.*, s.channel_username as supplier_username,
               s.channel_id as supplier_channel_id,
               s.display_name as supplier_display_name
        FROM listings l
        LEFT JOIN suppliers s ON l.supplier_id = s.id
        WHERE l.status = 'published'
          AND l.published_message_id IS NOT NULL
        ORDER BY l.post_number IS NULL, l.post_number DESC, l.id DESC
        LIMIT ? OFFSET ?
    """
    with db_session(db_path) as conn:
        rows = conn.execute(query, (limit, offset)).fetchall()
        return [dict(row) for row in rows]

def count_published_listings(db_path: Optional[str] = None) -> int:
    """Total published listings (same filter as get_published_listings)."""
    with db_session(db_path) as conn:
        row = conn.execute(
            """
            SELECT COUNT(*) AS c FROM listings
            WHERE status = 'published' AND published_message_id IS NOT NULL
            """
        ).fetchone()
        return int(row["c"])

def next_post_number(db_path: Optional[str] = None) -> int:
    """Atomically reserve + return the next sequential post number.

    Backed by the 'post_counter' counter in app_settings (migrated in v13).
    Incremented atomically in a single transaction; never derived from MAX()
    on listings and survives all database purges.
    """
    now_iso = datetime.now(timezone.utc).isoformat()
    with db_session(db_path, immediate=True) as conn:
        conn.execute(
            "INSERT INTO app_settings (key, value, updated_at) VALUES ('post_counter', '0', ?) "
            "ON CONFLICT(key) DO NOTHING",
            (now_iso,),
        )
        row_seq = conn.execute("SELECT value FROM app_settings WHERE key = 'post_seq'").fetchone()
        row_ctr = conn.execute("SELECT value FROM app_settings WHERE key = 'post_counter'").fetchone()
        if row_seq and row_seq["value"]:
            try:
                seq_val = int(row_seq["value"])
                ctr_val = int(row_ctr["value"]) if row_ctr and row_ctr["value"] else 0
                if seq_val > ctr_val:
                    conn.execute("UPDATE app_settings SET value = ? WHERE key = 'post_counter'", (str(seq_val),))
            except ValueError:
                pass
        conn.execute(
            "UPDATE app_settings SET value = CAST(value AS INTEGER) + 1, updated_at = ? "
            "WHERE key = 'post_counter'",
            (now_iso,),
        )
        row = conn.execute(
            "SELECT value FROM app_settings WHERE key = 'post_counter'"
        ).fetchone()
        val = int(row["value"])
        conn.execute(
            "INSERT INTO app_settings (key, value, updated_at) VALUES ('post_seq', ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = ?, updated_at = ?",
            (str(val), now_iso, str(val), now_iso),
        )
        return val

def claim_stale_received_listing(
    stale_threshold_seconds: int = 120, limit: int = 5, db_path: Optional[str] = None
) -> List[Dict[str, Any]]:
    """Find listings in 'received' or 'claimed' status older than stale_threshold_seconds and atomically touch them."""
    now_dt = datetime.now(timezone.utc)
    now_iso = now_dt.isoformat()
    cutoff = (now_dt - timedelta(seconds=stale_threshold_seconds)).isoformat()
    max_age_cutoff = (now_dt - timedelta(hours=PENDING_MAX_AGE_HOURS)).isoformat()
    with db_session(db_path, immediate=True) as conn:
        rows = conn.execute(
            """
            SELECT * FROM listings
            WHERE status IN ('received', 'claimed')
              AND (created_at IS NULL OR created_at >= ?)
              AND (
                  (received_at IS NOT NULL AND received_at <= ?)
                  OR (received_at IS NULL AND updated_at <= ?)
              )
            ORDER BY id ASC
            LIMIT ?
            """,
            (max_age_cutoff, cutoff, cutoff, limit),
        ).fetchall()
        claimed = []
        for r in rows:
            cur = conn.execute(
                """
                UPDATE listings
                SET received_at = ?, updated_at = ?
                WHERE id = ?
                  AND status IN ('received', 'claimed')
                  AND (created_at IS NULL OR created_at >= ?)
                  AND (
                      (received_at IS NOT NULL AND received_at <= ?)
                      OR (received_at IS NULL AND updated_at <= ?)
                  )
                """,
                (now_iso, now_iso, r["id"], max_age_cutoff, cutoff, cutoff),
            )
            if cur.rowcount > 0:
                claimed.append(dict(r))
        return claimed

def mark_listing_sold(listing_id: int, db_path: Optional[str] = None) -> bool:
    """Mark a listing as sold (compat shim; the Sold flow claims atomically
    via claim_listing_sold). Never resurrects an unpublished row into sold."""
    now_iso = datetime.now(timezone.utc).isoformat()
    with db_session(db_path) as conn:
        cur = conn.execute(
            """
            UPDATE listings
            SET status = 'sold', updated_at = ?
            WHERE id = ? AND status IN ('published', 'sold')
            """,
            (now_iso, listing_id),
        )
        return cur.rowcount > 0


# ---------------------------------------------------------------------------
# Sold claim / reply tracking, stable post number, FloodWait deferral,
# pending copy-edit (F16/F17/F29)
# ---------------------------------------------------------------------------

def claim_listing_sold(listing_id: int, db_path: Optional[str] = None) -> bool:
    """Atomically claim the Sold transition (published -> sold), once (F17).

    The single-statement guard is the claim: two Sold taps racing can no
    longer both run the reply+delete sequence as if each owned it. The
    loser (and any later retry) sees status 'sold' and resumes only the
    outstanding tracked work — un-sent reply, un-deleted copies — instead
    of repeating finished steps. Returns True only for the winner.
    """
    now_iso = datetime.now(timezone.utc).isoformat()
    with db_session(db_path) as conn:
        cur = conn.execute(
            """
            UPDATE listings
            SET status = 'sold', sold_claimed_at = ?, updated_at = ?
            WHERE id = ? AND status = 'published'
              AND published_message_id IS NOT NULL
            """,
            (now_iso, now_iso, listing_id),
        )
        return cur.rowcount > 0


def set_sold_reply_state(
    listing_id: int,
    status: str,
    message_id: Optional[int] = None,
    error: Optional[str] = None,
    db_path: Optional[str] = None,
) -> None:
    """Record the main-channel Sold reply state ('sending'/'sent'/'failed').

    Persisted so a Sold retry never posts the reply twice, and the admin
    report can say honestly whether it landed.
    """
    now_iso = datetime.now(timezone.utc).isoformat()
    with db_session(db_path) as conn:
        conn.execute(
            """
            UPDATE listings
            SET sold_reply_status = ?,
                sold_reply_message_id = COALESCE(?, sold_reply_message_id),
                sold_reply_error = ?, updated_at = ?
            WHERE id = ?
            """,
            (status, message_id, (error or None) and str(error)[:500],
             now_iso, listing_id),
        )


def count_published_posts(db_path: Optional[str] = None) -> int:
    """Posts already on a main channel (published or sold), for the
    change-main-channel warning about old posts staying behind."""
    with db_session(db_path) as conn:
        row = conn.execute(
            """
            SELECT COUNT(*) AS c FROM listings
            WHERE status IN ('published', 'sold')
              AND published_message_id IS NOT NULL
            """
        ).fetchone()
        return int(row["c"]) if row else 0


def reserve_post_number(listing_id: int, db_path: Optional[str] = None) -> int:
    """The listing's post number, reserved once and stable across retries.

    Every publish retry used to draw a fresh number, so the rendered text
    changed per attempt and broke exact-text duplicate confirmation (F29).
    The first reservation is persisted on the row; later calls return it.
    """
    with db_session(db_path, immediate=True) as conn:
        row = conn.execute(
            "SELECT post_number FROM listings WHERE id = ?", (listing_id,)
        ).fetchone()
        if row is not None and row["post_number"] is not None:
            return int(row["post_number"])
    number = next_post_number(db_path=db_path)
    now_iso = datetime.now(timezone.utc).isoformat()
    with db_session(db_path, immediate=True) as conn:
        conn.execute(
            "UPDATE listings SET post_number = ?, updated_at = ? "
            "WHERE id = ? AND post_number IS NULL",
            (number, now_iso, listing_id),
        )
        row = conn.execute(
            "SELECT post_number FROM listings WHERE id = ?", (listing_id,)
        ).fetchone()
        return int(row["post_number"]) if row and row["post_number"] is not None else number


def defer_publish_floodwait(
    listing_id: int, delay_seconds: float, db_path: Optional[str] = None
) -> bool:
    """Park a publish claim for a FloodWait WITHOUT eating retry budget.

    A FloodWait means nothing was sent and the account is throttled; it is
    not a failed attempt. The row returns to 'approved' with
    ``publish_retry_at`` at the end of the wait (capped at 1h so a huge
    wait is re-probed rather than parking the queue for hours), and
    ``retry_count`` is left exactly as it was (F29).
    """
    delay = max(1.0, min(float(delay_seconds or 1), 3600.0))
    now = datetime.now(timezone.utc)
    retry_at = (now + timedelta(seconds=delay)).isoformat()
    with db_session(db_path) as conn:
        cur = conn.execute(
            """
            UPDATE listings
            SET status = 'approved', publish_retry_at = ?,
                last_error = ?, updated_at = ?
            WHERE id = ? AND status = 'publishing'
              AND published_message_id IS NULL
            """,
            (retry_at, f"floodwait deferred {int(delay)}s",
             now.isoformat(), listing_id),
        )
        return cur.rowcount > 0


def set_pending_copy_edit(
    listing_id: int,
    text: Optional[str],
    entities_json: Optional[str] = None,
    db_path: Optional[str] = None,
) -> None:
    """Persist the latest edited post text for forwarded-copy sync (F16).

    Forwarded copies that could not be edited stay 'stale'; the retry
    button re-applies exactly this text/entities, even after a restart.
    """
    now_iso = datetime.now(timezone.utc).isoformat()
    with db_session(db_path) as conn:
        conn.execute(
            "UPDATE listings SET pending_copy_edit_text = ?, "
            "pending_copy_edit_entities = ?, updated_at = ? WHERE id = ?",
            (text, entities_json, now_iso, listing_id),
        )
