"""Shared destination-publish throttling + lock.

Both `main.py` (auto-publish + approved-listings worker) and `admin_bot.py`
(admin approve in unified mode) publish to the same destination channel. This
module gives them ONE lock and ONE rate limiter so publishes are serialized:
two coroutines can never fire closer together than PUBLISH_INTERVAL, and an
admin-triggered publish is throttled against a worker publish (CONC-1/CONC-3).
"""

import asyncio
import logging
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Optional, Tuple

from telethon.errors import FloodWaitError
from core.config import get_float_env, get_int_env

PUBLISH_INTERVAL = get_float_env("PUBLISH_INTERVAL", 0.5)

logger = logging.getLogger("publish_guard")


class PublishUnknownError(Exception):
    """A publish may have landed but could not be verified (F5).

    Distinct from a proven failure: the listing must stay in its
    'publishing' claim for stale-claim recovery to resolve by verification.
    Never resend, never mark failed, never release for republishing.
    """

class PublishFloodWaitError(Exception):
    """Publish hit a FloodWait longer than the inline sleep budget.

    Nothing was sent. Callers must DEFER the listing (publish_retry_at)
    without consuming its retry/attempt budget and without blocking the
    queue behind it for the whole wait (F29) — never mark it failed.
    """

    def __init__(self, seconds: float):
        self.seconds = max(1.0, float(seconds or 1))
        super().__init__(f"publish floodwait {int(self.seconds)}s")

_publish_lock = asyncio.Lock()
_last_publish_ts = 0.0


def set_publish_interval(seconds: float) -> None:
    """Override the throttle interval (main.py owns the single source of truth)."""
    global PUBLISH_INTERVAL
    PUBLISH_INTERVAL = float(seconds)


async def throttle() -> None:
    """Serialize and rate-limit any publish to the destination channel."""
    global _last_publish_ts
    async with _publish_lock:
        now = time.monotonic()
        wait = PUBLISH_INTERVAL - (now - _last_publish_ts)
        if wait > 0:
            await asyncio.sleep(wait)
        _last_publish_ts = time.monotonic()


async def run_with_floodwait_retry(
    coro_factory, context: str, max_total_sleep: Optional[float] = None
):
    """Await a coroutine factory, transparently honoring FloodWaitError (TEL-1).

    This is the SINGLE FloodWait retry mechanism shared by main.py and the
    admin bot so edit/approve paths behave like the successful
    auto-publish path instead of each implementing its own retry.

    ``coro_factory`` takes no args and returns a coroutine (a fresh call must
    be possible after every flood sleep). FloodWaitError is honored by sleeping
    the requested amount and retrying. ``max_total_sleep`` bounds the TOTAL
    sleep budget — interactive admin actions that would otherwise hang the bot
    loop indefinitely raise the last FloodWaitError once the budget is spent
    so the caller can fail through (e.g. re-queue for the worker). When it is
    None the retry loop is unbounded (pipeline behavior).
    """
    total_slept = 0.0
    while True:
        try:
            return await coro_factory()
        except FloodWaitError as fwe:
            wait = max(float(getattr(fwe, "seconds", 1) or 1), 1)
            if max_total_sleep is not None and total_slept + wait > max_total_sleep:
                logger.error(
                    "FloodWait budget exhausted after %ss of sleeping during %s; giving up.",
                    total_slept,
                    context,
                )
                raise
            logger.warning(
                "FloodWait(%ss) hit during %s — sleeping before retry.",
                wait,
                context,
            )
            await asyncio.sleep(wait)
            total_slept += wait


# F26: verification scan window. 20 messages was too small for a busy
# channel (a landed post scrolled out of view and was resent); scan deeper,
# bounded by the claim timestamp so old identical-looking posts never match.
CONFIRM_SCAN_LIMIT = get_int_env("PUBLISH_CONFIRM_SCAN_LIMIT", 100)
CLAIM_HEARTBEAT_SECONDS = get_float_env("PUBLISH_CLAIM_HEARTBEAT_SECONDS", 30)


@asynccontextmanager
async def publish_claim_heartbeat(listing_id, interval: Optional[float] = None):
    """Keep a 'publishing' claim alive while its owner works (F6).

    FloodWait sleeps inside a publish can exceed the stale-claim grace;
    without a heartbeat, recovery would release the claim and a second
    worker would publish a duplicate while the original is still sleeping.
    """
    if not listing_id:
        yield
        return
    period = CLAIM_HEARTBEAT_SECONDS if interval is None else interval
    if not period or period <= 0:
        yield
        return

    async def _beat():
        import storage.db as db

        while True:
            await asyncio.sleep(period)
            try:
                await db.run_async(db.touch_publish_claim, listing_id)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception(
                    "Publish claim heartbeat failed for listing #%s", listing_id
                )

    task = asyncio.create_task(_beat())
    try:
        yield
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


def _as_aware(value) -> Optional[datetime]:
    if value is None:
        return None
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    return None


async def confirm_message_on_destination_checked(
    client,
    peer,
    expected_text: str,
    limit: Optional[int] = None,
    since=None,
) -> Tuple[Optional[int], bool]:
    """``(message_id_or_None, scanned_ok)`` for a possible earlier publish.

    F5: 'could not look' is NOT 'not there'. ``scanned_ok=False`` means the
    channel could not be read (disconnect, FloodWait, unresolved peer) and
    the caller must NOT resend or release the claim for republishing — the
    post may already be live. Only ``(None, True)`` proves absence.

    The scan is time-bounded by ``since`` (the claim timestamp): messages
    older than the claim (minus clock slack) end the scan, so a busy
    channel is searched deeply without matching ancient posts.
    """
    want = (expected_text or "").strip()
    if not want:
        return None, False
    scan_limit = CONFIRM_SCAN_LIMIT if limit is None else limit
    since_dt = _as_aware(since)
    try:
        messages = await client.get_messages(peer, limit=scan_limit)
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.exception("Could not scan %r for message confirmation", peer)
        return None, False
    for m in messages or []:
        text = getattr(m, "text", None)
        if text is not None and text.strip() == want:
            return getattr(m, "id", None), True
        msg_date = _as_aware(getattr(m, "date", None))
        if since_dt is not None and msg_date is not None:
            if msg_date < since_dt - timedelta(seconds=120):
                break
    return None, True


async def confirm_message_on_destination(
    client, peer, expected_text: str, limit: Optional[int] = None, since=None
) -> Optional[int]:
    """Message id of an already-landed publish, else None.

    Compatibility wrapper: it cannot distinguish 'absent' from 'could not
    look' — new callers must use confirm_message_on_destination_checked.
    """
    found, _scanned = await confirm_message_on_destination_checked(
        client, peer, expected_text, limit=limit, since=since
    )
    return found
