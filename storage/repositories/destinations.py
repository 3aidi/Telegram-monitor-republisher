"""Destination channels and forwardings repository."""

import os
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List, Optional

from core.config import get_float_env, get_int_env

from .base import (
    db_session,
    is_numeric_identifier,
    normalize_channel_id,
    normalize_peer_id,
)

# F21 pause/resume policy: a queued forward older than this is stale news.
# Resuming a destination (or the periodic sweeper) expires such rows instead
# of exploding a backlog of old posts into the group. 0 disables expiry.
FORWARD_PENDING_MAX_AGE_HOURS = get_float_env(
    "DESTINATION_PENDING_MAX_AGE_HOURS", 12
)
# F28: deferrals (throttle / unverifiable) do not consume the retry budget,
# but they are not infinite either: after this many, the row is failed
# loudly instead of deferring silently forever. 0 disables the cap.
FORWARD_MAX_DEFERRALS = get_int_env("FORWARD_MAX_DEFERRALS", 100)


def _normalize_username(value) -> Optional[str]:
    """Bare lowercase username (no '@'), or None when not a valid handle."""
    if not value:
        return None
    cand = str(value).strip().lstrip("@").lower()
    if cand and all(c.isalnum() or c == "_" for c in cand):
        return cand
    return None


def _identity(chat_id, peer_id=None, username=None):
    """Canonical (chat_ref, peer_id, username) for a destination reference.

    ``peer_id`` (marked numeric id) is the identity when known; ``username``
    is a mutable label kept for display/joining. ``chat_ref`` stays the
    human-facing stored ref ('@name' when public, else the marked id) for
    backwards compatibility with existing rows/UI.
    """
    chat_ref = _destination_chat_ref(chat_id)
    if chat_ref is None and peer_id is None and not username:
        return None, None, None
    uname = _normalize_username(username)
    peer = None
    if peer_id is not None:
        try:
            peer = normalize_channel_id(int(peer_id))
        except (TypeError, ValueError):
            peer = None
    if chat_ref is not None and chat_ref.startswith("@"):
        uname = uname or _normalize_username(chat_ref)
    elif chat_ref is not None and peer is None:
        peer = normalize_channel_id(int(chat_ref))
    if chat_ref is None:
        chat_ref = f"@{uname}" if uname else str(peer)
    return chat_ref, peer, uname


def _main_channel_ref(conn) -> str:
    row = conn.execute(
        "SELECT value FROM app_settings WHERE key = 'dest_channel'"
    ).fetchone()
    if row and (row["value"] or "").strip():
        return row["value"].strip()
    return (os.environ.get("DEST_CHANNEL", "") or "").strip()


def destination_matches_ref(dest: Dict[str, Any], ref) -> bool:
    """True when destination row ``dest`` is the chat named by ``ref``.

    Compares across representations: a destination stored as '@name' with a
    known peer_id matches the numeric form and vice versa.
    """
    if not dest or ref is None or str(ref).strip() == "":
        return False
    ref_peer = None
    ref_user = None
    ref_str = str(ref).strip()
    if ref_str.startswith("@"):
        ref_user = _normalize_username(ref_str)
    elif is_numeric_identifier(ref_str):
        ref_peer = normalize_channel_id(int(ref_str))
    if ref_peer is not None and dest.get("peer_id") is not None:
        return int(dest["peer_id"]) == ref_peer
    if ref_user and dest.get("username"):
        return str(dest["username"]).lower() == ref_user
    return str(dest.get("chat_id") or "").lower() == ref_str.lower()


def _identity_conflict(conn, peer_id, username, chat_ref) -> Optional[str]:
    """'main' / 'source' when this identity is the main channel or a source."""
    main_ref = _main_channel_ref(conn)
    if main_ref:
        _, main_peer, main_user = _identity(main_ref)
        if (
            (peer_id is not None and main_peer is not None and peer_id == main_peer)
            or (username and main_user and username == main_user)
            or chat_ref.lower() == main_ref.lower()
        ):
            return "main"
    rows = conn.execute(
        "SELECT channel_id, channel_username FROM suppliers"
    ).fetchall()
    for r in rows:
        if peer_id is not None and r["channel_id"] is not None:
            if normalize_channel_id(r["channel_id"]) == peer_id:
                return "source"
        sup_user = _normalize_username(r["channel_username"])
        if username and sup_user and username == sup_user:
            return "source"
    return None


def reset_unresolved_forwardings(db_path: Optional[str] = None) -> int:
    """Reset FAILED forwardings blocked by entity-resolution errors (F3).

    Only rows that are actually 'failed', whose listing is still 'published'
    (never sold/cancelled), and whose destination is still active are
    revived. The old version matched on the error text alone, so every
    restart resurrected cancelled/sold forwards and dead groups.
    """
    now_iso = datetime.now(timezone.utc).isoformat()
    with db_session(db_path) as conn:
        cur = conn.execute(
            """
            UPDATE forwardings
            SET status = 'pending', retry_count = 0, defer_count = 0,
                retry_at = NULL, updated_at = ?
            WHERE status = 'failed'
              AND EXISTS (
                    SELECT 1 FROM destinations d
                    WHERE d.id = forwardings.destination_id AND d.active = 1)
              AND EXISTS (
                    SELECT 1 FROM listings l
                    WHERE l.id = forwardings.listing_id
                      AND l.status = 'published')
              AND error NOT LIKE 'deferred %x without delivering%'
              AND (error LIKE '%Cannot find any entity%'
               OR error LIKE '%Could not find the input entity%'
               OR error LIKE '%permission to access%'
               OR error LIKE '%ChatWriteForbidden%'
               OR error LIKE '%ChannelPrivate%'
               OR error LIKE '%throttled%')
            """,
            (now_iso,),
        )
        return cur.rowcount


def _destination_chat_ref(chat_id) -> Optional[str]:
    """Canonical destination peer reference: marked numeric id as TEXT, or '@username'.

    Already-marked ids pass through exactly: a basic group is ``-<id>`` and
    must never be re-marked into a bogus ``-100<id>`` channel (F29); only a
    bare positive id takes the channel mark. '@handle' strings pass through
    lowercased. Anything else is rejected, so a typo never becomes an
    unreachable destination row.
    """
    if isinstance(chat_id, str):
        ref = (chat_id or "").strip()
        if ref.startswith("@"):
            if len(ref) > 1 and all(c.isalnum() or c == "_" for c in ref[1:]):
                return ref.lower()
            return None
        marked = normalize_peer_id(ref)
        return str(marked) if marked is not None else None
    marked = normalize_peer_id(chat_id)
    return str(marked) if marked is not None else None

