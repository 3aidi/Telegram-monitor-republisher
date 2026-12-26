"""Publishing to destination, alerts, destination forwarding drain."""

import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone
from typing import List, Optional, Tuple

from telethon.errors import ChannelInvalidError, FloodWaitError, PeerFloodError
from telethon import TelegramClient

from core.config import get_int_env

import admin_bot
import storage.db as db
import pipeline.filters as filters
import pipeline.photos as photos
import services.publish_guard as publish_guard
import services.forwarding_health as forwarding_health
import core.texts as texts

import main as m

logger = logging.getLogger("monitor")


async def resolve_listing_header(listing_id: int) -> Tuple[Optional[int], list]:
    """Resolve this listing's header once, returning ``(header_id, emoji)``."""
    return await db.run_async(db.resolve_header_emoji_for_listing, listing_id)


async def _handle_unclaimed_auto_publish(
    listing_id: int,
    supplier_id: Optional[int],
    source_msg_id: Optional[int],
    raw_text: str,
    unclaimed_log_msg: str,
) -> None:
    """Record duplicate-twin skip or log warning when `claim_listing_for_publish` returns False."""
    race_twin = await db.run_async(
        db.get_earlier_duplicate_twin, listing_id, m.DEDUP_HOURS
    )
    if race_twin:
        await db.run_async(db.mark_duplicate_of, listing_id, race_twin)
        await db.run_async(
            db.log_skip,
            supplier_id,
            source_msg_id,
            filters.REASON_DUPLICATE,
            raw_text,
        )
        await db.run_async(
            db.record_audit,
            filters.REASON_DUPLICATE,
            listing_id,
            detail=f"race duplicate of #{race_twin}",
        )
        logger.info(
            "Listing #%s is a race duplicate of #%s; marked skipped_duplicate.",
            listing_id,
            race_twin,
        )
    else:
        logger.warning(unclaimed_log_msg, listing_id)


async def publish_to_destination(
    client: TelegramClient, text: str, entities: list, listing: Optional[dict] = None
) -> int:
    """
    Send a message to DEST_CHANNEL with retry/backoff.

    - Serialized + throttled through publish_guard (shared with admin_bot).
    - FloodWaitError sleeps inline within a budget WITHOUT eating a retry;
      a longer wait raises PublishFloodWaitError so the caller defers the
      listing (publish_retry_at) instead of blocking the queue (F29).
    - Other failures retry up to PUBLISH_MAX_RETRIES with exponential backoff.
    - An ambiguous failure (a send that MAY have landed server-side before the
      error surfaced) is verified against the destination channel FIRST: an
      exact-text match returns that message id instead of resending, so a lost
      response can never produce a duplicate publication (F3 / NET-AMB).
    - Raises PublishError after exhausting retries (verification confirming the
      message is genuinely absent from the destination).
    """
    await publish_guard.throttle()
    listing_id = listing.get("id") if listing else None
    async with publish_guard.publish_claim_heartbeat(listing_id):
        return await _publish_to_destination_inner(client, text, entities, listing)


async def _publish_to_destination_inner(
    client: TelegramClient, text: str, entities: list, listing: Optional[dict] = None
) -> int:
    delay = 3
    last_error = "unknown error"
    dest_peer = db.to_peer_reference(m.get_dest_channel())
    inline_flood_budget = float(
        getattr(m, "PUBLISH_FLOODWAIT_INLINE_BUDGET_SECONDS", 120)
    )
    flood_slept = 0.0
    attempt = 0
    while attempt < m.PUBLISH_MAX_RETRIES:
        attempt += 1
        try:
            # PHOTO-1/F27: a listing with photo(s) publishes WITH them.
            # Extra album/overflow ids are persisted the moment they land
            # (on_photo_ids), before the text send, so a crash/FloodWait
            # in between neither orphans nor duplicates the photos.
            async def _record_photo_ids(ids):
                if listing and listing.get("id"):
                    stored = await db.run_async(
                        db.add_published_photo_message_ids, listing["id"], ids
                    )
                    listing["published_photo_message_ids"] = (
                        json.dumps(stored)
                    )

            sent_id, extra_photo_ids = await photos.send_post_with_photos(
                client, dest_peer, text, entities, listing,
                on_photo_ids=_record_photo_ids,
            )
            if not sent_id:
                raise RuntimeError("publish returned no message id")
            if extra_photo_ids and listing and listing.get("id"):
                await _record_photo_ids(extra_photo_ids)
            m._mark_publish()
            return sent_id
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            last_error = str(exc)[:500]
            flood_seconds = getattr(exc, "seconds", 0) or 0
            if flood_seconds and type(exc).__name__ == "FloodWaitError":
                # FloodWait = nothing was sent for THIS call. It must not
                # eat the retry budget (F29): short waits sleep inline and
                # retry the same attempt; a wait beyond the inline budget
                # defers the listing instead of parking the queue for
                # hours. Overflow photos already sent are recorded, so
                # the deferred retry sends only the missing text.
                attempt -= 1
                if flood_slept + flood_seconds > inline_flood_budget:
                    logger.warning(
                        "FloodWait %ss while publishing exceeds inline "
                        "budget %.0fs; deferring listing.",
                        flood_seconds, inline_flood_budget,
                    )
                    raise publish_guard.PublishFloodWaitError(flood_seconds)
                logger.warning(
                    "FloodWait %ss hit while publishing; sleeping "
                    "(retry budget untouched).",
                    flood_seconds,
                )
                await asyncio.sleep(flood_seconds)
                flood_slept += flood_seconds
                continue
            m._record_failure("publish_to_destination", last_error)
            # Ambiguous timeout/error: the message may have landed even though
            # the response was lost. Confirm against the channel before
            # retrying — and distinguish 'not there' from 'could not look'
            # (F5): unknown must never resend.
            existing_id, scanned = (
                await publish_guard.confirm_message_on_destination_checked(
                    client, dest_peer, text
                )
            )
            if not scanned:
                raise publish_guard.PublishUnknownError(
                    f"publish outcome unverifiable after {last_error!r}; "
                    "claim kept for recovery, not resent"
                )
            if existing_id is not None:
                logger.warning(
                    "Publish attempt %d/%d for listing reported %r but the message "
                    "was already on the destination (msg id %s) — not resending.",
                    attempt,
                    m.PUBLISH_MAX_RETRIES,
                    last_error,
                    existing_id,
                )
                m._mark_publish()
                return existing_id
            logger.warning(
                "Publish attempt %d/%d failed (not on destination): %s",
                attempt,
                m.PUBLISH_MAX_RETRIES,
                last_error,
            )
            if attempt < m.PUBLISH_MAX_RETRIES:
                await asyncio.sleep(delay)
                delay = min(delay * 2, 30)

    raise m.PublishError(last_error)

