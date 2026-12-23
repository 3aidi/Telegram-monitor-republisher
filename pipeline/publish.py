"""Publishing to destination, alerts, destination forwarding drain."""

import asyncio
import logging
from typing import List, Optional, Tuple

from telethon.errors import ChannelInvalidError, FloodWaitError
from telethon import TelegramClient

import admin_bot
import storage.db as db
import pipeline.filters as filters
import pipeline.photos as photos
import services.publish_guard as publish_guard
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
    - FloodWaitError is honored (sleeps the requested amount and continues).
    - Other failures retry up to PUBLISH_MAX_RETRIES with exponential backoff.
    - An ambiguous failure (a send that MAY have landed server-side before the
      error surfaced) is verified against the destination channel FIRST: an
      exact-text match returns that message id instead of resending, so a lost
      response can never produce a duplicate publication (F3 / NET-AMB).
    - Raises PublishError after exhausting retries (verification confirming the
      message is genuinely absent from the destination).
    """
    await publish_guard.throttle()
    delay = 3
    last_error = "unknown error"
    dest_peer = db.to_peer_reference(m.get_dest_channel())
    for attempt in range(1, m.PUBLISH_MAX_RETRIES + 1):
        try:
            # PHOTO-1: a listing with photo(s) publishes WITH them (caption
            # post, or photo(s)+text past the caption limit). Extra album/
            # photo message ids are stored on the row so forwarding and
            # SOLD cleanup cover every copy.
            sent_id, extra_photo_ids = await photos.send_post_with_photos(
                client, dest_peer, text, entities, listing
            )
            if extra_photo_ids and listing and listing.get("id"):
                await db.run_async(
                    db.set_published_photo_message_ids,
                    listing["id"],
                    extra_photo_ids,
                )
            m._mark_publish()
            return sent_id
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            last_error = str(exc)[:500]
            m._record_failure("publish_to_destination", last_error)
            flood_seconds = getattr(exc, "seconds", 0) or 0
            if flood_seconds:
                # FloodWait = nothing was sent; safe to sleep and retry blindly.
                logger.warning(
                    "FloodWait %ss hit while publishing (attempt %d/%d); sleeping.",
                    flood_seconds,
                    attempt,
                    m.PUBLISH_MAX_RETRIES,
                )
                await asyncio.sleep(flood_seconds)
                continue
            # Ambiguous timeout/error: the message may have landed even though
            # the response was lost. Confirm against the channel before retrying.
            try:
                existing_id = await publish_guard.confirm_message_on_destination(
                    client, dest_peer, text
                )
            except asyncio.CancelledError:
                raise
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
async def enqueue_destination_forwardings(
    listing_id: int, published_msg_id: int
) -> int:
    """Persist one pending forward for every ACTIVE destination."""
    dest_chan = m.get_dest_channel()
    if not dest_chan:
        return 0
    # PHOTO-1: album/overflow photo messages forward too, so destination
    # groups receive the photo(s), not just the caption/text post.
    listing = db.get_listing_by_id(listing_id)
    message_ids = [published_msg_id] + [
        extra_id
        for extra_id in db.get_published_photo_message_ids(listing)
        if extra_id != published_msg_id
    ]
    enqueued = 0
    for message_id in message_ids:
        enqueued += await db.run_async(
            db.queue_forwarding, listing_id, dest_chan, message_id
        )
    m.wake_forward_worker()
    return enqueued


async def _confirm_forward_on_destination(
    client: TelegramClient, to_peer, expected_channel_post_id: int
) -> Optional[int]:
    """Check whether a forward of channel post ``expected_channel_post_id``
    already exists in ``to_peer`` (F6 forward-verification).

    Only messages published by the bot are ever forwarded, and
    ``fwd_from.channel_post`` is the per-channel sequence id of the ORIGINAL
    message, so an exact match is definitive proof that a previous forward
    attempt actually landed even if its response was lost. Returns the message
    id found, else None (including when the destination can't be scanned —
    callers must treat that as ambiguous, never as license to blindly resend).
    """
    try:
        messages = await client.get_messages(to_peer, limit=25)
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.warning(
            "Could not scan destination %r for forward confirmation", to_peer
        )
        return None
    for msg in messages:
        fwd = getattr(msg, "fwd_from", None)
        if fwd is None:
            continue
        if getattr(fwd, "channel_post", None) == expected_channel_post_id:
            return getattr(msg, "id", None)
    return None


async def _drain_forward_queue(
    client: TelegramClient, forward_client: Optional[TelegramClient] = None
) -> None:
    """One pass over the pending destination-forward batch.

    Sequential (never a parallel forward storm), oldest-first, each destination
    isolated: one failing destination is marked and the next is still attempted.
    Uses the SAME FloodWait retry helper as publishing (TEL-1) with a bounded
    sleep budget so a long flood defers that destination instead of blocking
    the others. Rows are CLAIMED ('forwarding') before the external forward so
    two workers can never forward the same message, and an ambiguous failure is
    VERIFIED against the destination before it is retried or failed (F6).

    When ``forward_client`` is provided, destinations listed in
    FORWARD_SESSION_DESTINATIONS are sent by that dedicated account and every
    other destination by the main ``client``. Forwarding is paced with
    FORWARD_PACING_SECONDS between destinations so neither account bursts.
    """
    pending = await db.run_async(db.get_pending_forwardings, 10)
    fwd_pool: List[TelegramClient] = []
    if forward_client is not None:
        if isinstance(forward_client, (list, tuple)):
            fwd_pool = [c for c in forward_client if c is not None]
        else:
            fwd_pool = [forward_client]
    elif m.forward_clients_pool:
        fwd_pool = [c for c in m.forward_clients_pool if c is not None]

    for row in pending:
        fwd_id = row["id"]
        to_peer = db.to_peer_reference(row["destination_chat_id"])
        from_peer = db.to_peer_reference(row["published_chat_id"])
        expected_post_id = int(row["published_message_id"])

        if fwd_pool:
            if m.FORWARD_SESSION_RESTRICT and m.FORWARD_SESSION_DESTINATIONS:
                candidate_senders = list(fwd_pool) if row["destination_chat_id"] in m.FORWARD_SESSION_DESTINATIONS else [client]
            else:
                candidate_senders = list(fwd_pool)
        else:
            candidate_senders = [client]

        claimed = await db.run_async(db.claim_forwarding, fwd_id)
        if not claimed:
            logger.info(
                "Forward row #%s already claimed by another path; skipping.",
                fwd_id,
            )
            continue

        # A startup reset of a stale claim (crash between claim and forward)
        # marks the row so we VERIFY before forwarding: the previous attempt may
        # actually have landed, and a blind resend would duplicate it.
        if (row.get("error") or "") == "stale_claim_reset":
            already_there = await _confirm_forward_on_destination(
                candidate_senders[0], to_peer, expected_post_id
            )
            if already_there is not None:
                await db.run_async(
                    db.mark_forwarded,
                    fwd_id,
                    already_there,
                    forwarded_by=admin_bot.forwarder_identity(candidate_senders[0]),
                )
                logger.warning(
                    "Forward row #%s (msg %s) was already forwarded before restart "
                    "(msg id %s) — recorded, not re-sent.",
                    fwd_id,
                    expected_post_id,
                    already_there,
                )
                continue

        success = False
        last_error = None
        all_throttled = True

        for sender_idx, sender in enumerate(candidate_senders, start=1):
            sender_tag = f"fwd-account-{sender_idx}" if len(candidate_senders) > 1 else ("fwd-session" if fwd_pool else "main-session")

            async def _forward_call(s=sender):
                try:
                    return await s.forward_messages(
                        to_peer,
                        messages=[expected_post_id],
                        from_peer=from_peer,
                    )
                except (ValueError, ChannelInvalidError) as res_err:
                    # If the peer wasn't cached in this session yet (e.g. private group),
                    # refresh dialogs to fetch entity access_hash and retry once.
                    logger.info(
                        "Destination peer %s not resolved (%s); refreshing dialogs and retrying...",
                        row["destination_chat_id"],
                        res_err,
                    )
                    try:
                        await s.get_dialogs(limit=50)
                    except Exception as diag_err:
                        logger.debug("Failed refreshing dialogs during forward retry: %s", diag_err)
                    return await s.forward_messages(
                        to_peer,
                        messages=[expected_post_id],
                        from_peer=from_peer,
                    )

            try:
                sent_forward = await publish_guard.run_with_floodwait_retry(
                    _forward_call,
                    f"forward listing #{row['listing_id']} "
                    f"msg {expected_post_id} to {row['destination_chat_id']} via {sender_tag}",
                    max_total_sleep=m.FORWARD_FLOODWAIT_BUDGET_SECONDS,
                )
                dest_msg_id = None
                if isinstance(sent_forward, list) and sent_forward:
                    dest_msg_id = getattr(sent_forward[0], "id", None)
                elif sent_forward is not None:
                    dest_msg_id = getattr(sent_forward, "id", None)
                await db.run_async(
                    db.mark_forwarded,
                    fwd_id,
                    dest_msg_id,
                    forwarded_by=admin_bot.forwarder_identity(sender),
                )
                logger.info(
                    "Forwarded bot post #%s (msg %s) to destination %s [%s]",
                    row["listing_id"],
                    row["published_message_id"],
                    row["destination_chat_id"],
                    sender_tag,
                )
                success = True
                break
            except asyncio.CancelledError:
                raise
            except FloodWaitError as fwe:
                last_error = fwe
                logger.warning(
                    "Forward to %s hit FloodWait (%ss) on [%s]; failing over to next forwarder account...",
                    row["destination_chat_id"],
                    getattr(fwe, "seconds", 60),
                    sender_tag,
                )
                continue
            except Exception as exc:
                all_throttled = False
                last_error = exc
                already_there = await _confirm_forward_on_destination(
                    sender, to_peer, expected_post_id
                )
                if already_there is not None:
                    await db.run_async(
                        db.mark_forwarded,
                        fwd_id,
                        already_there,
                        forwarded_by=admin_bot.forwarder_identity(sender),
                    )
                    logger.warning(
                        "Forward to %s reported %r but the message is already there "
                        "(msg id %s) — recorded, not re-sent.",
                        row["destination_chat_id"],
                        str(exc)[:200],
                        already_there,
                    )
                    success = True
                    break
                logger.warning(
                    "Forward to destination %s failed on [%s]: %s; failing over to next forwarder account...",
                    row["destination_chat_id"],
                    sender_tag,
                    exc,
                )
                continue

        if not success:
            if isinstance(last_error, FloodWaitError) and all_throttled:
                wait = max(int(getattr(last_error, "seconds", 60) or 60), 60)
                capped = min(wait, m.FORWARD_FLOODWAIT_MAX_DEFERRAL_SECONDS)
                await db.run_async(
                    db.defer_forwarding,
                    fwd_id,
                    f"throttled: FloodWait {wait}s across accounts",
                    capped,
                )
                logger.warning(
                    "Forward to destination %s deferred %ss: all forwarder accounts throttled (retry budget untouched).",
                    row["destination_chat_id"],
                    capped,
                )
            else:
                permanent = isinstance(last_error, m.PERMANENT_FORWARD_ERRORS)
                err_str = str(last_error or "All forwarder accounts failed")[:500]
                await db.run_async(db.mark_forward_failed, fwd_id, err_str, permanent)
                logger.warning(
                    "Forward to destination %s failed across all accounts%s: %s",
                    row["destination_chat_id"],
                    " (permanent)" if permanent else "",
                    last_error,
                )
            continue

        if m.FORWARD_PACING_SECONDS > 0:
            await asyncio.sleep(m.FORWARD_PACING_SECONDS)
