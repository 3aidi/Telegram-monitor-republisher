"""Forwarder accounts pool repository.

Identity is the Telegram ``user_id`` when known: session_name is only a file
on disk, so the same account logged in twice under two session files must
collapse to ONE row (the newer session supersedes), never two pool entries
that double-forward and double-join. ``status``/``cooldown_until`` persist
health (ok / restricted / unauthorized / dead / paused / duplicate /
rejected_main) so a restart does not re-probe a known-bad account blind.
"""

from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from .base import (
    db_session,
)

# Statuses that must never be handed forwarding/join work.
FORWARD_ACCOUNT_BAD_STATUSES = (
    "unauthorized", "dead", "paused", "duplicate", "rejected_main",
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def add_forward_account(
    session_name: str,
    phone: Optional[str] = None,
    username: Optional[str] = None,
    display_name: Optional[str] = None,
    active: bool = True,
    db_path: Optional[str] = None,
    user_id: Optional[int] = None,
    status: Optional[str] = None,
) -> int:
    """Register or update a forwarder session account.

    Dedupes by ``user_id`` first, then by phone when the existing row has no
    user_id yet: re-adding the same Telegram account updates the existing
    row (and points it at the newest session file) instead of creating a
    second pool entry.
    """
    clean_session = (session_name or "").strip()
    if not clean_session:
        raise ValueError("Forwarder account requires a non-empty session name")

    clean_phone = (phone or "").strip() or None
    clean_username = (username or "").strip().lstrip("@") or None
    clean_display = (display_name or "").strip() or None
    clean_user_id = int(user_id) if user_id else None
    active_int = 1 if active else 0
    now_iso = _now_iso()

    with db_session(db_path) as conn:
        existing = None
        if clean_user_id is not None:
            existing = conn.execute(
                "SELECT * FROM forward_accounts WHERE user_id = ?",
                (clean_user_id,),
            ).fetchone()
        if existing is None and clean_phone:
            # Phone is only a dedupe key while identity is unproven; once a
            # row carries a different user_id it is a different account.
            existing = conn.execute(
                "SELECT * FROM forward_accounts WHERE phone = ? "
                "AND (user_id IS NULL OR user_id = ?)",
                (clean_phone, clean_user_id),
            ).fetchone()
        if existing is not None and existing["session_name"] != clean_session:
            # Same account, newer session file: supersede in place. Drop any
            # stale row that already claims the new session name first so the
            # UNIQUE(session_name) update cannot collide.
            conn.execute(
                "DELETE FROM forward_accounts WHERE session_name = ? AND id != ?",
                (clean_session, existing["id"]),
            )
            conn.execute(
                """
                UPDATE forward_accounts SET
                    session_name = ?,
                    phone = COALESCE(?, phone),
                    username = COALESCE(?, username),
                    display_name = COALESCE(?, display_name),
                    user_id = COALESCE(?, user_id),
                    active = ?,
                    status = COALESCE(?, status),
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    clean_session, clean_phone, clean_username, clean_display,
                    clean_user_id, active_int, status, now_iso, existing["id"],
                ),
            )
            return existing["id"]
        conn.execute(
            """
            INSERT INTO forward_accounts (
                session_name, phone, username, display_name, active,
                user_id, status, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, COALESCE(?, 'unknown'), ?, ?)
            ON CONFLICT(session_name) DO UPDATE SET
                phone = COALESCE(excluded.phone, forward_accounts.phone),
                username = COALESCE(excluded.username, forward_accounts.username),
                display_name = COALESCE(excluded.display_name, forward_accounts.display_name),
                user_id = COALESCE(excluded.user_id, forward_accounts.user_id),
                status = COALESCE(?, forward_accounts.status),
                active = excluded.active,
                updated_at = excluded.updated_at
            """,
            (
                clean_session, clean_phone, clean_username, clean_display,
                active_int, clean_user_id, status, now_iso, now_iso, status,
            ),
        )
        row = conn.execute(
            "SELECT id FROM forward_accounts WHERE session_name = ?", (clean_session,)
        ).fetchone()
        return row["id"] if row else None


def list_forward_accounts(
    active_only: bool = False, db_path: Optional[str] = None
) -> List[Dict[str, Any]]:
    """List all registered forwarder accounts ordered by id."""
    query = "SELECT * FROM forward_accounts"
    if active_only:
        query += " WHERE active = 1"
    query += " ORDER BY id ASC"
    with db_session(db_path) as conn:
        rows = conn.execute(query).fetchall()
        return [dict(row) for row in rows]


def get_forward_account_by_session(
    session_name: str, db_path: Optional[str] = None
) -> Optional[Dict[str, Any]]:
    if not session_name:
        return None
    with db_session(db_path) as conn:
        row = conn.execute(
            "SELECT * FROM forward_accounts WHERE session_name = ?",
            (str(session_name).strip(),),
        ).fetchone()
        return dict(row) if row else None


def get_forward_account_by_user_id(
    user_id: int, db_path: Optional[str] = None
) -> Optional[Dict[str, Any]]:
    if not user_id:
        return None
    with db_session(db_path) as conn:
        row = conn.execute(
            "SELECT * FROM forward_accounts WHERE user_id = ?", (int(user_id),)
        ).fetchone()
        return dict(row) if row else None


def set_forward_account_status(
    session_name: str,
    status: str,
    reason: Optional[str] = None,
    user_id: Optional[int] = None,
    db_path: Optional[str] = None,
) -> bool:
    """Persist health status (+identity when learned) for one account."""
    if not session_name or not status:
        return False
    now_iso = _now_iso()
    with db_session(db_path) as conn:
        # A user_id that already belongs to another row must not crash the
        # unique index; identity merge is add_forward_account's job.
        clash = None
        if user_id:
            clash = conn.execute(
                "SELECT id FROM forward_accounts WHERE user_id = ? "
                "AND session_name != ?",
                (int(user_id), str(session_name).strip()),
            ).fetchone()
        cursor = conn.execute(
            """
            UPDATE forward_accounts SET
                status = ?, status_reason = ?,
                user_id = CASE WHEN ? IS NULL THEN user_id ELSE ? END,
                last_checked_at = ?, updated_at = ?
            WHERE session_name = ?
            """,
            (
                status, reason,
                None if clash else (int(user_id) if user_id else None),
                int(user_id) if user_id else None,
                now_iso, now_iso, str(session_name).strip(),
            ),
        )
        return cursor.rowcount > 0


def set_forward_account_cooldown(
    session_name: str,
    cooldown_until: Optional[str],
    reason: Optional[str] = None,
    db_path: Optional[str] = None,
) -> bool:
    """Persist (or clear, with None) an account's restriction cooldown."""
    if not session_name:
        return False
    with db_session(db_path) as conn:
        cursor = conn.execute(
            "UPDATE forward_accounts SET cooldown_until = ?, "
            "status_reason = COALESCE(?, status_reason), updated_at = ? "
            "WHERE session_name = ?",
            (cooldown_until, reason, _now_iso(), str(session_name).strip()),
        )
        return cursor.rowcount > 0


def set_forward_account_active(
    account_id: int,
    active: bool,
    status: Optional[str] = None,
    db_path: Optional[str] = None,
) -> bool:
    """Pause/resume one account without deleting its session."""
    with db_session(db_path) as conn:
        cursor = conn.execute(
            "UPDATE forward_accounts SET active = ?, "
            "status = COALESCE(?, status), updated_at = ? WHERE id = ?",
            (1 if active else 0, status, _now_iso(), int(account_id)),
        )
        return cursor.rowcount > 0


def record_forward_join(
    session_name: str,
    day: Optional[str] = None,
    db_path: Optional[str] = None,
) -> int:
    """Count one verified join against today's total; returns the new total.

    The counter resets when the UTC day rolls over. Unknown sessions (no DB
    row) return 0 and are not capped by the caller.
    """
    if not session_name:
        return 0
    today = day or datetime.now(timezone.utc).date().isoformat()
    with db_session(db_path) as conn:
        row = conn.execute(
            "SELECT join_day, joins_today FROM forward_accounts "
            "WHERE session_name = ?",
            (str(session_name).strip(),),
        ).fetchone()
        if row is None:
            return 0
        count = (int(row["joins_today"] or 0) + 1) if row["join_day"] == today else 1
        conn.execute(
            "UPDATE forward_accounts SET join_day = ?, joins_today = ?, "
            "updated_at = ? WHERE session_name = ?",
            (today, count, _now_iso(), str(session_name).strip()),
        )
        return count


def delete_forward_account(
    account_id: int, db_path: Optional[str] = None
) -> bool:
    """Permanently remove a forwarder account record."""
    with db_session(db_path) as conn:
        cursor = conn.execute(
            "DELETE FROM forward_accounts WHERE id = ?", (account_id,)
        )
        return cursor.rowcount > 0