def find_destination(
    chat_id=None,
    peer_id: Optional[int] = None,
    username: Optional[str] = None,
    db_path: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Existing destination for this identity, across '@name'/numeric forms."""
    _, peer, uname = _identity(chat_id, peer_id, username)
    chat_ref = _destination_chat_ref(chat_id) if chat_id is not None else None
    with db_session(db_path) as conn:
        row = conn.execute(
            """
            SELECT * FROM destinations
            WHERE (? IS NOT NULL AND peer_id = ?)
               OR (? IS NOT NULL AND username = ?)
               OR (? IS NOT NULL AND lower(chat_id) = lower(?))
            ORDER BY (peer_id IS NULL) ASC, id ASC LIMIT 1
            """,
            (peer, peer, uname, uname, chat_ref, chat_ref),
        ).fetchone()
        return dict(row) if row else None


def add_destination(
    chat_id,
    title: Optional[str] = None,
    active: bool = True,
    invite_link: Optional[str] = None,
    db_path: Optional[str] = None,
    peer_id: Optional[int] = None,
    username: Optional[str] = None,
) -> int:
    """Register a destination chat and return its id (F2/F18/F19).

    Identity is the canonical ``peer_id`` when known, else the username:
    adding the same group as '-100...' and as '@name' (in either order, with
    the peer/username supplied by the resolving caller) updates ONE row —
    refreshing title/username/active — instead of creating a second active
    row that receives every post twice. Raises ValueError for references
    that can't be a real peer, and for the main channel / a source channel
    (forwarding a post into its own origin is a duplicate, not a delivery).
    """
    chat_ref, peer, uname = _identity(chat_id, peer_id, username)
    if chat_ref is None:
        raise ValueError("destination requires a valid Telegram chat id or @username")
    name = (title or "").strip()[:100]
    active_int = 1 if active else 0
    inv = invite_link.strip() if invite_link else None
    now_iso = datetime.now(timezone.utc).isoformat()
    with db_session(db_path, immediate=True) as conn:
        conflict = _identity_conflict(conn, peer, uname, chat_ref)
        if conflict == "main":
            raise ValueError(
                "that chat is the main channel — it cannot also be a destination"
            )
        if conflict == "source":
            raise ValueError(
                "that chat is a source channel — it cannot also be a destination"
            )
        row = conn.execute(
            """
            SELECT * FROM destinations
            WHERE (? IS NOT NULL AND peer_id = ?)
               OR (? IS NOT NULL AND username = ?)
               OR lower(chat_id) = lower(?)
            ORDER BY (peer_id IS NULL) ASC, id ASC LIMIT 1
            """,
            (peer, peer, uname, uname, chat_ref),
        ).fetchone()
        if row is not None:
            # A second row may match the OTHER half of the identity (one row
            # keyed by peer, one by username): merge it into the survivor
            # instead of violating the partial UNIQUE indexes.
            others = conn.execute(
                """
                SELECT * FROM destinations
                WHERE id != ?
                  AND ((? IS NOT NULL AND peer_id = ?)
                    OR (? IS NOT NULL AND username = ?)
                    OR lower(chat_id) = lower(?))
                """,
                (row["id"], peer, peer, uname, uname, chat_ref),
            ).fetchall()
            for other in others:
                _merge_destination_rows(conn, row["id"], other["id"])
            merged_peer = peer if peer is not None else row["peer_id"]
            merged_user = uname or row["username"]
            display_ref = (
                f"@{merged_user}" if merged_user
                else (str(merged_peer) if merged_peer is not None else chat_ref)
            )
            conn.execute(
                """
                UPDATE destinations
                SET chat_id = ?, peer_id = ?, username = ?,
                    title = CASE WHEN ? != '' THEN ? ELSE title END,
                    active = ?,
                    invite_link = COALESCE(?, invite_link),
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    display_ref, merged_peer, merged_user, name, name,
                    active_int, inv, now_iso, row["id"],
                ),
            )
            return row["id"]
        cur = conn.execute(
            """
            INSERT INTO destinations
                (chat_id, peer_id, username, title, active, invite_link,
                 created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (chat_ref, peer, uname, name, active_int, inv, now_iso, now_iso),
        )
        return cur.lastrowid


def _merge_destination_rows(conn, keep_id: int, dup_id: int) -> None:
    """Fold destination ``dup_id`` into ``keep_id`` (forwardings repointed).

    A forwarded copy always wins over an unsent twin row for the same post,
    so merging can never resurrect a delivery that already landed.
    """
    now_iso = datetime.now(timezone.utc).isoformat()
    rank = {"forwarded": 5, "forwarding": 4, "pending": 3, "failed": 2,
            "cancelled": 1}
    for fwd in conn.execute(
        "SELECT * FROM forwardings WHERE destination_id = ?", (dup_id,)
    ).fetchall():
        twin = conn.execute(
            "SELECT * FROM forwardings WHERE destination_id = ? "
            "AND published_chat_id = ? AND published_message_id = ?",
            (keep_id, fwd["published_chat_id"], fwd["published_message_id"]),
        ).fetchone()
        if twin is None:
            conn.execute(
                "UPDATE forwardings SET destination_id = ? WHERE id = ?",
                (keep_id, fwd["id"]),
            )
        else:
            if rank.get(fwd["status"], 0) > rank.get(twin["status"], 0):
                conn.execute(
                    """
                    UPDATE forwardings
                    SET status = ?, error = ?, retry_count = ?, retry_at = ?,
                        destination_message_id = ?, forwarded_at = ?,
                        forwarded_by = ?, defer_count = MAX(defer_count, ?),
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        fwd["status"], fwd["error"], fwd["retry_count"],
                        fwd["retry_at"], fwd["destination_message_id"],
                        fwd["forwarded_at"], fwd["forwarded_by"],
                        fwd["defer_count"] or 0, now_iso, twin["id"],
                    ),
                )
            conn.execute("DELETE FROM forwardings WHERE id = ?", (fwd["id"],))
    dup = conn.execute(
        "SELECT * FROM destinations WHERE id = ?", (dup_id,)
    ).fetchone()
    if dup is not None:
        dup_fields = (
            dup["peer_id"], dup["username"], dup["invite_link"], dup["title"],
        )
        # Delete first: copying peer_id/username onto the survivor while the
        # duplicate still holds them violates the partial UNIQUE indexes.
        conn.execute("DELETE FROM destinations WHERE id = ?", (dup_id,))
        conn.execute(
            """
            UPDATE destinations
            SET peer_id = COALESCE(peer_id, ?),
                username = COALESCE(username, ?),
                invite_link = COALESCE(invite_link, ?),
                title = CASE WHEN (title IS NULL OR title = '')
                             THEN ? ELSE title END,
                updated_at = ?
            WHERE id = ?
            """,
            (*dup_fields, now_iso, keep_id),
        )