async def _alert_admin_on_skip(
    bot_client: Optional[TelegramClient],
    supplier: dict,
    listing_id: int,
    reason: str,
    duplicate_of: Optional[int] = None,
) -> None:
    """DM the admin whenever an inbound message is skipped (never silent).

    ``duplicate_of`` names the copy that won the claim. It is passed through so
    the alert can group a whole burst into ONE message: a five-post re-post
    burst would otherwise send five near-identical DMs, which is exactly the
    noise that made the review queue look flooded.
    """
    if not (bot_client and m.ADMIN_USER_ID):
        return
    try:
        listing_dict = db.get_listing_by_id(listing_id)
        if not listing_dict:
            return
        listing_dict["supplier_username"] = supplier.get("channel_username")
        listing_dict["supplier_display_name"] = supplier.get("display_name")
        listing_dict["duplicate_of"] = duplicate_of
        await admin_bot.send_skipped_alert(
            bot_client, m.ADMIN_USER_ID, listing_dict, reason
        )
    except Exception:
        logger.exception("Failed to alert admin about skipped listing #%s", listing_id)


async def _alert_admin_duplicate_at_publish(
    bot_client: Optional[TelegramClient], listing_id: int, twin_id: Optional[int]
) -> None:
    """Tell the admin an approved listing was NOT published because it was a copy.

    Separate from ``_alert_admin_on_skip`` because this one is actionable in a
    different way: the admin spent a real approval on this listing, so silently
    dropping it would look like a bug rather than a decision.
    """
    if not (bot_client and m.ADMIN_USER_ID):
        return
    try:
        listing_dict = db.get_listing_by_id(listing_id)
        if not listing_dict:
            return
        listing_dict["supplier_username"] = listing_dict.get("supplier_username")
        text = texts.APPROVE_DUP.format(id=listing_id, twin=twin_id)
        await bot_client.send_message(m.ADMIN_USER_ID, text, parse_mode="markdown")
    except Exception:
        logger.exception(
            "Failed to alert admin about duplicate-at-publish for #%s", listing_id
        )


async def _alert_admin_on_published(
    bot_client: Optional[TelegramClient], supplier: dict, listing_id: int
) -> None:
    """DM the admin a short confirmation for every auto-published post."""
    if not (bot_client and m.ADMIN_USER_ID):
        return
    try:
        listing_dict = db.get_listing_by_id(listing_id)
        if not listing_dict:
            return
        listing_dict["supplier_username"] = supplier.get("channel_username")
        listing_dict["supplier_channel_id"] = supplier.get("channel_id")
        listing_dict["supplier_display_name"] = supplier.get("display_name")
        await admin_bot.send_published_alert(bot_client, m.ADMIN_USER_ID, listing_dict)
    except Exception:
        logger.exception("Failed to notify admin about published listing #%s", listing_id)


