"""Publishing to destination, alerts, destination forwarding drain."""

import asyncio
import logging
from typing import List, Optional, Tuple

from telethon.errors import ChannelInvalidError, FloodWaitError, PeerFloodError
from telethon import TelegramClient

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


async def _confirm_forward_checked(
    client: TelegramClient, to_peer, expected_channel_post_id: int
) -> Tuple[Optional[int], bool]:
    """``(message_id_or_None, scanned_ok)`` for a possible earlier forward.

    Only messages published by the bot are ever forwarded, and
    ``fwd_from.channel_post`` is the per-channel sequence id of the ORIGINAL
    message, so an exact match is definitive proof a previous attempt landed
    even if its response was lost. ``scanned_ok=False`` means the destination
    could not be read at all — the caller must treat that as AMBIGUOUS and
    must not blindly send (or fail over to another account), because the copy
    may already be there and a second send would duplicate it.
    """
    try:
        messages = await client.get_messages(to_peer, limit=25)
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.warning(
            "Could not scan destination %r for forward confirmation", to_peer
        )
        return None, False
    for msg in messages or []:
        fwd = getattr(msg, "fwd_from", None)
        if fwd is None:
            continue
        if getattr(fwd, "channel_post", None) == expected_channel_post_id:
            return getattr(msg, "id", None), True
    return None, True


async def _confirm_forward_on_destination(
    client: TelegramClient, to_peer, expected_channel_post_id: int
) -> Optional[int]:
    """Message id of an already-landed forward, else None (see checked twin)."""
    found, _scanned = await _confirm_forward_checked(
        client, to_peer, expected_channel_post_id
    )
    return found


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
    """DM the admin about a forwarding-health episode, throttled per key."""
    if not forwarding_health.health.should_alert(key, interval_seconds):
        return
    logger.error("Forwarding alert: %s", text)
    if not (bot_client and m.ADMIN_USER_ID):
        return
    try:
        await bot_client.send_message(m.ADMIN_USER_ID, text, parse_mode=None)
    except Exception:
        logger.exception("Failed to DM admin forwarding alert %s", key)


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