def update_destination_identity(
    destination_id: int,
    peer_id: Optional[int] = None,
    username: Optional[str] = None,
    title: Optional[str] = None,
    db_path: Optional[str] = None,
) -> Optional[int]:
    """Pin/refresh a destination's canonical identity (F19).

    Called when a caller resolves the chat (picker, auto-join, forward
    delivery): the numeric peer becomes authoritative so a later username
    change/re-registration can never redirect posts, and the stored
    username/title follow the live chat. Merges into another row if the
    resolved identity already exists there. Returns the surviving id.
    """
    _, peer, uname = _identity(None, peer_id, username)
    if peer is None and uname is None and not title:
        return destination_id
    now_iso = datetime.now(timezone.utc).isoformat()
    with db_session(db_path, immediate=True) as conn:
        row = conn.execute(
            "SELECT * FROM destinations WHERE id = ?", (destination_id,)
        ).fetchone()
        if row is None:
            return None
        other = conn.execute(
            """
            SELECT * FROM destinations
            WHERE id != ?
              AND ((? IS NOT NULL AND peer_id = ?)
                OR (? IS NOT NULL AND username = ?))
            ORDER BY id ASC LIMIT 1
            """,
            (destination_id, peer, peer, uname, uname),
        ).fetchone()
        keep_id = destination_id
        if other is not None:
            # The resolved identity already lives on another row: that row
            # is the same group; fold this one into it.
            keep_id = other["id"]
            _merge_destination_rows(conn, keep_id, destination_id)
            row = conn.execute(
                "SELECT * FROM destinations WHERE id = ?", (keep_id,)
            ).fetchone()
        merged_peer = peer if peer is not None else row["peer_id"]
        merged_user = uname if uname is not None else row["username"]
        display_ref = (
            f"@{merged_user}" if merged_user
            else (str(merged_peer) if merged_peer is not None else row["chat_id"])
        )
        conn.execute(
            """
            UPDATE destinations
            SET chat_id = ?, peer_id = ?, username = ?,
                title = CASE WHEN ? IS NOT NULL AND ? != '' THEN ? ELSE title END,
                updated_at = ?
            WHERE id = ?
            """,
            (display_ref, merged_peer, merged_user,
             title, title, (title or "")[:100], now_iso, keep_id),
        )
        return keep_id


def set_destination_invite_link(
    destination_id: int,
    invite_link: str,
    db_path: Optional[str] = None,
    bound_peer_id: Optional[Any] = None,
    verified: bool = False,
) -> bool:
    """Save an invite link BOUND to this destination (F29).

    ``bound_peer_id`` is the peer the link was verified to open (when a
    CheckChatInvite/join proved it); auto-join refuses a stored link whose
    resolved peer does not match this destination, so a pasted link to a
    different group can never pull forwarder accounts into the wrong chat.
    """
    now_iso = datetime.now(timezone.utc).isoformat()
    bound = str(bound_peer_id) if bound_peer_id is not None else None
    with db_session(db_path) as conn:
        cursor = conn.execute(
            "UPDATE destinations SET invite_link = ?, invite_peer_id = ?, "
            "invite_verified = ?, updated_at = ? WHERE id = ?",
            (
                invite_link.strip() if invite_link else None,
                bound,
                1 if verified else 0,
                now_iso,
                destination_id,
            ),
        )
        return cursor.rowcount > 0


def clear_destination_invite_link(
    destination_id: int, db_path: Optional[str] = None
) -> bool:
    """Drop a stored invite link (proved to open a different chat / dead)."""
    now_iso = datetime.now(timezone.utc).isoformat()
    with db_session(db_path) as conn:
        cursor = conn.execute(
            "UPDATE destinations SET invite_link = NULL, invite_peer_id = NULL, "
            "invite_verified = 0, updated_at = ? WHERE id = ?",
            (now_iso, destination_id),
        )
        return cursor.rowcount > 0


def count_pending_forwardings(
    destination_id: Optional[int] = None, db_path: Optional[str] = None
) -> int:
    """Queued (pending) forwards, optionally for one destination (F21)."""
    with db_session(db_path) as conn:
        if destination_id is None:
            row = conn.execute(
                "SELECT COUNT(*) AS c FROM forwardings WHERE status = 'pending'"
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT COUNT(*) AS c FROM forwardings "
                "WHERE status = 'pending' AND destination_id = ?",
                (destination_id,),
            ).fetchone()
        return int(row["c"])


def expire_stale_pending_forwardings(
    destination_id: Optional[int] = None,
    max_age_hours: Optional[float] = None,
    db_path: Optional[str] = None,
) -> int:
    """Expire queued forwards older than the pending max-age (F21).

    Rows become 'cancelled' with an explanatory error (never silently
    delivered late, never silently dropped without a trace). Returns how
    many were expired. ``max_age_hours=0`` disables expiry.
    """
    age = FORWARD_PENDING_MAX_AGE_HOURS if max_age_hours is None else max_age_hours
    if not age or age <= 0:
        return 0
    now = datetime.now(timezone.utc)
    cutoff = (now - timedelta(hours=float(age))).isoformat()
    with db_session(db_path) as conn:
        if destination_id is None:
            cur = conn.execute(
                """
                UPDATE forwardings
                SET status = 'cancelled',
                    error = 'expired: queued too long (pause/backlog policy)',
                    retry_at = NULL, updated_at = ?
                WHERE status = 'pending' AND created_at <= ?
                """,
                (now.isoformat(), cutoff),
            )
        else:
            cur = conn.execute(
                """
                UPDATE forwardings
                SET status = 'cancelled',
                    error = 'expired: queued too long (pause/backlog policy)',
                    retry_at = NULL, updated_at = ?
                WHERE status = 'pending' AND created_at <= ?
                  AND destination_id = ?
                """,
                (now.isoformat(), cutoff, destination_id),
            )
        return cur.rowcount


def set_destination_active(
    destination_id: int,
    active: bool,
    db_path: Optional[str] = None,
    max_pending_age_hours: Optional[float] = None,
) -> bool:
    """Enable/disable a destination by id. Returns True if a row was updated.

    Resuming applies the F21 backlog policy first: queued forwards older
    than the pending max-age expire instead of exploding into the group;
    fresh queued rows still deliver. Resuming the main channel/source as a
    destination is refused (returns False) — see add_destination.
    """
    if active:
        expire_stale_pending_forwardings(
            destination_id, max_pending_age_hours, db_path=db_path
        )
    now_iso = datetime.now(timezone.utc).isoformat()
    with db_session(db_path) as conn:
        if active:
            row = conn.execute(
                "SELECT * FROM destinations WHERE id = ?", (destination_id,)
            ).fetchone()
            if row is None:
                return False
            if _identity_conflict(
                conn, row["peer_id"], row["username"], row["chat_id"]
            ):
                return False
        cursor = conn.execute(
            "UPDATE destinations SET active = ?, updated_at = ? WHERE id = ?",
            (1 if active else 0, now_iso, destination_id),
        )
        return cursor.rowcount > 0