# ---------------------------------------------------------------------------
# Destination forwarding (DEST-1)
# ---------------------------------------------------------------------------
# The ONLY way forwarding work is created is enqueue_destination_forwardings(),
# which is called exclusively from the successful-publication path — never from
# monitoring events in the main channel. That is what guarantees manually
# written channel messages can never be forwarded to destination groups.
#
# Delivery model (reliability batch):
# - One persistent row per (published message, destination) IS the delivery
#   record. A row is marked 'forwarded' the moment its copy lands, and only
#   'pending' rows are ever (re)attempted, so a FloodWait / crash / restart
#   resumes exactly the unsent destinations and can never re-send a sent one.
# - Destinations are distributed round-robin over the HEALTHY forwarder
#   accounts and delivered in parallel; each account is serialized + paced
#   individually (services.forwarding_health), so N accounts forward ~N
#   destinations per pacing interval instead of one account doing all serially.
# - PEER_FLOOD trips a per-account circuit breaker: the restricted account is
#   skipped entirely until its cooldown expires and the admin is alerted once.
#   A FloodWait beyond the inline sleep budget cools that account down for the
#   requested wait. Either way the destination falls back to the next healthy
#   account, and is skipped (deferred, retry budget untouched) when no healthy
#   account remains.
# - When forwarder accounts are configured but none is healthy/connected,
#   forwarding NEVER silently falls back to the main account: rows are
#   deferred and the admin is alerted. The main account only forwards when no
#   forwarder is configured at all (legacy single-account mode) or for
#   destinations explicitly routed to it by FORWARD_SESSION_RESTRICT.
async def enqueue_destination_forwardings(
    listing_id: int, published_msg_id: int, media=None
) -> int:
    """Persist one pending forward for every ACTIVE destination.

    ``media`` is accepted (and ignored) for compatibility with the photo
    publishing path: forwarding copies the channel post itself, media
    included, so no separate media payload travels through this queue.
    """
    # PHOTO-1: album/overflow photo messages forward too, so destination
    # groups receive the photo(s), not just the caption/text post.
    listing = db.get_listing_by_id(listing_id)
    if listing is not None and listing.get("status") == "sold":
        return 0
    # F1: fan out from the channel the post actually went to, which may no
    # longer be the current main channel.
    dest_chan = (listing or {}).get("published_chat_id") or m.get_dest_channel()
    if not dest_chan:
        return 0
    # Album order is the channel order (ascending ids): overflow photos
    # precede the text, caption-album siblings follow it. Queueing in that
    # order + forwarding the group as one unit preserves it (F25).
    message_ids = sorted({
        int(published_msg_id),
        *(int(i) for i in db.get_published_photo_message_ids(listing)),
    })
    enqueued = 0
    for message_id in message_ids:
        enqueued += await db.run_async(
            db.queue_forwarding, listing_id, dest_chan, message_id
        )
    m.wake_forward_worker()
    return enqueued


# F26: forward-verification scan window (was 25; busy groups scrolled the
# landed copy out of view and it was resent).
FORWARD_CONFIRM_SCAN_LIMIT = get_int_env("FORWARD_CONFIRM_SCAN_LIMIT", 100)


def _bare_peer_id(ref) -> Optional[int]:
    """Bare (unmarked) peer id for a marked id / numeric ref, else None."""
    marked = db.normalize_channel_id(ref) if ref is not None else None
    if marked is None:
        return None
    if marked < -1000000000000:
        return -marked - 1000000000000
    return abs(marked)


def _fwd_source_bare_id(fwd) -> Optional[int]:
    """Bare id of the channel a forward came FROM, or None if hidden."""
    from_id = getattr(fwd, "from_id", None)
    if from_id is None:
        return None
    for attr in ("channel_id", "chat_id", "user_id"):
        value = getattr(from_id, attr, None)
        if value is not None:
            try:
                return int(value)
            except (TypeError, ValueError):
                return None
    return None


async def _resolve_source_bare_id(client, expected_source) -> Optional[int]:
    """Bare id of the expected source channel, resolving '@name' if needed."""
    if expected_source is None:
        return None
    bare = _bare_peer_id(expected_source)
    if bare is not None:
        return bare
    get_entity = getattr(client, "get_entity", None)
    if get_entity is None:
        return None
    try:
        entity = await get_entity(expected_source)
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.warning(
            "Could not resolve expected forward source %r for verification",
            expected_source,
        )
        return None
    return _bare_peer_id(entity)


