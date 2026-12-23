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

State is in-process only: a restart re-probes each account once, and a still
restricted account simply trips the breaker again on its first attempt.
"""

import asyncio
import time
import weakref
from typing import Dict, Optional, Tuple

import admin_bot


class _AccountState:
    __slots__ = ("client_ref", "cooldown_until", "reason", "lock", "lock_loop", "last_send_ts")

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


class ForwardingHealth:
    """Circuit-breaker registry keyed by forwarder account identity."""

    def __init__(self, clock=time.monotonic) -> None:
        self._clock = clock
        self._states: Dict[Tuple[str, object], _AccountState] = {}
        self._alert_next: Dict[str, float] = {}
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

    # -- breaker ----------------------------------------------------------
    def cooldown_remaining(self, client, now: Optional[float] = None) -> float:
        state = self._states.get(self._key(client))
        if state is None:
            return 0.0
        return max(0.0, state.cooldown_until - (self._clock() if now is None else now))

    def is_available(self, client) -> bool:
        return self.cooldown_remaining(client) <= 0

    def trip(self, client, seconds: float, reason: str) -> bool:
        """Open the breaker for ``seconds``. True only on the closed->open edge,
        so the caller alerts once per episode, not once per failed row."""
        state = self._state(client)
        now = self._clock()
        was_available = state.cooldown_until <= now
        state.cooldown_until = max(state.cooldown_until, now + max(0.0, float(seconds)))
        state.reason = reason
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
    def should_alert(self, key: str, interval_seconds: float) -> bool:
        now = self._clock()
        if now < self._alert_next.get(key, 0.0):
            return False
        self._alert_next[key] = now + max(0.0, float(interval_seconds))
        return True

    def reset(self) -> None:
        """Test hook: forget every cooldown, lock, cursor and alert throttle."""
        self._states.clear()
        self._alert_next.clear()
        self._round_robin_cursor = 0
        self._round_robin_pool = []


# Process-wide registry used by the forwarding drain.
health = ForwardingHealth()