def delete_destination(destination_id: int, db_path: Optional[str] = None) -> bool:
    """Permanently remove a destination. Forwarding history rows are kept.

    Before the row goes, every forwarding row snapshots the destination
    identity (peer/chat ref) so SOLD cleanup can still find and delete the
    forwarded copies afterwards (F11); queued rows are cancelled so they
    can never deliver to a deleted destination.
    """
    now_iso = datetime.now(timezone.utc).isoformat()
    with db_session(db_path, immediate=True) as conn:
        row = conn.execute(
            "SELECT * FROM destinations WHERE id = ?", (destination_id,)
        ).fetchone()
        if row is None:
            return False
        snapshot_ref = (
            str(row["peer_id"]) if row["peer_id"] is not None else row["chat_id"]
        )
        conn.execute(
            """
            UPDATE forwardings
            SET destination_chat_id = COALESCE(destination_chat_id, ?),
                destination_peer_id = COALESCE(destination_peer_id, ?)
            WHERE destination_id = ?
            """,
            (snapshot_ref, row["peer_id"], destination_id),
        )
        conn.execute(
            """
            UPDATE forwardings
            SET status = 'cancelled',
                error = 'cancelled: destination deleted',
                retry_at = NULL, updated_at = ?
            WHERE destination_id = ? AND status IN ('pending', 'forwarding')
            """,
            (now_iso, destination_id),
        )
        cursor = conn.execute(
            "DELETE FROM destinations WHERE id = ?", (destination_id,)
        )
        return cursor.rowcount > 0


def list_destinations(
    active_only: bool = False, db_path: Optional[str] = None
) -> List[Dict[str, Any]]:
    """List all configured destinations, oldest first."""
    query = "SELECT * FROM destinations"
    if active_only:
        query += " WHERE active = 1"
    query += " ORDER BY id ASC"
    with db_session(db_path) as conn:
        rows = conn.execute(query).fetchall()
        return [dict(row) for row in rows]

# DEST-HEALTH: how many recent attempts define a destination's health. Small
# enough that a group banned yesterday is flagged quickly, large enough that one
# bad post does not condemn a healthy destination.
DESTINATION_HEALTH_WINDOW = 50

_TERMINAL_DESTINATION_ERRORS = (
    "invalid peer", "peer id invalid", "chat not found", "not found",
    "username not occupied", "no user has", "can't write", "cannot write",
    "chat write forbidden", "write forbidden", "banned from sending",
    "user banned", "kicked", "not a participant", "left the chat",
    "private and you lack permission", "channel specified is private",
    "you lack permission to access", "forbidden",
)

def _is_terminal_destination_error(error) -> bool:
    text = str(error or "").lower()
    return any(marker in text for marker in _TERMINAL_DESTINATION_ERRORS)