async def _deliver_forward_row(
    row: dict,
    candidates: List[TelegramClient],
    pool: List[TelegramClient],
    bot_client: Optional[TelegramClient],
) -> None:
    """Deliver ONE destination row, falling back across healthy accounts.

    ``candidates`` is this row's round-robin rotation of the healthy pool.
    Availability is re-checked before every attempt (a parallel lane may have
    tripped an account since dispatch), and each account's send runs under
    its own lock + pacing, so fallback traffic can never burst an account
    that another lane is already using.
    """
    health = forwarding_health.health
    fwd_id = row["id"]
    to_peer = db.to_peer_reference(row["destination_chat_id"])
    from_peer = db.to_peer_reference(row["published_chat_id"])
    expected_post_id = int(row["published_message_id"])

    claimed = await db.run_async(db.claim_forwarding, fwd_id)
    if not claimed:
        logger.info("Forward row #%s already claimed by another path; skipping.", fwd_id)
        return

    try:
        # A startup reset of a stale claim (crash between claim and forward)
        # marks the row so we VERIFY before forwarding: the previous attempt
        # may actually have landed, and a blind resend would duplicate it.
        if (row.get("error") or "") == "stale_claim_reset":
            found, scanned = await _confirm_forward_checked(
                candidates[0], to_peer, expected_post_id
            )
            if found is not None:
                await db.run_async(
                    db.mark_forwarded, fwd_id, found,
                    forwarded_by=admin_bot.forwarder_identity(candidates[0]),
                )
                logger.warning(
                    "Forward row #%s (msg %s) was already forwarded before restart "
                    "(msg id %s) — recorded, not re-sent.",
                    fwd_id, expected_post_id, found,
                )
                return
            if not scanned:
                # Cannot prove absence: keep the verify marker and retry the
                # check later instead of risking a duplicate.
                await db.run_async(
                    db.defer_forwarding, fwd_id, "stale_claim_reset", 60
                )
                logger.warning(
                    "Forward row #%s could not be verified against %s; "
                    "deferred for re-verification, not re-sent.",
                    fwd_id, row["destination_chat_id"],
                )
                return

        attempted_errors: List[Exception] = []
        account_level_error = False  # PEER_FLOOD / FloodWait: not the group's fault

        for sender in candidates:
            if not health.is_available(sender):
                account_level_error = True
                continue
            sender_tag = _sender_label(sender, pool)

            async def _forward_call(s=sender):
                try:
                    return await s.forward_messages(
                        to_peer, messages=[expected_post_id], from_peer=from_peer
                    )
                except (ValueError, ChannelInvalidError) as res_err:
                    # Peer not cached in this session yet (e.g. private
                    # group): refresh dialogs for the access_hash, retry once.
                    logger.info(
                        "Destination peer %s not resolved (%s); refreshing dialogs and retrying...",
                        row["destination_chat_id"], res_err,
                    )
                    try:
                        await s.get_dialogs(limit=50)
                    except Exception as diag_err:
                        logger.debug(
                            "Failed refreshing dialogs during forward retry: %s", diag_err
                        )
                    return await s.forward_messages(
                        to_peer, messages=[expected_post_id], from_peer=from_peer
                    )

            outcome = None  # ("sent", msg_id) | ("error", exc)
            async with health.lock_for(sender):
                if not health.is_available(sender):
                    # Tripped by a parallel lane while we waited for the lock.
                    account_level_error = True
                    continue
                await health.pace(sender, m.FORWARD_PACING_SECONDS)
                health.note_send(sender)
                try:
                    sent_forward = await publish_guard.run_with_floodwait_retry(
                        _forward_call,
                        f"forward listing #{row['listing_id']} msg {expected_post_id} "
                        f"to {row['destination_chat_id']} via {sender_tag}",
                        max_total_sleep=m.FORWARD_FLOODWAIT_BUDGET_SECONDS,
                    )
                    dest_msg_id = None
                    if isinstance(sent_forward, list) and sent_forward:
                        dest_msg_id = getattr(sent_forward[0], "id", None)
                    elif sent_forward is not None:
                        dest_msg_id = getattr(sent_forward, "id", None)
                    outcome = ("sent", dest_msg_id)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # classified below, outside the lock
                    outcome = ("error", exc)

            if outcome[0] == "sent":
                # Mark THIS destination sent immediately: whatever happens to
                # the other destinations (FloodWait, crash), this row is done
                # and will never be attempted again.
                await db.run_async(
                    db.mark_forwarded, fwd_id, outcome[1],
                    forwarded_by=admin_bot.forwarder_identity(sender),
                )
                logger.info(
                    "Forwarded bot post #%s (msg %s) to destination %s [%s]",
                    row["listing_id"], row["published_message_id"],
                    row["destination_chat_id"], sender_tag,
                )
                return

            exc = outcome[1]
            if isinstance(exc, PeerFloodError):
                # Account-wide spam restriction: nothing was sent, and every
                # further attempt from this account will fail the same way.
                # Trip the breaker, alert once, fall back for THIS row only.
                cooldown = float(
                    getattr(m, "FORWARD_PEER_FLOOD_COOLDOWN_SECONDS", 21600)
                )
                first_trip = health.trip(sender, cooldown, "peer_flood")
                account_level_error = True
                attempted_errors.append(exc)
                logger.warning(
                    "Forwarder [%s] hit PEER_FLOOD; circuit breaker open for "
                    "%.0fs, falling back to next healthy account for %s.",
                    sender_tag, cooldown, row["destination_chat_id"],
                )
                if first_trip:
                    await _alert_forwarding(
                        bot_client,
                        f"peer_flood:{sender_tag}",
                        f"🚫 Forwarder account {sender_tag} is PEER_FLOOD "
                        f"restricted by Telegram. It is paused for "
                        f"{cooldown / 3600:.1f}h and skipped; other healthy "
                        f"forwarders keep delivering. Check @SpamBot on that "
                        f"account.",
                    )
                continue
            if isinstance(exc, FloodWaitError):
                # Inline budget spent: nothing was sent. Cool THIS account
                # down for the requested wait instead of sleeping in-lane or
                # re-trying it on the next row, then fall back.
                wait = min(max(int(getattr(exc, "seconds", 60) or 60), 1), 86400)
                health.trip(sender, wait, "floodwait")
                account_level_error = True
                attempted_errors.append(exc)
                logger.warning(
                    "Forward to %s hit FloodWait (%ss) on [%s]; account cooled "
                    "down, failing over to next healthy forwarder...",
                    row["destination_chat_id"], wait, sender_tag,
                )
                continue
            if isinstance(exc, m.PERMANENT_FORWARD_ERRORS):
                # Definitive rejection (not a member / cannot write / invalid
                # peer): nothing was sent, another account may still succeed.
                attempted_errors.append(exc)
                logger.warning(
                    "Forward to destination %s rejected on [%s]: %s; "
                    "failing over to next healthy forwarder...",
                    row["destination_chat_id"], sender_tag, exc,
                )
                continue

            # Ambiguous failure: the copy MAY have landed. Verify before any
            # fallback — sending from the next account unverified is exactly
            # how one destination ends up with two copies.
            found, scanned = await _confirm_forward_checked(
                sender, to_peer, expected_post_id
            )
            if found is not None:
                await db.run_async(
                    db.mark_forwarded, fwd_id, found,
                    forwarded_by=admin_bot.forwarder_identity(sender),
                )
                logger.warning(
                    "Forward to %s reported %r but the message is already there "
                    "(msg id %s) — recorded, not re-sent.",
                    row["destination_chat_id"], str(exc)[:200], found,
                )
                return
            if not scanned:
                await db.run_async(
                    db.defer_forwarding, fwd_id, "stale_claim_reset", 60
                )
                logger.warning(
                    "Forward to %s failed ambiguously (%s) and could not be "
                    "verified; deferred for re-verification instead of "
                    "falling back and risking a duplicate.",
                    row["destination_chat_id"], exc,
                )
                return
            attempted_errors.append(exc)
            logger.warning(
                "Forward to destination %s failed on [%s]: %s; "
                "failing over to next healthy forwarder...",
                row["destination_chat_id"], sender_tag, exc,
            )

        # No healthy account delivered this destination.
        if account_level_error:
            # Restriction/throttling is the accounts' state, not proof the
            # destination is broken: defer without consuming the retry budget
            # until the soonest account cools down.
            remaining = [
                health.cooldown_remaining(c) for c in candidates
            ]
            wait = int(min(remaining)) if remaining else 60
            wait = max(60, min(wait, m.FORWARD_FLOODWAIT_MAX_DEFERRAL_SECONDS))
            last = attempted_errors[-1] if attempted_errors else "no healthy forwarder"
            await db.run_async(
                db.defer_forwarding, fwd_id,
                f"throttled: no healthy forwarder ({last})"[:500], wait,
            )
            logger.warning(
                "Forward to destination %s deferred %ss: no healthy forwarder "
                "account (retry budget untouched).",
                row["destination_chat_id"], wait,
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
            attempted_errors[-1] if attempted_errors else "All forwarder accounts failed"
        )[:500]
        await db.run_async(db.mark_forward_failed, fwd_id, err_str, permanent)
        logger.warning(
            "Forward to destination %s failed across all healthy accounts%s: %s",
            row["destination_chat_id"],
            " (permanent)" if permanent else "", err_str,
        )
    except asyncio.CancelledError:
        # Shutdown mid-delivery is ambiguous (the copy may have landed):
        # hand the row back with the verify marker so the next drain checks
        # the destination before any re-send.
        try:
            await db.run_async(db.defer_forwarding, fwd_id, "stale_claim_reset", 1)
        except Exception:
            logger.exception("Could not release forward row #%s on cancel", fwd_id)
        raise
    except Exception:
        # Unexpected crash after the claim: never leave the row stuck in
        # 'forwarding' until the next restart. Hand it back with the verify
        # marker — the next drain confirms against the destination first, so
        # this cannot duplicate a copy that did land.
        try:
            await db.run_async(db.defer_forwarding, fwd_id, "stale_claim_reset", 60)
        except Exception:
            logger.exception("Could not release forward row #%s after crash", fwd_id)
        raise