async def _confirm_forward_checked(
    client: TelegramClient,
    to_peer,
    expected_channel_post_id: int,
    expected_source=None,
    limit: Optional[int] = None,
    since=None,
) -> Tuple[Optional[int], bool]:
    """``(message_id_or_None, scanned_ok)`` for a possible earlier forward.

    A match requires BOTH ``fwd_from.channel_post`` == the published post id
    AND the forward's origin channel == our published channel (F10): post
    ids repeat in every channel, so a forward from another channel with the
    same post number must never count as our copy landing (and must never
    be the message SOLD deletes). ``scanned_ok=False`` means the destination
    could not be read at all — AMBIGUOUS; the caller must not blindly send.

    The scan is deeper than before and time-bounded by ``since`` (the queue
    row's creation): older messages end the scan (F26).
    """
    source_bare = await _resolve_source_bare_id(client, expected_source)
    scan_limit = FORWARD_CONFIRM_SCAN_LIMIT if limit is None else limit
    since_dt = None
    if since is not None:
        try:
            since_dt = (
                since if isinstance(since, datetime)
                else datetime.fromisoformat(str(since))
            )
            if since_dt.tzinfo is None:
                since_dt = since_dt.replace(tzinfo=timezone.utc)
        except ValueError:
            since_dt = None
    try:
        messages = await client.get_messages(to_peer, limit=scan_limit)
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.warning(
            "Could not scan destination %r for forward confirmation", to_peer
        )
        return None, False
    for msg in messages or []:
        fwd = getattr(msg, "fwd_from", None)
        if fwd is not None and getattr(fwd, "channel_post", None) == expected_channel_post_id:
            if source_bare is None:
                # Source could not be resolved to a numeric id (e.g. the
                # published channel is an unresolvable '@name'): fall back
                # to the post-id match rather than deferring forever.
                return getattr(msg, "id", None), True
            if _fwd_source_bare_id(fwd) == source_bare:
                return getattr(msg, "id", None), True
            # Same post number, different origin channel: not our copy.
        msg_date = getattr(msg, "date", None)
        if since_dt is not None and isinstance(msg_date, datetime):
            aware = msg_date if msg_date.tzinfo else msg_date.replace(
                tzinfo=timezone.utc
            )
            if aware < since_dt - timedelta(seconds=120):
                break
    return None, True


async def _confirm_forward_on_destination(
    client: TelegramClient,
    to_peer,
    expected_channel_post_id: int,
    expected_source=None,
) -> Optional[int]:
    """Message id of an already-landed forward, else None (see checked twin)."""
    found, _scanned = await _confirm_forward_checked(
        client, to_peer, expected_channel_post_id, expected_source
    )
    return found


def _client_connected(client) -> bool:
    """F28: a disconnected account is not 'healthy' — never route to it."""
    is_connected = getattr(client, "is_connected", None)
    if is_connected is None:
        return True
    try:
        return bool(is_connected())
    except Exception:
        return False


def _sender_label(sender, pool: List[TelegramClient]) -> str:
    identity = admin_bot.forwarder_identity(sender)
    if identity:
        return identity
    if sender in pool:
        return f"fwd-account-{pool.index(sender) + 1}"
    return "main-session"


async def _alert_forwarding(
    bot_client: Optional[TelegramClient], key: str, text: str,
    interval_seconds: float = 1800,
) -> None:
    """DM the admin about a forwarding-health episode, throttled per key.

    The throttle is marked sent ONLY after the DM succeeds: a failed send
    (or no bot yet) retries after a short attempt backoff instead of
    swallowing the alert for the whole interval.
    """
    health = forwarding_health.health
    if not health.alert_due(key):
        return
    health.note_alert_attempt(key)
    logger.error("Forwarding alert: %s", text)
    if not (bot_client and m.ADMIN_USER_ID):
        return
    try:
        await bot_client.send_message(m.ADMIN_USER_ID, text, parse_mode=None)
    except Exception:
        logger.exception("Failed to DM admin forwarding alert %s", key)
        return
    health.mark_alert_sent(key, interval_seconds)


async def _forwarders_configured(
    explicit_pool_given: bool, pool: List[TelegramClient]
) -> bool:
    """True when forwarder accounts exist by configuration, connected or not.

    This is what separates "forwarders are down/restricted" (defer + alert,
    never touch the main account) from "no forwarder was ever configured"
    (legacy mode where the main account is the designated sender).
    """
    if pool or explicit_pool_given:
        return True
    if getattr(m, "FORWARD_SESSION_NAMES", None) or getattr(
        m, "FORWARD_SESSION_NAME", None
    ):
        return True
    try:
        accounts = await db.run_async(db.list_forward_accounts, True)
    except Exception:
        # Fail closed: if we cannot prove no forwarder is configured, do not
        # silently put the main account at risk.
        logger.exception("Could not check configured forwarder accounts")
        return True
    return bool(accounts)


_destination_locks: dict = {}


def _destination_lock(destination_id) -> asyncio.Lock:
    """One in-flight delivery per destination chat (F25 serialization).

    Combined with the pending-query ordering gate, a later post can never
    overtake an earlier one inside the same group, whichever account
    carries it.
    """
    loop = asyncio.get_running_loop()
    entry = _destination_locks.get(destination_id)
    if entry is None or (entry[1] is not loop and not entry[0].locked()):
        entry = (asyncio.Lock(), loop)
        _destination_locks[destination_id] = entry
    return entry[0]