def get_destination_health(
    window: int = DESTINATION_HEALTH_WINDOW,
    db_path: Optional[str] = None,
    destination_id: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """Per-destination forward success/failure health over the recent window.

    Counts only the most recent ``window`` attempts per destination, so a
    destination that recovered is reported healthy again. Includes destinations
    that have never been forwarded to (all counters zero) so the caller can
    show every configured destination.

    Only CONCLUDED attempts are scored. ``pending``/``forwarding`` rows are
    unresolved work, not failures: a destination throttled by Telegram still has
    50 pending rows, and counting those as failures reported healthy groups as
    banned. They are surfaced separately as ``deferred``/``is_throttled``.

    ``consecutive_failures`` counts back from the newest attempt while rows are
    still failing, which is what separates "one flaky post" from "permanently
    banned". A destination with successes in the window but recent consecutive
    failures is flapping, not dead.
    """
    with db_session(db_path) as conn:
        if destination_id is not None:
            rows = conn.execute(
                "SELECT * FROM destinations WHERE id = ? ORDER BY id ASC",
                (int(destination_id),),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM destinations ORDER BY id ASC"
            ).fetchall()
        destinations = [dict(r) for r in rows]
        if not destinations:
            return []

        attempts_by_dest: Dict[int, List[Any]] = {}
        if destination_id is not None:
            attempt_rows = conn.execute(
                """
                SELECT destination_id, status, error, updated_at
                FROM forwardings
                WHERE destination_id = ?
                ORDER BY id DESC
                LIMIT ?
                """,
                (int(destination_id), window),
            ).fetchall()
        else:
            attempt_rows = conn.execute(
                """
                SELECT destination_id, status, error, updated_at
                FROM (
                    SELECT destination_id, status, error, updated_at, id,
                           ROW_NUMBER() OVER (
                               PARTITION BY destination_id ORDER BY id DESC
                           ) AS rn
                    FROM forwardings
                )
                WHERE rn <= ?
                ORDER BY destination_id ASC, id DESC
                """,
                (window,),
            ).fetchall()

        for a in attempt_rows:
            attempts_by_dest.setdefault(a["destination_id"], []).append(a)

        for dest in destinations:
            attempts = attempts_by_dest.get(dest["id"], [])

            successes = sum(1 for a in attempts if a["status"] == "forwarded")
            failures = sum(1 for a in attempts if a["status"] == "failed")
            deferred = sum(
                1 for a in attempts if a["status"] in ("pending", "forwarding")
            )
            total = successes + failures

            consecutive = 0
            for a in attempts:  # newest first
                if a["status"] == "forwarded":
                    break
                if a["status"] == "failed":
                    consecutive += 1
                # Unresolved rows are neither a success nor a failure, so they
                # neither extend nor break a run of real failures.

            last_success = next(
                (a["updated_at"] for a in attempts if a["status"] == "forwarded"),
                None,
            )
            last_error = next(
                (a["error"] for a in attempts if a["status"] == "failed" and a["error"]),
                None,
            )
            newest = attempts[0] if attempts else None
            is_throttled = bool(
                newest
                and newest["status"] == "pending"
                and str(newest["error"] or "").startswith("throttled")
            )

            dest["attempts"] = total
            dest["successes"] = successes
            dest["failures"] = failures
            dest["deferred"] = deferred
            dest["fail_pct"] = round(100.0 * failures / total, 1) if total else 0.0
            dest["consecutive_failures"] = consecutive
            dest["last_success_at"] = last_success
            dest["last_error"] = last_error
            dest["is_throttled"] = is_throttled

            # Terminal errors are dead immediately, even on the first post
            # after auto-discovery: retrying will never fix an invalid peer,
            # a write ban, or a chat we were kicked from. Ordinary failures
            # still need a real sample before condemning a destination.
            latest_concluded = next(
                (a for a in attempts if a["status"] in ("forwarded", "failed")),
                None,
            )
            terminal = bool(
                latest_concluded
                and latest_concluded["status"] == "failed"
                and _is_terminal_destination_error(latest_concluded["error"])
            )
            dest["is_dead"] = terminal or (total >= 5 and successes == 0)
            dest["is_flapping"] = (
                not dest["is_dead"]
                and total >= 5 and successes > 0 and consecutive >= 3
            )
            # Pending/unverified is yellow, never part of Delete-all-red.
            dest["is_waiting"] = not dest["is_dead"] and deferred > 0
            dest["health_status"] = (
                "dead" if dest["is_dead"]
                else "waiting" if dest["is_waiting"] or dest["is_flapping"]
                else "ok"
            )
        return destinations

def get_destination_by_id(
    destination_id: int, db_path: Optional[str] = None, with_health: bool = False
) -> Optional[Dict[str, Any]]:
    """Return one destination row by its primary key.

    ``with_health`` merges in the same delivery-health fields as
    get_destination_health(), for admin screens that render a single row.
    """
    if not with_health:
        with db_session(db_path) as conn:
            row = conn.execute(
                "SELECT * FROM destinations WHERE id = ?", (destination_id,)
            ).fetchone()
            return dict(row) if row else None
    matches = get_destination_health(db_path=db_path, destination_id=destination_id)
    return matches[0] if matches else None

FORWARD_MAX_RETRIES = 8
FORWARD_RETRY_BASE_SECONDS = 30
FORWARD_RETRY_CAP_SECONDS = 3600

def _forward_retry_at(retry_count: int) -> str:
    """Wall-clock time after which a transient failure may be retried.

    Exponential backoff capped at one hour so a destination that is briefly
    down is retried soon, but the worker never hot-loops on it. The next retry
    only becomes due after `retry_count` failures, so SQLite never thrashes.
    """
    delay = min(
        FORWARD_RETRY_BASE_SECONDS * (2 ** max(retry_count - 1, 0)),
        FORWARD_RETRY_CAP_SECONDS,
    )
    return (datetime.now(timezone.utc) + timedelta(seconds=delay)).isoformat()

def queue_forwarding(
    listing_id: int,
    published_chat_id,
    published_message_id: int,
    db_path: Optional[str] = None,
) -> int:
    """Record pending forwarding work for ONE bot-published message.

    Called ONLY from the successful-publication path (never from channel
    monitoring), one row is created per ACTIVE destination. Re-queuing is a
    no-op (UNIQUE(published_chat_id, published_message_id, destination_id)) so
    publish bookkeeping retries and process restarts can never forward twice.
    Returns the number of new rows created (0 when everything was already
    queued or no destinations are enabled).

    Defense in depth (F18): a destination that IS the published channel is
    skipped even if such a row somehow exists, and a sold listing queues
    nothing. The destination identity is snapshotted onto each row (F11).
    """
    destinations = list_destinations(active_only=True, db_path=db_path)
    if not destinations:
        return 0
    now_iso = datetime.now(timezone.utc).isoformat()
    created = 0
    with db_session(db_path) as conn:
        listing = conn.execute(
            "SELECT status, published_chat_id FROM listings WHERE id = ?",
            (listing_id,),
        ).fetchone()
        if listing is not None and listing["status"] == "sold":
            return 0
        if listing is not None and not listing["published_chat_id"]:
            conn.execute(
                "UPDATE listings SET published_chat_id = ? WHERE id = ?",
                (str(published_chat_id), listing_id),
            )
        for dest in destinations:
            if destination_matches_ref(dest, published_chat_id):
                continue
            snapshot_ref = (
                str(dest["peer_id"]) if dest.get("peer_id") is not None
                else dest["chat_id"]
            )
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO forwardings
                    (listing_id, published_chat_id, published_message_id,
                     destination_id, destination_chat_id, destination_peer_id,
                     status, retry_count, created_at, updated_at,
                     destination_chat_id_snapshot)
                VALUES (?, ?, ?, ?, ?, ?, 'pending', 0, ?, ?, ?)
                """,
                (
                    listing_id,
                    str(published_chat_id),
                    int(published_message_id),
                    dest["id"],
                    snapshot_ref,
                    dest.get("peer_id"),
                    now_iso,
                    now_iso,
                    str(dest["chat_id"]),
                ),
            )
            created += cur.rowcount
    return created


def get_pending_forwardings(
    limit: int = 10, db_path: Optional[str] = None
) -> List[Dict[str, Any]]:
    """Rows ready to forward now, oldest first, only for ACTIVE destinations.

    'Ready' means rate-limit/backoff (retry_at) is in the past or unset. A row
    whose destination was deleted or disabled stops matching the JOIN, so the
    worker never forwards to a chat the admin turned off; a sold listing's
    rows are likewise excluded (F9). ``destination_chat_id`` is the canonical
    peer ref (numeric peer_id when known, F19), never a stale '@username'.

    Per-destination ordering (F25): a row is NOT ready while an earlier row
    for the same destination is still pending/forwarding — posts can no
    longer overtake each other inside one group just because they rode
    different forwarder accounts. Album siblings (same listing) are exempt
    from blocking each other: they travel as one unit, in order.
    """
    now_iso = datetime.now(timezone.utc).isoformat()
    with db_session(db_path) as conn:
        rows = conn.execute(
            """
            SELECT f.*,
                   COALESCE(CAST(d.peer_id AS TEXT), d.chat_id)
                       AS destination_chat_id,
                   d.peer_id AS destination_peer_id,
                   d.username AS destination_username,
                   d.title AS destination_title
            FROM forwardings f
            JOIN destinations d ON d.id = f.destination_id
            LEFT JOIN listings l ON l.id = f.listing_id
            WHERE f.status = 'pending'
              AND d.active = 1
              AND (l.id IS NULL OR l.status != 'sold')
              AND (f.retry_at IS NULL OR f.retry_at <= ?)
              AND NOT EXISTS (
                    SELECT 1 FROM forwardings earlier
                    WHERE earlier.destination_id = f.destination_id
                      AND earlier.id < f.id
                      AND earlier.status IN ('pending', 'forwarding')
                      AND (earlier.listing_id IS NULL
                           OR f.listing_id IS NULL
                           OR earlier.listing_id != f.listing_id)
              )
            ORDER BY f.id ASC
            LIMIT ?
            """,
            (now_iso, limit),
        ).fetchall()
        return [dict(row) for row in rows]


def mark_forwarded(
    forwarding_id: int,
    destination_message_id: Any = None,
    db_path: Optional[str] = None,
    forwarded_by: Optional[str] = None,
) -> None:
    """Record a successfully forwarded message, storing destination_message_id if provided.

    ``forwarded_by`` is the identity of the account that actually sent the copy
    (its Telethon session name). SOLD cleanup deletes each copy with the account
    that sent it, because a group member cannot delete another account's
    message; a row without it falls back to the first pool account.
    """
    dest_msg_id = None
    real_db_path = db_path
    if isinstance(destination_message_id, int):
        dest_msg_id = destination_message_id
    elif isinstance(destination_message_id, str) and real_db_path is None:
        real_db_path = destination_message_id

    now_iso = datetime.now(timezone.utc).isoformat()
    with db_session(real_db_path) as conn:
        if dest_msg_id is not None:
            conn.execute(
                """
                UPDATE forwardings
                SET status = 'forwarded', error = NULL, retry_at = NULL,
                    destination_message_id = ?, forwarded_at = ?, updated_at = ?,
                    forwarded_by = COALESCE(?, forwarded_by)
                WHERE id = ?
                """,
                (int(dest_msg_id), now_iso, now_iso, forwarded_by, forwarding_id),
            )
        else:
            conn.execute(
                """
                UPDATE forwardings
                SET status = 'forwarded', error = NULL, retry_at = NULL,
                    forwarded_at = ?, updated_at = ?,
                    forwarded_by = COALESCE(?, forwarded_by)
                WHERE id = ?
                """,
                (now_iso, now_iso, forwarded_by, forwarding_id),
            )


def mark_forward_failed(
    forwarding_id: int,
    error: str,
    permanent: bool = False,
    db_path: Optional[str] = None,
) -> None:
    """Record a failed forward.

    Permanent failures (permission errors, deleted/invalid chat, bot removed)
    are failed immediately and are never retried. Transient failures bump the
    retry count and stay 'pending' with a backoff (retry_at); after
    FORWARD_MAX_RETRIES they are marked failed permanently so a dead destination
    does not grind the queue forever. A row cancelled meanwhile (Sold /
    destination deleted) is never resurrected.
    """
    now_iso = datetime.now(timezone.utc).isoformat()
    if not permanent:
        with db_session(db_path) as conn:
            row = conn.execute(
                "SELECT retry_count, status FROM forwardings WHERE id = ?",
                (forwarding_id,),
            ).fetchone()
            if row is None or row["status"] not in ("pending", "forwarding"):
                return
            retry_count = (row["retry_count"] or 0) + 1
        if retry_count < FORWARD_MAX_RETRIES:
            with db_session(db_path) as conn:
                conn.execute(
                    """
                    UPDATE forwardings
                    SET status = 'pending', error = ?, retry_count = ?, retry_at = ?,
                        updated_at = ?
                    WHERE id = ? AND status IN ('pending', 'forwarding')
                    """,
                    (error[:500], retry_count, _forward_retry_at(retry_count), now_iso, forwarding_id),
                )
            return
    with db_session(db_path) as conn:
        conn.execute(
            """
            UPDATE forwardings
            SET status = 'failed', error = ?, retry_at = NULL, updated_at = ?
            WHERE id = ? AND status IN ('pending', 'forwarding')
            """,
            (error[:500], now_iso, forwarding_id),
        )


def defer_forwarding(
    forwarding_id: int,
    error: str,
    delay_seconds: int,
    db_path: Optional[str] = None,
) -> None:
    """Push a row's next attempt out WITHOUT consuming its retry budget.

    DEST-2: a FloodWait is the account being throttled, not the destination
    being broken. Counting it against FORWARD_MAX_RETRIES meant a burst of
    throttling burned all 8 attempts and marked a perfectly healthy
    destination dead. This defers the row instead, so the same budget is still
    available if the destination is genuinely broken later.

    F28: deferrals are counted and capped (FORWARD_MAX_DEFERRALS) so a
    disconnected account / unverifiable destination cannot defer silently
    forever — the row fails loudly instead. Cancelled rows stay cancelled.
    """
    now = datetime.now(timezone.utc)
    retry_at = (now + timedelta(seconds=max(1, delay_seconds))).isoformat()
    with db_session(db_path, immediate=True) as conn:
        row = conn.execute(
            "SELECT status, defer_count FROM forwardings WHERE id = ?",
            (forwarding_id,),
        ).fetchone()
        if row is None or row["status"] not in ("pending", "forwarding"):
            return
        defer_count = (row["defer_count"] or 0) + 1
        if FORWARD_MAX_DEFERRALS and defer_count > FORWARD_MAX_DEFERRALS:
            conn.execute(
                """
                UPDATE forwardings
                SET status = 'failed', defer_count = ?, retry_at = NULL,
                    error = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    defer_count,
                    f"deferred {defer_count}x without delivering "
                    f"(cap {FORWARD_MAX_DEFERRALS}): {error}"[:500],
                    now.isoformat(),
                    forwarding_id,
                ),
            )
            return
        conn.execute(
            """
            UPDATE forwardings
            SET status = 'pending', error = ?, retry_count = retry_count,
                defer_count = ?, retry_at = ?, updated_at = ?
            WHERE id = ?
            """,
            (error[:500], defer_count, retry_at, now.isoformat(), forwarding_id),
        )


