"""Worker wake events, heartbeats, stuck-worker and destination health alerts."""

import asyncio
import logging
import os
import time
from typing import Dict, List, Optional, Tuple

from telethon import Button, TelegramClient

import storage.db as db

import main as m

logger = logging.getLogger("monitor")

def get_wake_held_worker() -> asyncio.Event:
    """Return loop-bound wake event for held_listings_worker."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    if m._wake_held_worker is None or getattr(m._wake_held_worker, "_loop", None) not in (None, loop):
        m._wake_held_worker = asyncio.Event()
    return m._wake_held_worker


def wake_held_worker() -> None:
    """Instantly wake held_listings_worker to evaluate due quarantine rows."""
    try:
        get_wake_held_worker().set()
    except Exception:
        pass


def get_wake_approved_worker() -> asyncio.Event:
    """Return loop-bound wake event for approved_listings_worker."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    if m._wake_approved_worker is None or getattr(m._wake_approved_worker, "_loop", None) not in (None, loop):
        m._wake_approved_worker = asyncio.Event()
    return m._wake_approved_worker


def wake_approved_worker() -> None:
    """Instantly wake approved_listings_worker to publish approved rows."""
    try:
        get_wake_approved_worker().set()
    except Exception:
        pass


def get_wake_forward_worker() -> asyncio.Event:
    """Return loop-bound wake event for forwarding_worker."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    if m._wake_forward_worker is None or getattr(m._wake_forward_worker, "_loop", None) not in (None, loop):
        m._wake_forward_worker = asyncio.Event()
    return m._wake_forward_worker


def wake_forward_worker() -> None:
    """Instantly wake forwarding_worker to drain pending forwards."""
    try:
        get_wake_forward_worker().set()
    except Exception:
        pass


async def _wait_or_wake(wake_event: asyncio.Event, stop_event: asyncio.Event, timeout: float) -> None:
    """Wait for wake_event OR stop_event OR timeout seconds. Clears wake_event when triggered."""
    if stop_event.is_set():
        return
    wake_task = asyncio.create_task(wake_event.wait())
    stop_task = asyncio.create_task(stop_event.wait())
    try:
        done, pending = await asyncio.wait(
            [wake_task, stop_task],
            timeout=timeout,
            return_when=asyncio.FIRST_COMPLETED,
        )
        for t in pending:
            t.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        if wake_task in done:
            wake_event.clear()
    except asyncio.CancelledError:
        wake_task.cancel()
        stop_task.cancel()
        await asyncio.gather(wake_task, stop_task, return_exceptions=True)
        raise


# Runtime health (MON-1): process-level state surfaced in the periodic health
# line so a silently-dead worker / stalled publish path is visible in the logs
# with no dashboard and no extra dependencies. Times are monotonic seconds.
_RUNTIME_STARTED_AT = time.monotonic()
m._LAST_ACTIVITY_AT: Optional[float] = None
m._LAST_PUBLISH_AT: Optional[float] = None
m._LAST_FAILURE: Optional[Tuple[float, str]] = None
_WORKER_HEARTBEATS: Dict[str, float] = {}


def _mark_activity() -> None:
    m._LAST_ACTIVITY_AT = time.monotonic()


def _mark_publish() -> None:
    m._LAST_PUBLISH_AT = time.monotonic()
    m._LAST_ACTIVITY_AT = m._LAST_PUBLISH_AT


def _record_failure(where: str, err: str) -> None:
    m._LAST_FAILURE = (time.monotonic(), f"{where}: {err[:200]}")


def _mark_worker_heartbeat(name: str) -> None:
    _WORKER_HEARTBEATS[name] = time.monotonic()


# A heartbeat alone cannot prove a worker is healthy: every worker marks its
# beat at the TOP of its loop, before doing any work, so a worker stuck in a
# failing drain still reports a fresh beat. During the 5.5h quarantine outage
# the health line cheerfully read "held_worker-0s" the entire time. Track how
# long a worker has been failing instead, and alert on that.
_WORKER_FAILURES: Dict[str, List[float]] = {}  # name -> [first_failure_at, count]
STUCK_WORKER_ALERT_SECONDS = 120.0
_STUCK_ALERTED: Dict[str, float] = {}

# DEST-HEALTH: how often the admin gets a destination-health DM. The first
# report goes out as soon as something is actually wrong; after that it is
# throttled to every 12 hours so a permanently banned group cannot spam the admin.
DEST_HEALTH_REPORT_SECONDS = 12 * 3600.0


def _note_worker_failure(name: str) -> None:
    entry = _WORKER_FAILURES.get(name)
    if entry is None:
        _WORKER_FAILURES[name] = [time.monotonic(), 1.0]
    else:
        entry[1] += 1.0


def _clear_worker_failure(name: str) -> None:
    if _WORKER_FAILURES.pop(name, None) is not None:
        _STUCK_ALERTED.pop(name, None)


def _stuck_workers(threshold_seconds: float = STUCK_WORKER_ALERT_SECONDS):
    """Workers failing continuously for longer than the threshold."""
    now = time.monotonic()
    stuck = []
    for name, (first_at, count) in _WORKER_FAILURES.items():
        elapsed = now - first_at
        if elapsed >= threshold_seconds:
            stuck.append((name, int(count), elapsed))
    return sorted(stuck, key=lambda item: -item[2])


def _admin_chat_id() -> Optional[int]:
    """Resolve which chat to DM for operational alerts, or None.

    ADMIN_USER_ID is what this codebase actually uses (approval prompts, the
    online notice, dedupe warnings). Reading only ADMIN_ID/ADMIN_CHAT_ID meant
    every alert here resolved to None on a normal deployment and was silently
    dropped, so the aliases are kept as a fallback instead.
    """
    raw = m.ADMIN_USER_ID or os.environ.get("ADMIN_ID") or os.environ.get(
        "ADMIN_CHAT_ID"
    )
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None
    return value or None


async def _alert_stuck_workers(bot_client: Optional[TelegramClient]) -> None:
    """Tell the admin once per worker per hour that a worker is wedged."""
    if bot_client is None:
        return
    admin = _admin_chat_id()
    if not admin:
        return
    for name, count, elapsed in _stuck_workers():
        last = _STUCK_ALERTED.get(name, 0.0)
        if time.monotonic() - last < 3600.0:
            continue
        _STUCK_ALERTED[name] = time.monotonic()
        try:
            await bot_client.send_message(
                int(admin),
                f"WORKER STUCK: {name} has failed {count}x over "
                f"{elapsed / 60:.0f} min without recovering. Listings are not "
                f"being published. Check: journalctl -u tele-monitor | grep STUCK",
            )
        except Exception:
            logger.exception("Could not send stuck-worker alert for %s", name)


from core.runtime import (
    format_destination_health_report as _format_destination_health_report,
)


async def _report_destination_health(bot_client: Optional[TelegramClient]) -> None:
    """DM the admin a destination-health summary at most every 12 hours."""
    if bot_client is None:
        return
    admin = _admin_chat_id()
    if not admin:
        return
    now = time.monotonic()
    if m._LAST_DEST_HEALTH_REPORT and now - m._LAST_DEST_HEALTH_REPORT < DEST_HEALTH_REPORT_SECONDS:
        return
    # Only mark the report as sent once there is something to say, so the first
    # genuinely unhealthy destination is reported immediately instead of being
    # swallowed by a quiet start-up window.
    try:
        rows = await db.run_async(db.get_destination_health)
    except Exception:
        logger.exception("Could not read destination health")
        return
    text = _format_destination_health_report(rows)
    if not text:
        return
    m._LAST_DEST_HEALTH_REPORT = now
    dead = [r for r in rows if r.get("is_dead")]
    buttons = []
    if dead:
        buttons.append([Button.inline(f"Delete All Dead ({len(dead)})", data="destdel:all_dead")])
    buttons.append([Button.inline("Destinations", data="menu:destinations")])
    try:
        await bot_client.send_message(admin, text, buttons=buttons, parse_mode="html")
    except Exception:
        logger.exception("Could not send destination health report")


def _runtime_health_suffix() -> str:
    """Short summary of process-level liveness for the health log line."""
    upstream = max(
        [t for t in (m._LAST_ACTIVITY_AT, m._LAST_PUBLISH_AT) if t is not None], default=0
    )
    alive = (
        f"inbound-activity-{(time.monotonic() - upstream):.0f}s-ago"
        if upstream
        else "no-inbound-activity-yet"
    )
    last_pub = (
        f"last-publish-{(time.monotonic() - m._LAST_PUBLISH_AT):.0f}s-ago"
        if m._LAST_PUBLISH_AT
        else "no-publish-yet"
    )
    beats = ",".join(
        f"{name}-{(time.monotonic() - ts):.0f}s" for name, ts in sorted(_WORKER_HEARTBEATS.items())
    ) or "no-worker-heartbeats"
    failure = (
        f"last-failure={m._LAST_FAILURE[1]}"
        if m._LAST_FAILURE
        else "no-failures"
    )
    stuck = _stuck_workers()
    stuck_txt = (
        "STUCK:" + ",".join(f"{n}({c}x/{e / 60:.0f}m)" for n, c, e in stuck)
        if stuck
        else "no-stuck-workers"
    )
    return (
        f" | uptime={(time.monotonic() - _RUNTIME_STARTED_AT) / 60:.0f}m | {alive} | "
        f"{last_pub} | beats: {beats} | {failure} | {stuck_txt}"
    )