async def _deliver_forward_group(
    rows: List[dict],
    candidates: List[TelegramClient],
    pool: List[TelegramClient],
    bot_client: Optional[TelegramClient],
) -> None:
    """Deliver ONE destination group: an album's rows as a single unit.

    ``rows`` are the pending rows for one (listing, destination), in
    published-message order. They forward in ONE ``forward_messages`` call
    with the ids in order, so an album arrives as an album and a photo can
    never land after its text (F25). A single-message post is a group of
    one and follows exactly the same path.

    ``candidates`` is this group's round-robin rotation of the healthy
    pool. Availability is re-checked before every attempt (a parallel lane
    may have tripped an account since dispatch), and each account's send
    runs under its own lock + pacing, so fallback traffic can never burst
    an account that another lane is already using.

    An empty/short forward result is a FAILURE, never a success (F29):
    returned copies are recorded, missing ones are verified against the
    destination, and only a proven-absent copy falls through to the next
    account / the retry budget.
    """
    async with _destination_lock(rows[0]["destination_id"]):
        return await _deliver_forward_group_locked(
            rows, candidates, pool, bot_client
        )


async def _deliver_forward_group_locked(
    rows: List[dict],
    candidates: List[TelegramClient],
    pool: List[TelegramClient],
    bot_client: Optional[TelegramClient],
) -> None:
    health = forwarding_health.health
    rows = sorted(rows, key=lambda r: int(r["published_message_id"]))
    to_peer = db.to_peer_reference(rows[0]["destination_chat_id"])
    from_peer = db.to_peer_reference(rows[0]["published_chat_id"])

    claimed_rows: List[dict] = []
    for row in rows:
        if await db.run_async(db.claim_forwarding, row["id"]):
            claimed_rows.append(row)
        else:
            # A sibling is owned by another path: hand our claims back
            # untouched (nothing was sent) and let that path deliver.
            for claimed in claimed_rows:
                await db.run_async(db.release_forward_claim, claimed["id"])
            logger.info(
                "Forward group for listing #%s already claimed; skipping.",
                rows[0]["listing_id"],
            )
            return
    remaining = list(claimed_rows)

    async def _mark_sent(row, dest_msg_id, sender):
        await db.run_async(
            db.mark_forwarded, row["id"], dest_msg_id,
            forwarded_by=admin_bot.forwarder_identity(sender),
        )
        logger.info(
            "Forwarded bot post #%s (msg %s) to destination %s [%s]",
            row["listing_id"], row["published_message_id"],
            row["destination_chat_id"], _sender_label(sender, pool),
        )

    async def _defer_all(error: str, delay: int):
        for row in remaining:
            await db.run_async(db.defer_forwarding, row["id"], error, delay)

    try:
        # A startup reset of a stale claim (crash between claim and forward)
        # marks rows so we VERIFY before forwarding: the previous attempt
        # may actually have landed, and a blind resend would duplicate it.
        if any((r.get("error") or "") == "stale_claim_reset" for r in remaining):
            verifier = next(
                (c for c in candidates if _client_connected(c)), None
            )
            if verifier is None:
                await _defer_all("stale_claim_reset", 60)
                return
            still: List[dict] = []
            unscanned_any = False
            for row in remaining:
                if (row.get("error") or "") != "stale_claim_reset":
                    still.append(row)
                    continue
                found, scanned = await _confirm_forward_checked(
                    verifier, to_peer, int(row["published_message_id"]),
                    expected_source=row.get("published_chat_id"),
                    since=row.get("created_at"),
                )
                if found is not None:
                    await _mark_sent(row, found, verifier)
                    logger.warning(
                        "Forward row #%s was already forwarded before "
                        "restart (msg id %s) — recorded, not re-sent.",
                        row["id"], found,
                    )
                elif not scanned:
                    unscanned_any = True
                    still.append(row)
                else:
                    still.append(row)
            remaining = still
            if not remaining:
                return
            if unscanned_any:
                # A copy could not be proven absent: re-verify the whole
                # unit later rather than splitting the album or risking a
                # duplicate.
                await _defer_all("stale_claim_reset", 60)
                logger.warning(
                    "Forward group for %s could not be verified; deferred "
                    "for re-verification, not re-sent.",
                    rows[0]["destination_chat_id"],
                )
                return

        attempted_errors: List[Exception] = []
        account_level_error = False  # PEER_FLOOD / FloodWait: not the group's fault

        for sender in candidates:
            if not remaining:
                return
            # F9: Sold / pause / delete may have cancelled a claim while a
            # previous account was being tried — never send after that.
            still_claimed: List[dict] = []
            for r in remaining:
                if await db.run_async(db.forwarding_still_claimed, r["id"]):
                    await db.run_async(db.touch_forwarding_claim, r["id"])
                    still_claimed.append(r)
                else:
                    logger.info(
                        "Forward row #%s was cancelled (sold/paused/deleted) "
                        "before send; not delivering.", r["id"],
                    )
            remaining = still_claimed
            if not remaining:
                return
            if not health.is_available(sender) or not _client_connected(sender):
                account_level_error = True
                continue
            sender_tag = _sender_label(sender, pool)
            message_ids = [int(r["published_message_id"]) for r in remaining]

            async def _forward_call(s=sender, ids=message_ids):
                try:
                    return await s.forward_messages(
                        to_peer, messages=ids, from_peer=from_peer
                    )
                except (ValueError, ChannelInvalidError) as res_err:
                    # Peer not cached in this session yet (e.g. private
                    # group): refresh dialogs for the access_hash, retry once.
                    logger.info(
                        "Destination peer %s not resolved (%s); refreshing "
                        "dialogs and retrying...",
                        rows[0]["destination_chat_id"], res_err,
                    )
                    try:
                        import services.forwarders_manager as fwd_mgr

                        await fwd_mgr.all_dialogs(s)
                    except Exception as diag_err:
                        logger.debug(
                            "Failed refreshing dialogs during forward "
                            "retry: %s", diag_err,
                        )
                    return await s.forward_messages(
                        to_peer, messages=ids, from_peer=from_peer
                    )

            outcome = None  # ("sent", [msgs]) | ("error", exc)
            async with health.lock_for(sender):
                if not health.is_available(sender):
                    account_level_error = True
                    continue
                await health.pace(sender, m.FORWARD_PACING_SECONDS)
                health.note_send(sender)
                try:
                    sent_forward = await publish_guard.run_with_floodwait_retry(
                        _forward_call,
                        f"forward listing #{rows[0]['listing_id']} msgs "
                        f"{message_ids} to {rows[0]['destination_chat_id']} "
                        f"via {sender_tag}",
                        max_total_sleep=m.FORWARD_FLOODWAIT_BUDGET_SECONDS,
                    )
                    if isinstance(sent_forward, (list, tuple)):
                        sent_list = [x for x in sent_forward if x is not None]
                    elif sent_forward is not None:
                        sent_list = [sent_forward]
                    else:
                        sent_list = []
                    outcome = ("sent", sent_list)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # classified below, outside the lock
                    outcome = ("error", exc)

            if outcome[0] == "sent":
                sent_list = outcome[1]
                # Map returned copies to rows: by fwd header when present,
                # else positionally (Telegram returns them in order).
                by_channel_post = {}
                unmapped = []
                for msg in sent_list:
                    channel_post = getattr(
                        getattr(msg, "fwd_from", None), "channel_post", None
                    )
                    if channel_post is not None:
                        by_channel_post[int(channel_post)] = msg
                    else:
                        unmapped.append(msg)
                still: List[dict] = []
                for row in remaining:
                    msg = by_channel_post.pop(
                        int(row["published_message_id"]), None
                    )
                    if msg is None and unmapped and len(sent_list) >= len(remaining):
                        msg = unmapped.pop(0)
                    dest_msg_id = getattr(msg, "id", None) if msg else None
                    if msg is not None:
                        # A returned copy object is a delivered copy even
                        # if its id could not be read; only a MISSING
                        # object (empty/short result) is a failure (F29).
                        await _mark_sent(row, dest_msg_id, sender)
                    else:
                        still.append(row)
                remaining = still
                if not remaining:
                    return
                # Empty/short result (F29): the missing copies are NOT
                # recorded as forwarded. Verify before any fallback so a
                # copy that did land is never duplicated.
                logger.warning(
                    "Forward to %s returned %d/%d copies via [%s]; "
                    "verifying the missing ones before fallback.",
                    rows[0]["destination_chat_id"], len(sent_list),
                    len(message_ids), sender_tag,
                )
                verified_still: List[dict] = []
                unscanned = False
                for row in remaining:
                    found, scanned = await _confirm_forward_checked(
                        sender, to_peer, int(row["published_message_id"]),
                        expected_source=row.get("published_chat_id"),
                        since=row.get("created_at"),
                    )
                    if found is not None:
                        await _mark_sent(row, found, sender)
                    elif not scanned:
                        unscanned = True
                        verified_still.append(row)
                    else:
                        verified_still.append(row)
                remaining = verified_still
                if not remaining:
                    return
                if unscanned:
                    await _defer_all("stale_claim_reset", 60)
                    logger.warning(
                        "Forward to %s could not be verified; deferred "
                        "for re-verification instead of risking a duplicate.",
                        rows[0]["destination_chat_id"],
                    )
                    return
                attempted_errors.append(
                    RuntimeError(
                        f"empty/short forward result "
                        f"({len(sent_list)}/{len(message_ids)} copies)"
                    )
                )
                continue

            exc = outcome[1]
            if isinstance(exc, PeerFloodError):
                cooldown = float(
                    getattr(m, "FORWARD_PEER_FLOOD_COOLDOWN_SECONDS", 21600)
                )
                first_trip = health.trip(sender, cooldown, "peer_flood")
                account_level_error = True
                attempted_errors.append(exc)
                logger.warning(
                    "Forwarder [%s] hit PEER_FLOOD; circuit breaker open "
                    "for %.0fs (persisted), falling back to next healthy "
                    "account for %s.",
                    sender_tag, cooldown, rows[0]["destination_chat_id"],
                )
                if first_trip:
                    await _alert_forwarding(
                        bot_client,
                        f"peer_flood:{sender_tag}",
                        f"🚫 Forwarder account {sender_tag} is PEER_FLOOD "
                        f"restricted by Telegram. It is paused for "
                        f"{cooldown / 3600:.1f}h and skipped; other healthy "
                        f"forwarders keep delivering. Check @SpamBot on "
                        f"that account.",
                    )
                continue
            if isinstance(exc, FloodWaitError):
                wait = min(max(int(getattr(exc, "seconds", 60) or 60), 1), 86400)
                health.trip(sender, wait, "floodwait")
                account_level_error = True
                attempted_errors.append(exc)
                logger.warning(
                    "Forward to %s hit FloodWait (%ss) on [%s]; account "
                    "cooled down, failing over to next healthy forwarder...",
                    rows[0]["destination_chat_id"], wait, sender_tag,
                )
                continue
            if isinstance(exc, m.PERMANENT_FORWARD_ERRORS):
                attempted_errors.append(exc)
                logger.warning(
                    "Forward to destination %s rejected on [%s]: %s; "
                    "failing over to next healthy forwarder...",
                    rows[0]["destination_chat_id"], sender_tag, exc,
                )
                continue

            # Ambiguous failure: copies MAY have landed. Verify each before
            # any fallback — sending from the next account unverified is
            # exactly how one destination ends up with two copies.
            still = []
            unscanned = False
            for row in remaining:
                found, scanned = await _confirm_forward_checked(
                    sender, to_peer, int(row["published_message_id"]),
                    expected_source=row.get("published_chat_id"),
                    since=row.get("created_at"),
                )
                if found is not None:
                    await _mark_sent(row, found, sender)
                    logger.warning(
                        "Forward to %s reported %r but msg %s is already "
                        "there (msg id %s) — recorded, not re-sent.",
                        rows[0]["destination_chat_id"], str(exc)[:200],
                        row["published_message_id"], found,
                    )
                elif not scanned:
                    unscanned = True
                    still.append(row)
                else:
                    still.append(row)
            remaining = still
            if not remaining:
                return
            if unscanned:
                await _defer_all("stale_claim_reset", 60)
                logger.warning(
                    "Forward to %s failed ambiguously (%s) and could not "
                    "be verified; deferred for re-verification instead of "
                    "falling back and risking a duplicate.",
                    rows[0]["destination_chat_id"], exc,
                )
                return
            attempted_errors.append(exc)
            logger.warning(
                "Forward to destination %s failed on [%s]: %s; failing "
                "over to next healthy forwarder...",
                rows[0]["destination_chat_id"], sender_tag, exc,
            )

        # No healthy account delivered this destination group.
        if not remaining:
            return
        if account_level_error:
            remaining_waits = [health.cooldown_remaining(c) for c in candidates]
            wait = int(min(remaining_waits)) if remaining_waits else 60
            wait = max(60, min(wait, m.FORWARD_FLOODWAIT_MAX_DEFERRAL_SECONDS))
            last = attempted_errors[-1] if attempted_errors else "no healthy forwarder"
            await _defer_all(
                f"throttled: no healthy forwarder ({last})"[:500], wait
            )
            logger.warning(
                "Forward to destination %s deferred %ss: no healthy "
                "forwarder account (retry budget untouched).",
                rows[0]["destination_chat_id"], wait,
            )
            if pool and not any(health.is_available(c) for c in pool):
                await _alert_forwarding(
                    bot_client,
                    "no_healthy_forwarder",
                    "⚠️ No healthy forwarder account available (restricted / "
                    "flood-waiting) — destination forwards are deferred and "
                    "the main account was NOT used as a fallback. Check the "
                    "forwarder accounts in Forwarders.",
                )
            return
        permanent = bool(attempted_errors) and all(
            isinstance(e, m.PERMANENT_FORWARD_ERRORS) for e in attempted_errors
        )
        err_str = str(
            attempted_errors[-1] if attempted_errors
            else "All forwarder accounts failed"
        )[:500]
        for row in remaining:
            await db.run_async(
                db.mark_forward_failed, row["id"], err_str, permanent
            )
        logger.warning(
            "Forward to destination %s failed across all healthy "
            "accounts%s: %s",
            rows[0]["destination_chat_id"],
            " (permanent)" if permanent else "", err_str,
        )
    except asyncio.CancelledError:
        try:
            await _defer_all("stale_claim_reset", 1)
        except Exception:
            logger.exception("Could not release forward group on cancel")
        raise
    except Exception:
        try:
            await _defer_all("stale_claim_reset", 60)
        except Exception:
            logger.exception("Could not release forward group after crash")
        raise