def claim_forwarding(forwarding_id: int, db_path: Optional[str] = None) -> bool:
    """Atomically claim one pending forwarding row before the external forward.

    The transient status 'forwarding' is the once-only claim: a second worker
    or a post-crash retry sees the row non-claimable and cannot forward it
    again. The claim RECHECKS at claim time (F9) that the destination is
    still active, is not the published channel itself, and the listing has
    not been sold since the drain snapshot was taken. Returns True only for
    the single winner.
    """
    now_iso = datetime.now(timezone.utc).isoformat()
    with db_session(db_path, immediate=True) as conn:
        row = conn.execute(
            """
            SELECT f.*, d.active AS dest_active, d.peer_id AS dest_peer_id,
                   d.username AS dest_username, d.chat_id AS dest_chat_id,
                   l.status AS listing_status
            FROM forwardings f
            LEFT JOIN destinations d ON d.id = f.destination_id
            LEFT JOIN listings l ON l.id = f.listing_id
            WHERE f.id = ?
            """,
            (forwarding_id,),
        ).fetchone()
        if row is None or row["status"] != "pending":
            return False
        if row["retry_at"] and row["retry_at"] > now_iso:
            return False
        if not row["dest_active"]:
            return False
        if row["listing_status"] == "sold":
            return False
        dest = {
            "peer_id": row["dest_peer_id"],
            "username": row["dest_username"],
            "chat_id": row["dest_chat_id"],
        }
        if destination_matches_ref(dest, row["published_chat_id"]):
            return False
        cursor = conn.execute(
            """
            UPDATE forwardings
            SET status = 'forwarding', updated_at = ?
            WHERE id = ? AND status = 'pending'
            """,
            (now_iso, forwarding_id),
        )
        return cursor.rowcount > 0


def forwarding_still_claimed(
    forwarding_id: int, db_path: Optional[str] = None
) -> bool:
    """True while a claimed row is still ours to send (F9).

    Sold / destination-delete cancel 'forwarding' rows; the delivery loop
    rechecks this before every account attempt so a copy is never sent
    after the cancellation landed.
    """
    with db_session(db_path) as conn:
        row = conn.execute(
            """
            SELECT f.status, l.status AS listing_status
            FROM forwardings f
            LEFT JOIN listings l ON l.id = f.listing_id
            WHERE f.id = ?
            """,
            (forwarding_id,),
        ).fetchone()
        return bool(
            row and row["status"] == "forwarding"
            and row["listing_status"] != "sold"
        )


