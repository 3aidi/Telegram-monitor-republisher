"""Dead-man switch ping (healthchecks.io or any ping URL).

The bot's own Telegram alerts die with the box, so an external service
watches for a periodic ping: if the pings stop, it alerts the admin.
Disabled unless HEALTHCHECK_PING_URL is set. Failures are logged and
swallowed — a ping problem must never affect the bot.
"""

import asyncio
import logging
import os
from typing import Optional

logger = logging.getLogger("healthcheck")

try:
    import httpx
except ImportError:  # pragma: no cover
    httpx = None


def ping_url() -> str:
    return (os.environ.get("HEALTHCHECK_PING_URL", "") or "").strip()


async def ping_once(url: Optional[str] = None, transport=None) -> bool:
    """Send one ping. Returns True on HTTP 2xx, False otherwise/disabled."""
    target = (url if url is not None else ping_url()).strip()
    if not target or httpx is None:
        return False
    try:
        async with httpx.AsyncClient(timeout=10.0, transport=transport) as client:
            resp = await client.get(target)
        if resp.status_code >= 400:
            logger.warning("Healthcheck ping returned HTTP %s", resp.status_code)
            return False
        return True
    except Exception:
        logger.warning("Healthcheck ping failed", exc_info=True)
        return False


async def healthcheck_worker(stop_event: asyncio.Event) -> None:
    """Ping every HEALTHCHECK_INTERVAL_SECONDS until stop_event is set."""
    from core.config import get_float_env

    if not ping_url():
        logger.info("Healthcheck ping disabled (HEALTHCHECK_PING_URL unset).")
        return
    interval = max(30.0, get_float_env("HEALTHCHECK_INTERVAL_SECONDS", 300))
    logger.info("Healthcheck dead-man ping enabled every %.0fs.", interval)
    while not stop_event.is_set():
        await ping_once()
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=interval)
        except asyncio.TimeoutError:
            pass