async def _drain_forward_queue(
    client: TelegramClient,
    forward_client: Optional[TelegramClient] = None,
    bot_client: Optional[TelegramClient] = None,
    media=None,
) -> None:
    """One pass over the pending destination-forward batch.

    Destinations are assigned round-robin across the healthy forwarder
    accounts and delivered in parallel (per-account lock + pacing inside
    ``_deliver_forward_row``); a failed destination falls back through the
    remaining healthy accounts in rotation order and is then deferred/failed
    without affecting the others. ``media`` is accepted for photo-path
    compatibility and ignored (the channel post copy carries its media).
    """
    health = forwarding_health.health
    pending = await db.run_async(db.get_pending_forwardings, 10)
    if not pending:
        return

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
    healthy = [c for c in pool if health.is_available(c)]
    start = health.next_round_robin_start(healthy)

    jobs = []
    no_healthy_rows = 0
    for i, row in enumerate(pending):
        restrict_to_main = (
            bool(pool)
            and m.FORWARD_SESSION_RESTRICT
            and m.FORWARD_SESSION_DESTINATIONS
            and row["destination_chat_id"] not in m.FORWARD_SESSION_DESTINATIONS
        )
        if restrict_to_main:
            # Explicit operator routing, not a fallback.
            candidates = [client] if client is not None else []
            job_pool: List[TelegramClient] = []
        elif configured:
            if not healthy:
                no_healthy_rows += 1
                remaining = [health.cooldown_remaining(c) for c in pool]
                wait = int(min(remaining)) if remaining else 60
                wait = max(60, min(wait, m.FORWARD_FLOODWAIT_MAX_DEFERRAL_SECONDS))
                await db.run_async(
                    db.defer_forwarding, row["id"],
                    "throttled: no healthy forwarder account available", wait,
                )
                continue
            offset = (start + i) % len(healthy)
            candidates = healthy[offset:] + healthy[:offset]
            job_pool = pool
        else:
            candidates = [client] if client is not None else []
            job_pool = []
        if not candidates:
            no_healthy_rows += 1
            await db.run_async(
                db.defer_forwarding, row["id"],
                "throttled: no sender account available", 60,
            )
            continue
        jobs.append((candidates[0], row, candidates, job_pool))

    if no_healthy_rows:
        # The main account is deliberately NOT used here: shifting forwarding
        # onto it when the forwarders are restricted/down is how the main
        # account gets restricted too. Defer + tell the admin instead.
        await _alert_forwarding(
            bot_client,
            "no_healthy_forwarder",
            f"⚠️ No healthy forwarder account available — {no_healthy_rows} "
            f"destination forward(s) deferred. The main account was NOT used "
            f"as a fallback. Check the forwarder accounts (restriction / "
            f"disconnect) in Forwarders.",
        )

    if jobs:
        # One lane per first-choice account: rows in a lane deliver oldest
        # first (a FloodWait on a later row can never jump ahead of and
        # defer an earlier row on the same account), lanes run in parallel.
        lanes: dict = {}
        for first_choice, row, candidates, job_pool in jobs:
            lanes.setdefault(id(first_choice), []).append(
                (row, candidates, job_pool)
            )

        async def _run_lane(lane_jobs):
            for row, candidates, job_pool in lane_jobs:
                await _deliver_forward_row(row, candidates, job_pool, bot_client)

        results = await asyncio.gather(
            *(_run_lane(lane_jobs) for lane_jobs in lanes.values()),
            return_exceptions=True,
        )
        for result in results:
            if isinstance(result, asyncio.CancelledError):
                raise result
            if isinstance(result, Exception):
                logger.exception(
                    "Forward delivery job crashed (row stays claimed for "
                    "stale-claim verification)", exc_info=result,
                )