def touch_forwarding_claim(
    forwarding_id: int, db_path: Optional[str] = None
) -> bool:
    """Heartbeat a forwarding claim so the stale-claim sweeper (F8) only
    resets claims whose owner actually died, not slow FloodWait sleeps."""
    now_iso = datetime.now(timezone.utc).isoformat()
    with db_session(db_path) as conn:
        cur = conn.execute(
            "UPDATE forwardings SET updated_at = ? "
            "WHERE id = ? AND status = 'forwarding'",
            (now_iso, forwarding_id),
        )
        return cur.rowcount > 0


def reset_stale_forward_claims(
    grace_seconds: int = 300, db_path: Optional[str] = None
) -> int:
    """Release forward rows stuck in 'forwarding' (crash between claim + forward).

    Runs at startup AND periodically from the forwarding worker (F8), so a
    row claimed seconds before a fast restart is still recovered. Rows are
    restored to 'pending' with ``error`` set to the marker
    ``'stale_claim_reset'`` so the drain loop KNOWS a previous attempt may
    have actually landed and must VERIFY against the destination before
    forwarding again — a blind resend could duplicate a forward that
    succeeded right before the crash. Rows for sold listings or deleted
    destinations are cancelled instead of revived.
    """
    cutoff = (datetime.now(timezone.utc) - timedelta(seconds=grace_seconds)).isoformat()
    now_iso = datetime.now(timezone.utc).isoformat()
    with db_session(db_path, immediate=True) as conn:
        conn.execute(
            """
            UPDATE forwardings
            SET status = 'cancelled', retry_at = NULL, updated_at = ?
            WHERE status = 'forwarding' AND updated_at <= ?
              AND (NOT EXISTS (SELECT 1 FROM destinations d
                               WHERE d.id = forwardings.destination_id)
                   OR EXISTS (SELECT 1 FROM listings l
                              WHERE l.id = forwardings.listing_id
                                AND l.status = 'sold'))
            """,
            (now_iso, cutoff),
        )
        cur = conn.execute(
            """
            UPDATE forwardings
            SET status = 'pending', error = 'stale_claim_reset',
                retry_at = NULL, updated_at = ?
            WHERE status = 'forwarding' AND updated_at <= ?
            """,
            (now_iso, cutoff),
        )
        return cur.rowcount


def get_forwardings_for_listing(
    listing_id: int, db_path: Optional[str] = None
) -> List[Dict[str, Any]]:
    """All forwardings for a listing, INCLUDING deleted destinations (F11).

    LEFT JOIN + the identity snapshot on each row mean SOLD cleanup still
    sees (and can delete) copies in groups whose destination row was
    removed; ``destination_chat_id`` is the canonical peer ref. Deleting a
    destination must not orphan its copies from Sold/Edit cleanup.
    """
    with db_session(db_path) as conn:
        rows = conn.execute(
            """
            SELECT f.*,
                   COALESCE(CAST(d.peer_id AS TEXT), d.chat_id,
                            f.destination_chat_id,
                            f.destination_chat_id_snapshot)
                       AS destination_chat_id,
                   COALESCE(d.peer_id, f.destination_peer_id)
                       AS destination_peer_id,
                   d.username AS destination_username,
                   d.title AS destination_title
            FROM forwardings f
            LEFT JOIN destinations d ON d.id = f.destination_id
            WHERE f.listing_id = ?
            ORDER BY f.id ASC
            """,
            (listing_id,),
        ).fetchall()
        return [dict(row) for row in rows]


def cancel_pending_forwardings_for_listing(
    listing_id: int, db_path: Optional[str] = None
) -> int:
    """Cancel queued AND in-flight forwardings when a listing is sold (F9).

    'forwarding' rows are cancelled too: the delivery loop rechecks its
    claim before each send, so a claimed-but-unsent copy never lands after
    Sold. They are also flagged delete_status='pending': if a copy had
    already landed (recorded 'forwarded' by the sender), the tracked
    delete (and its retry button) still owns removing it.
    """
    now_iso = datetime.now(timezone.utc).isoformat()
    with db_session(db_path) as conn:
        cur = conn.execute(
            """
            UPDATE forwardings
            SET status = 'cancelled', retry_at = NULL, updated_at = ?,
                delete_status = CASE
                    WHEN status = 'forwarding'
                    THEN COALESCE(delete_status, 'pending')
                    ELSE delete_status END
            WHERE listing_id = ? AND status IN ('pending', 'forwarding')
            """,
            (now_iso, listing_id),
        )
        return cur.rowcount


# ---------------------------------------------------------------------------
# Per-copy Sold-delete / Edit tracking, claim release, account cooldowns
# (F16/F17/F29)
# ---------------------------------------------------------------------------

def mark_forwarding_delete_result(
    forwarding_id: int,
    status: str,
    error: Optional[str] = None,
    db_path: Optional[str] = None,
) -> None:
    """Record one forwarded copy's Sold-delete outcome.

    status: 'deleted' (confirmed), 'failed' (attempted, still there —
    retryable), 'unknown' (could not prove either way). Attempts are
    counted so the report/retry is honest per copy, not per listing.
    """
    now_iso = datetime.now(timezone.utc).isoformat()
    with db_session(db_path) as conn:
        conn.execute(
            """
            UPDATE forwardings
            SET delete_status = ?, delete_error = ?,
                delete_attempts = delete_attempts + 1,
                delete_updated_at = ?, updated_at = ?
            WHERE id = ?
            """,
            (status, str(error)[:500] if error else None,
             now_iso, now_iso, forwarding_id),
        )


def mark_forwarding_edit_result(
    forwarding_id: int,
    status: str,
    error: Optional[str] = None,
    db_path: Optional[str] = None,
) -> None:
    """Record one forwarded copy's edit-sync outcome ('edited'/'stale')."""
    now_iso = datetime.now(timezone.utc).isoformat()
    with db_session(db_path) as conn:
        conn.execute(
            """
            UPDATE forwardings
            SET edit_status = ?, edit_error = ?,
                edit_attempts = edit_attempts + 1,
                edit_updated_at = ?, updated_at = ?
            WHERE id = ?
            """,
            (status, str(error)[:500] if error else None,
             now_iso, now_iso, forwarding_id),
        )


def set_forwardings_edit_stale(
    listing_id: int, db_path: Optional[str] = None
) -> int:
    """Flag every forwarded copy of a listing stale before an edit sync.

    Set BEFORE attempting edits: a crash mid-sync leaves the copies marked
    stale (retryable) instead of silently outdated.
    """
    now_iso = datetime.now(timezone.utc).isoformat()
    with db_session(db_path) as conn:
        cur = conn.execute(
            """
            UPDATE forwardings
            SET edit_status = 'stale', edit_updated_at = ?, updated_at = ?
            WHERE listing_id = ? AND status = 'forwarded'
            """,
            (now_iso, now_iso, listing_id),
        )
        return cur.rowcount


