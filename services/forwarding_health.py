"""Per-forwarder-account health: PEER_FLOOD circuit breaker + FloodWait cooldown.

Telegram restrictions are ACCOUNT-wide, not destination-wide: once an account
answers PEER_FLOOD it will keep answering it for every group, so retrying it
on the next row (the old cascade) just burns attempts and risks extending the
restriction. This registry remembers, per account:

- ``cooldown_until`` — monotonic deadline before which the account must not be
  tried at all (PEER_FLOOD trip, or a FloodWait longer than the inline budget);
- the per-account send lock + last-send timestamp that pace one account's
  forwards while other accounts proceed in parallel;
- alert throttling, so a tripped breaker / empty pool DMs the admin once per
  episode instead of once per drain tick.

Cooldowns are ALSO persisted — on the forward_accounts row AND in
``account_cooldowns``: a restart must not re-probe a PEER_FLOOD/FloodWait-
restricted account the moment it boots (that first attempt is exactly what
extends restrictions). Deadlines are restored from the DB on first use.

Availability also requires the client to actually be connected (and not
known-unauthorized): a disconnected account used to count as "healthy",
so rows deferred against it forever instead of failing over / alerting.
"""

import asyncio
import logging
import os
import time
from datetime import datetime, timedelta, timezone
import weakref
from typing import Dict, Optional, Tuple

logger = logging.getLogger("monitor")

import admin_bot


class _AccountState:
    __slots__ = (
        "client_ref", "cooldown_until", "reason", "lock", "lock_loop",
        "last_send_ts", "authorized", "restored", "persisted_loaded",
    )

    def __init__(self, client) -> None:
        try:
            self.client_ref = weakref.ref(client)
        except TypeError:
            self.client_ref = lambda c=client: c
        self.cooldown_until = 0.0
        self.reason = ""
        self.lock: Optional[asyncio.Lock] = None
        self.lock_loop = None
        self.last_send_ts = 0.0
        # None = not probed yet; False = known unauthorized/dead session.
        self.authorized = None
        self.restored = False
        self.persisted_loaded = False