async def _deliver_forward_row(row, candidates, pool, bot_client) -> None:
    """Single-row compat wrapper around the group delivery."""
    await _deliver_forward_group([row], candidates, pool, bot_client)


async def _drain_forward_queue(
    client: TelegramClient,
    forward_client: Optional[TelegramClient] = None,
    bot_client: Optional[TelegramClient] = None,
    media=None,
) -> None:
    """One pass over the pending destination-forward batch.

    Rows are grouped per (listing, destination) so an album forwards as
    one unit, and lanes are per DESTINATION (F25): groups for one group
    chat deliver strictly oldest-first while different destinations run
    in parallel. The pending query additionally refuses to surface a
    later post for a destination whose earlier post is still unresolved,
    so ordering holds across drains and accounts, not just within one
    pass. ``media`` is accepted for photo-path compatibility and ignored.
    """
    health = forwarding_health.health
    # Fetch enough rows that whole albums (<=10 siblings) are never split
    # by the batch limit; at most 10 groups deliver per pass.
    pending = await db.run_async(db.get_pending_forwardings, 50)
    if not pending:
        return

    groups: List[List[dict]] = []
    group_index: dict = {}
    for row in pending:
        key = (row["destination_id"], row.get("listing_id"),
               row["published_chat_id"])
        if key not in group_index:
            group_index[key] = len(groups)
            groups.append([])
        groups[group_index[key]].append(row)
    groups = groups[:10]

    explicit_pool_given = forward_client is not None
    if explicit_pool_given:
        if isinstance(forward_client, (list, tuple)):
            pool = [c for c in forward_client if c is not None]
        else:
            pool = [forward_client]
    elif m.forward_clients_pool:
        pool = [c for c in m.forward_clients_pool if c is not None]
    else:
        pool = []

    configured = await _forwarders_configured(explicit_pool_given, pool)
    # F28: disconnected accounts are not healthy; routing to them deferred
    # rows forever instead of using a connected account / alerting.
    healthy = [
        c for c in pool if health.is_available(c) and _client_connected(c)
    ]
    start = health.next_round_robin_start(healthy)

    jobs = []
    no_healthy_groups = 0
    for i, group in enumerate(groups):
        row = group[0]
        dest_refs = {
            row["destination_chat_id"],
            row.get("destination_username"),
            f"@{row['destination_username']}"
            if row.get("destination_username") else None,
        }
        restrict_to_main = (
            bool(pool)
            and m.FORWARD_SESSION_RESTRICT
            and m.FORWARD_SESSION_DESTINATIONS
            and not (dest_refs & m.FORWARD_SESSION_DESTINATIONS)
        )
        if restrict_to_main:
            # Explicit operator routing, not a fallback.
            candidates = (
                [client] if client is not None and _client_connected(client)
                else []
            )
            job_pool: List[TelegramClient] = []
        elif configured:
            if not healthy:
                no_healthy_groups += 1
                remaining_waits = [health.cooldown_remaining(c) for c in pool]
                wait = int(min(remaining_waits)) if remaining_waits else 60
                wait = max(60, min(wait, m.FORWARD_FLOODWAIT_MAX_DEFERRAL_SECONDS))
                for r in group:
                    await db.run_async(
                        db.defer_forwarding, r["id"],
                        "throttled: no healthy forwarder account available",
                        wait,
                    )
                continue
            offset = (start + i) % len(healthy)
            candidates = healthy[offset:] + healthy[:offset]
            job_pool = pool
        else:
            candidates = (
                [client] if client is not None and _client_connected(client)
                else []
            )
            job_pool = []
        if not candidates:
            no_healthy_groups += 1
            for r in group:
                await db.run_async(
                    db.defer_forwarding, r["id"],
                    "throttled: no sender account available", 60,
                )
            continue
        jobs.append((candidates[0], group, candidates, job_pool))

    if no_healthy_groups:
        # The main account is deliberately NOT used here: shifting
        # forwarding onto it when the forwarders are restricted/down is
        # how the main account gets restricted too. Defer + tell the admin.
        await _alert_forwarding(
            bot_client,
            "no_healthy_forwarder",
            f"⚠️ No healthy forwarder account available — "
            f"{no_healthy_groups} destination forward(s) deferred. The "
            f"main account was NOT used as a fallback. Check the "
            f"forwarder accounts (restriction / disconnect) in Forwarders.",
        )

    if jobs:
        # One lane per first-choice account (oldest group first on that
        # account, lanes in parallel); same-destination serialization is
        # enforced by the per-destination lock + ordering gate, so posts
        # cannot overtake inside a chat even across accounts (F25).
        lanes: dict = {}
        for first_choice, group, candidates, job_pool in jobs:
            lanes.setdefault(id(first_choice), []).append(
                (group, candidates, job_pool)
            )

        async def _run_lane(lane_jobs):
            for group, candidates, job_pool in lane_jobs:
                await _deliver_forward_group(
                    group, candidates, job_pool, bot_client
                )

        results = await asyncio.gather(
            *(_run_lane(lane_jobs) for lane_jobs in lanes.values()),
            return_exceptions=True,
        )
        for result in results:
            if isinstance(result, asyncio.CancelledError):
                raise result
            if isinstance(result, Exception):
                logger.exception(
                    "Forward delivery job crashed (rows stay claimed for "
                    "stale-claim verification)", exc_info=result,
                )