# Clearer alias; the historical name above is kept for existing callers.
cancel_forwardings_for_listing = cancel_pending_forwardings_for_listing


def reconcile_forwardings(
    db_path: Optional[str] = None,
    max_age_hours: Optional[float] = None,
    stale_claim_grace_seconds: int = 300,
    limit: int = 50,
) -> Dict[str, int]:
    """Periodic reconciliation sweeper (F7/F8/F9/F21). Idempotent.

    - expires queued forwards older than the pending max-age;
    - cancels queued rows for sold listings;
    - resets stale 'forwarding' claims (verify-before-resend marker);
    - queues missing forward rows for recently published listings whose
      fan-out never happened (crash between 'published' and queueing) or
      only partially happened. Only destinations that already existed at
      publish time are backfilled — a newly added group never receives a
      backlog of old posts — and only within the pending max-age window.
    Returns counts: {queued, expired, cancelled_sold, stale_reset}.
    """
    import json as _json

    age = FORWARD_PENDING_MAX_AGE_HOURS if max_age_hours is None else max_age_hours
    expired = expire_stale_pending_forwardings(None, age, db_path=db_path)
    stale_reset = reset_stale_forward_claims(
        stale_claim_grace_seconds, db_path=db_path
    )
    now = datetime.now(timezone.utc)
    now_iso = now.isoformat()
    window_start = (
        (now - timedelta(hours=float(age))).isoformat()
        if age and age > 0 else "1970-01-01T00:00:00+00:00"
    )
    queued = 0
    with db_session(db_path, immediate=True) as conn:
        cur = conn.execute(
            """
            UPDATE forwardings
            SET status = 'cancelled', retry_at = NULL, updated_at = ?
            WHERE status = 'pending'
              AND EXISTS (SELECT 1 FROM listings l
                          WHERE l.id = forwardings.listing_id
                            AND l.status = 'sold')
            """,
            (now_iso,),
        )
        cancelled_sold = cur.rowcount

        destinations = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM destinations WHERE active = 1 ORDER BY id ASC"
            )
        ]
        if not destinations:
            return {
                "queued": 0, "expired": expired,
                "cancelled_sold": cancelled_sold, "stale_reset": stale_reset,
            }
        main_ref = _main_channel_ref(conn)
        listings = conn.execute(
            """
            SELECT * FROM listings
            WHERE status = 'published'
              AND published_message_id IS NOT NULL
              AND COALESCE(published_at, updated_at) >= ?
            ORDER BY id ASC LIMIT ?
            """,
            (window_start, int(limit)),
        ).fetchall()
        for listing in listings:
            published_chat = listing["published_chat_id"] or main_ref
            if not published_chat:
                continue
            if not listing["published_chat_id"]:
                conn.execute(
                    "UPDATE listings SET published_chat_id = ? WHERE id = ?",
                    (published_chat, listing["id"]),
                )
            published_at = listing["published_at"] or listing["updated_at"]
            message_ids = [int(listing["published_message_id"])]
            raw_photos = listing["published_photo_message_ids"]
            if raw_photos:
                try:
                    for extra in _json.loads(raw_photos):
                        if int(extra) not in message_ids:
                            message_ids.append(int(extra))
                except (TypeError, ValueError):
                    pass
            for dest in destinations:
                if destination_matches_ref(dest, published_chat):
                    continue
                # Destination must have existed at publish time (small
                # slack for same-second add/publish races).
                if dest["created_at"] and published_at:
                    try:
                        dest_created = datetime.fromisoformat(dest["created_at"])
                        pub_at = datetime.fromisoformat(published_at)
                        if dest_created > pub_at + timedelta(seconds=60):
                            continue
                    except ValueError:
                        pass
                snapshot_ref = (
                    str(dest["peer_id"]) if dest.get("peer_id") is not None
                    else dest["chat_id"]
                )
                for message_id in message_ids:
                    cur = conn.execute(
                        """
                        INSERT OR IGNORE INTO forwardings
                            (listing_id, published_chat_id,
                             published_message_id, destination_id,
                             destination_chat_id, destination_peer_id,
                             status, retry_count, created_at, updated_at,
                             destination_chat_id_snapshot)
                        VALUES (?, ?, ?, ?, ?, ?, 'pending', 0, ?, ?, ?)
                        """,
                        (
                            listing["id"], str(published_chat), message_id,
                            dest["id"], snapshot_ref, dest.get("peer_id"),
                            published_at or now_iso, now_iso,
                            str(dest["chat_id"]),
                        ),
                    )
                    queued += cur.rowcount
    return {
        "queued": queued, "expired": expired,
        "cancelled_sold": cancelled_sold, "stale_reset": stale_reset,
    }
def release_forward_claim(
    forwarding_id: int, db_path: Optional[str] = None
) -> bool:
    """Hand a claimed-but-never-attempted row back to pending.

    Used when an album group cannot claim every sibling: nothing was sent,
    so no verify marker is needed — unlike a crash after the send.
    """
    now_iso = datetime.now(timezone.utc).isoformat()
    with db_session(db_path) as conn:
        cur = conn.execute(
            """
            UPDATE forwardings
            SET status = 'pending', retry_at = NULL, updated_at = ?
            WHERE id = ? AND status = 'forwarding'
            """,
            (now_iso, forwarding_id),
        )
        return cur.rowcount > 0


def set_account_cooldown(
    identity: str,
    cooldown_until_iso: str,
    reason: str = "",
    db_path: Optional[str] = None,
) -> None:
    """Persist a forwarder account's PEER_FLOOD/FloodWait deadline (F29),
    so a restart does not immediately re-probe a restricted account."""
    if not identity:
        return
    now_iso = datetime.now(timezone.utc).isoformat()
    with db_session(db_path) as conn:
        conn.execute(
            """
            INSERT INTO account_cooldowns
                (identity, cooldown_until, reason, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(identity) DO UPDATE SET
                cooldown_until = MAX(account_cooldowns.cooldown_until,
                                     excluded.cooldown_until),
                reason = excluded.reason,
                updated_at = excluded.updated_at
            """,
            (str(identity), cooldown_until_iso, reason or "", now_iso),
        )


def get_account_cooldown(
    identity: str, db_path: Optional[str] = None
) -> Optional[Dict[str, Any]]:
    """Persisted cooldown row for an account identity, or None."""
    if not identity:
        return None
    with db_session(db_path) as conn:
        row = conn.execute(
            "SELECT * FROM account_cooldowns WHERE identity = ?",
            (str(identity),),
        ).fetchone()
        return dict(row) if row else None


def clear_account_cooldown(
    identity: str, db_path: Optional[str] = None
) -> None:
    if not identity:
        return
    with db_session(db_path) as conn:
        conn.execute(
            "DELETE FROM account_cooldowns WHERE identity = ?",
            (str(identity),),
        )