class ForwardingHealth:
    """Circuit-breaker registry keyed by forwarder account identity."""

    def __init__(self, clock=time.monotonic) -> None:
        self._clock = clock
        self._states: Dict[Tuple[str, object], _AccountState] = {}
        self._alert_next: Dict[str, float] = {}
        self._alert_attempt_next: Dict[str, float] = {}
        self._round_robin_cursor = 0
        self._round_robin_pool: list = []

    # -- identity ---------------------------------------------------------
    def _key(self, client) -> Tuple[str, object]:
        identity = admin_bot.forwarder_identity(client)
        if identity:
            return ("session", identity)
        return ("id", id(client))

    def _state(self, client) -> _AccountState:
        key = self._key(client)
        state = self._states.get(key)
        if state is not None and key[0] == "id" and state.client_ref() is not client:
            # id() was recycled after the old client was freed; its cooldown
            # must not leak onto an unrelated new client.
            state = None
        if state is None:
            state = _AccountState(client)
            self._states[key] = state
        return state

    # -- persisted cooldown (F29) ------------------------------------------
    def _load_persisted(self, client, state: _AccountState) -> None:
        """Seed the in-memory deadline from the DB once per account.

        Only identified accounts (stable session name) persist; anonymous
        clients keep the old in-process behaviour. Any DB problem fails
        open to the in-memory state — health checks must never crash the
        drain.
        """
        if state.persisted_loaded:
            return
        state.persisted_loaded = True
        identity = admin_bot.forwarder_identity(client)
        if not identity:
            return
        try:
            import storage.db as db

            row = db.get_account_cooldown(identity)
        except Exception:
            logger.debug("Could not load persisted cooldown", exc_info=True)
            return
        if not row:
            return
        try:
            until = datetime.fromisoformat(
                str(row["cooldown_until"]).replace("Z", "+00:00")
            )
            if until.tzinfo is None:
                until = until.replace(tzinfo=timezone.utc)
        except (TypeError, ValueError):
            return
        remaining = (until - datetime.now(timezone.utc)).total_seconds()
        if remaining > 0:
            state.cooldown_until = max(
                state.cooldown_until, self._clock() + remaining
            )
            state.reason = row.get("reason") or state.reason
            logger.warning(
                "Forwarder %s still in persisted %s cooldown for %.0fs "
                "(survived restart)", identity, state.reason, remaining,
            )
        else:
            try:
                import storage.db as db

                db.clear_account_cooldown(identity)
            except Exception:
                pass

    def _persist(self, client, seconds: float, reason: str) -> None:
        identity = admin_bot.forwarder_identity(client)
        if not identity or seconds <= 0:
            return
        try:
            import storage.db as db

            until = datetime.now(timezone.utc) + timedelta(seconds=float(seconds))
            db.set_account_cooldown(identity, until.isoformat(), reason)
        except Exception:
            logger.debug("Could not persist cooldown", exc_info=True)

    # -- breaker ----------------------------------------------------------
    def _restore_persisted(self, client, state: _AccountState) -> None:
        """Load a persisted cooldown once per account (restart survival)."""
        if state.restored:
            return
        state.restored = True
        identity = admin_bot.forwarder_identity(client)
        if not identity:
            return
        try:
            import storage.db as db

            if db.DEFAULT_DB_PATH != ":memory:" and not os.path.exists(
                db.DEFAULT_DB_PATH
            ):
                return
            row = db.get_forward_account_by_session(identity)
        except Exception:
            return
        if not row:
            return
        if (row.get("status") or "") in ("unauthorized", "dead", "rejected_main"):
            state.authorized = False
        raw = row.get("cooldown_until")
        if not raw:
            return
        try:
            until = datetime.fromisoformat(str(raw))
            if until.tzinfo is None:
                until = until.replace(tzinfo=timezone.utc)
            remaining = (until - datetime.now(timezone.utc)).total_seconds()
        except (ValueError, TypeError):
            return
        if remaining > 0:
            state.cooldown_until = max(
                state.cooldown_until, self._clock() + remaining
            )
            state.reason = row.get("status_reason") or "restricted (restored)"

    def _persist_cooldown(self, client, seconds: float, reason: str) -> None:
        identity = admin_bot.forwarder_identity(client)
        if not identity:
            return
        try:
            import storage.db as db
            from datetime import timedelta

            if db.DEFAULT_DB_PATH != ":memory:" and not os.path.exists(
                db.DEFAULT_DB_PATH
            ):
                return
            until = datetime.now(timezone.utc) + timedelta(
                seconds=max(0.0, float(seconds))
            )
            db.set_forward_account_cooldown(
                identity, until.isoformat(), reason=reason
            )
        except Exception:
            pass

    def cooldown_remaining(self, client, now: Optional[float] = None) -> float:
        state = self._state(client)
        self._restore_persisted(client, state)
        self._load_persisted(client, state)
        return max(0.0, state.cooldown_until - (self._clock() if now is None else now))

    def note_authorized(self, client, authorized: Optional[bool]) -> None:
        self._state(client).authorized = authorized

    def is_connected(self, client) -> bool:
        try:
            check = getattr(client, "is_connected", None)
            return bool(check()) if callable(check) else True
        except Exception:
            return False

    def is_available(self, client) -> bool:
        """Usable right now: connected, not known-unauthorized, not cooling."""
        if client is None or not self.is_connected(client):
            return False
        state = self._state(client)
        self._restore_persisted(client, state)
        self._load_persisted(client, state)
        if state.authorized is False:
            return False
        return state.cooldown_until <= self._clock()

    def trip(self, client, seconds: float, reason: str) -> bool:
        """Open the breaker for ``seconds``. True only on the closed->open edge,
        so the caller alerts once per episode, not once per failed row."""
        state = self._state(client)
        self._restore_persisted(client, state)
        self._load_persisted(client, state)
        now = self._clock()
        was_available = state.cooldown_until <= now
        state.cooldown_until = max(state.cooldown_until, now + max(0.0, float(seconds)))
        state.reason = reason
        state.restored = True
        state.persisted_loaded = True
        self._persist_cooldown(client, state.cooldown_until - now, reason)
        if reason in ("peer_flood", "floodwait"):
            self._persist(client, state.cooldown_until - now, reason)
        return was_available

    def reason(self, client) -> str:
        state = self._states.get(self._key(client))
        return state.reason if state else ""

    # -- pacing / serialization -------------------------------------------
    def lock_for(self, client) -> asyncio.Lock:
        """One send at a time per account, however many lanes fall back to it."""
        state = self._state(client)
        loop = asyncio.get_running_loop()
        if state.lock is None or (state.lock_loop is not loop and not state.lock.locked()):
            state.lock = asyncio.Lock()
            state.lock_loop = loop
        return state.lock

    async def pace(self, client, pacing_seconds: float) -> None:
        """Wait out this account's pacing gap. Caller must hold ``lock_for``."""
        if pacing_seconds <= 0:
            return
        state = self._state(client)
        wait = pacing_seconds - (self._clock() - state.last_send_ts)
        if state.last_send_ts and wait > 0:
            await asyncio.sleep(wait)

    def note_send(self, client) -> None:
        self._state(client).last_send_ts = self._clock()

    # -- round-robin --------------------------------------------------------
    def next_round_robin_start(self, clients) -> int:
        """Starting offset for this drain; advances so consecutive drains do
        not always hand the first (oldest) row to the same account. A changed
        pool (account added/removed/replaced) restarts the rotation."""
        pool = list(clients)
        if not pool:
            return 0
        previous = [ref() for ref in self._round_robin_pool]
        if len(previous) != len(pool) or any(
            old is not new for old, new in zip(previous, pool)
        ):
            self._round_robin_cursor = 0
            refs = []
            for client in pool:
                try:
                    refs.append(weakref.ref(client))
                except TypeError:
                    refs.append(lambda c=client: c)
            self._round_robin_pool = refs
        start = self._round_robin_cursor % len(pool)
        self._round_robin_cursor = (start + 1) % len(pool)
        return start

    # -- alert throttling ---------------------------------------------------
    # An alert counts as SENT only after the DM actually succeeds. The old
    # should_alert() marked it sent up-front, so one failed DM swallowed the
    # alert for the whole interval. Attempts still back off briefly so a
    # broken bot chat is not hammered every drain tick.
    def alert_due(self, key: str) -> bool:
        now = self._clock()
        return (
            now >= self._alert_next.get(key, 0.0)
            and now >= self._alert_attempt_next.get(key, 0.0)
        )

    def note_alert_attempt(self, key: str, retry_seconds: float = 60.0) -> None:
        self._alert_attempt_next[key] = self._clock() + max(
            0.0, float(retry_seconds)
        )

    def mark_alert_sent(self, key: str, interval_seconds: float) -> None:
        self._alert_next[key] = self._clock() + max(0.0, float(interval_seconds))
        self._alert_attempt_next.pop(key, None)

    def should_alert(self, key: str, interval_seconds: float) -> bool:
        """Legacy peek+mark. Prefer alert_due/mark_alert_sent so a failed
        send is retried instead of being recorded as delivered."""
        if not self.alert_due(key):
            return False
        self.mark_alert_sent(key, interval_seconds)
        return True

    def reset(self) -> None:
        """Test hook: forget every cooldown, lock, cursor and alert throttle.

        Also clears the persisted deadlines for known identities, so a
        reset really means "cooldown over" and cannot resurrect on the
        next availability check.
        """
        identities = [k[1] for k in self._states if k[0] == "session"]
        if identities:
            try:
                import storage.db as db

                for identity in identities:
                    db.clear_account_cooldown(str(identity))
            except Exception:
                pass
        self._states.clear()
        self._alert_next.clear()
        self._alert_attempt_next.clear()
        self._round_robin_cursor = 0
        self._round_robin_pool = []


# Process-wide registry used by the forwarding drain.
health = ForwardingHealth()
