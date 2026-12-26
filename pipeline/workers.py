"""Background workers: held/approved/forward/health/retention/backup/rephrase."""

import asyncio
import logging
import time
from datetime import datetime, timezone
from typing import Optional, Tuple

from telethon import TelegramClient, events

import admin_bot
import services.ai_rephraser as ai_rephraser
import storage.db as db
import pipeline.filters as filters
import pipeline.parser as parser
import services.publish_guard as publish_guard
from core.config import get_float_env, get_int_env

import main as m

logger = logging.getLogger("monitor")

async def supplier_resolution_worker(
    client: TelegramClient,
    bot_client: Optional[TelegramClient],
    stop_event: asyncio.Event,
    interval: int = 30,
) -> None:
    """
    Periodic self-healing for suppliers that could not be resolved yet.
    """
    while not stop_event.is_set():
        try:
            resolved = await m.resolve_supplier_entities(client, only_unresolved=True)
            fresh = [s for s in resolved if s.get("channel_id") is not None]
            for s in fresh:
                if not (bot_client and m.ADMIN_USER_ID):
                    break
                try:
                    await bot_client.send_message(
                        m.ADMIN_USER_ID,
                        f"🟢 Self-healed source `{m._supplier_label(s)}` — now monitoring "
                        f"it again (id `{s['channel_id']}`).",
                    )
                except Exception:
                    logger.exception(
                        "Could not DM admin about self-healed supplier %s",
                        m._supplier_label(s),
                    )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Supplier resolution loop crashed (will retry next tick)")
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=interval)
        except asyncio.CancelledError:
            raise
        except asyncio.TimeoutError:
            pass

async def _recover_stale_publish_claims(client: TelegramClient) -> None:
    """Resolve publish claims abandoned mid-flight (F3 crash recovery).

    A claim held while the process died leaves the listing in 'publishing'.
    The claim timestamp (updated_at) plus PUBLISH_CLAIM_GRACE_SECONDS decides
    abandonment. Every stale row is verified against the destination channel:

    * message present -> the last attempt actually landed; record it as
      published (exact same deterministic text as the crashed attempt, since
      the post number was persisted at claim time) so it is NEVER re-sent;
    * message absent  -> the crashed attempt never reached Telegram; release
      the claim back to 'approved' so the normal drain claims + publishes it.
    """
    stale = await db.run_async(db.get_stale_publish_claims, m.PUBLISH_CLAIM_GRACE_SECONDS, 10)
    for row in stale:
        listing_id = row["id"]
        content_text = row.get("clean_text") or row.get("raw_text") or ""
        content_lines = [ln.strip() for ln in content_text.split("\n") if ln.strip()]
        try:
            out_text, entities = parser.build_ai_message(
                content_lines=content_lines,
                platform=row.get("platform_name"),
                contact_username=m.CONTACT_USERNAME,
                header_emoji=await db.header_emoji_for_listing(listing_id),
                post_number=row.get("post_number"),
                source_text=row.get("raw_text"),
            )
        except Exception:
            # Cannot rebuild the text => cannot verify => must NOT release
            # (F5): the post may already be live. Keep the claim; recovery
            # retries after the next grace window.
            logger.exception(
                "Could not rebuild deterministic text for stale claim on "
                "listing #%s; keeping claim for later verification.",
                listing_id,
            )
            await db.run_async(db.touch_publish_claim, listing_id)
            continue

        # Verify the channel the claim targeted (pinned at claim time),
        # not whatever the main channel happens to be now.
        dest_chan = row.get("published_chat_id") or m.get_dest_channel()
        found_id, scanned = (
            await publish_guard.confirm_message_on_destination_checked(
                client, db.to_peer_reference(dest_chan), out_text,
                since=row.get("updated_at"),
            )
        )
        if not scanned:
            # F5: 'could not look' is not 'not there'. Keep the claim and
            # re-verify next grace window instead of republishing a post
            # that may already be live.
            await db.run_async(db.touch_publish_claim, listing_id)
            logger.warning(
                "Stale publish claim for listing #%s could not be verified "
                "(channel unreadable); claim kept, NOT released.",
                listing_id,
            )
            continue
        dest_peer = db.to_peer_reference(m.get_dest_channel())
        found_id = await publish_guard.confirm_message_on_destination(
            client, dest_peer, out_text
        )
        # F27: overflow/album photo ids were recorded incrementally, so
        # recovery knows exactly what else is on the channel.
        extra_photo_ids = [
            i for i in db.get_published_photo_message_ids(row)
            if i != found_id
        ]
        if found_id is not None and len(extra_photo_ids) != len(
            db.get_published_photo_message_ids(row)
        ):
            # The main id had leaked into the extras: dedupe the record so
            # forwarding/SOLD never double-count the post itself.
            await db.run_async(
                db.set_published_photo_message_ids, listing_id, extra_photo_ids
            )
        if found_id is not None:
            await db.run_async(
                db.update_listing_status,
                listing_id=listing_id,
                status="published",
                published_message_id=found_id,
                published_chat_id=dest_chan,
                post_number=row.get("post_number"),
            )
            await m.enqueue_destination_forwardings(listing_id, found_id)
            logger.warning(
                "Recovered stale publish claim for listing #%s: message already on "
                "destination (msg id %s) — recorded, not re-sent.",
                listing_id,
                found_id,
            )
        else:
            if extra_photo_ids:
                # The text never landed but its overflow photos did:
                # delete the orphans BEFORE releasing, or the retry would
                # publish a second set beside them (F27). If cleanup
                # fails, keep the claim for the next recovery pass rather
                # than releasing into a duplicate.
                try:
                    await client.delete_messages(dest_peer, extra_photo_ids)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception(
                        "Could not delete orphan overflow photos %s for "
                        "listing #%s; keeping claim for next recovery.",
                        extra_photo_ids, listing_id,
                    )
                    continue
                await db.run_async(
                    db.set_published_photo_message_ids, listing_id, []
                )
                logger.warning(
                    "Deleted %d orphan overflow photo(s) for listing #%s "
                    "before releasing its publish claim.",
                    len(extra_photo_ids), listing_id,
                )
            await db.run_async(db.release_publish_claim, listing_id, "approved")
            logger.warning(
                "Released stale publish claim for listing #%s (no message on "
                "destination); it will be re-claimed and published on the next drain.",
                listing_id,
            )


# WORKER-1: rate limiting for a persistent held-queue read fault. The first
# failure is reported with a full traceback; repeats inside the window are
# suppressed entirely, and the next report is due at most every 5 minutes. This
# keeps a hard fault visible without letting a 5-second poll bury the journal
# (it produced 3843 tracebacks and hid the ingest failure during the outage).
_HELD_QUERY_ERROR_WINDOW_SECONDS = 300.0
m._held_query_error_at: float = 0.0
m._held_query_error_count: int = 0


def _note_held_query_error(exc: BaseException) -> None:
    """Log a held-queue read failure, rate limited. Never raises."""
    now = time.monotonic()
    m._held_query_error_count += 1
    if now - m._held_query_error_at >= _HELD_QUERY_ERROR_WINDOW_SECONDS:
        m._held_query_error_at = now
        logger.exception(
            "HELD WORKER STUCK: could not read due held listings "
            "(%d failure(s) so far). No listing can be quarantined, evaluated, or "
            "published until this clears. Cause: %s",
            m._held_query_error_count,
            exc,
        )


def _clear_held_query_error() -> None:
    """Reset rate limiting after a successful read so the next fault is loud."""
    if m._held_query_error_count:
        logger.info("HELD WORKER RECOVERED after %d failure(s).", m._held_query_error_count)
    m._held_query_error_at = 0.0
    m._held_query_error_count = 0


async def drain_held_listings(
    client: TelegramClient,
    bot_client: Optional[TelegramClient],
    limit: int = 10,
) -> int:
    """Evaluate one batch of due quarantine rows. Returns how many were drained.

    Extracted from ``held_listings_worker`` so there is exactly ONE definition of
    the claim-then-decide sequence, callable directly by tests without running
    the worker loop (or waiting out the real 100s hold).

    Per due row:
      * claim it atomically — WIN means no older identical listing is active, so
        proceed to _evaluate_listing (filter, AI, publish or review);
      * LOSE means an older identical copy already claimed it, so record
        skipped_duplicate + duplicate_of.

    Duplicate alerts are DEFERRED to the end of the batch and sent once per
    winner. Alerting inline would fire on the first twin, before the rest of the
    burst had been marked, so the card could only ever name one dropped id
    ("kept #1, dropped #2") while silently swallowing #3 #4 #5 — which is the
    flood the user complained about, just with the extra copies invisible. The
    deferral lets send_skipped_alert re-read every copy that lost to the same
    winner and name the whole burst in one card.

    Never raises for a single bad row: it is failed loudly and the batch
    continues, so one poisoned listing cannot stall the queue.
    """
    try:
        due = await db.run_async(db.get_held_listings_due, limit)
    except Exception as exc:
        # WORKER-1: this call used to sit outside any try, so a schema fault
        # escaped to held_listings_worker's outer handler and logged a full
        # traceback every 5 seconds — 3843 of them across a 5.5h outage, which
        # buried the actual ingest failure in the journal. Report it once, then
        # stay quiet until the fault changes, so a persistent problem is still
        # obvious without flooding. Re-raised so the worker's failure counter
        # still records it.
        _note_held_query_error(exc)
        raise
    _clear_held_query_error()
    drained = 0
    # winner_id -> a representative loser, filled as twins lose their claim.
    burst_losers: dict = {}
    winners = []
    for listing in due:
        listing_id = listing["id"]
        try:
            won_id = await db.run_async(
                db.claim_held_listing, listing_id, m.DEDUP_HOURS
            )
            if won_id == listing_id:
                winners.append(listing)
                drained += 1
                continue

            # Lost the claim: an older identical copy owns this content.
            await db.run_async(db.mark_duplicate_of, listing_id, won_id)
            await db.run_async(
                db.log_skip,
                listing.get("supplier_id"),
                listing.get("source_message_id"),
                filters.REASON_DUPLICATE,
                listing.get("raw_text") or "",
            )
            await db.run_async(
                db.record_audit,
                filters.REASON_DUPLICATE,
                listing_id,
                detail=f"duplicate of #{won_id}",
            )
            logger.info(
                "Listing #%s is a duplicate of #%s (quarantine claim); skipped.",
                listing_id,
                won_id,
            )
            # Keep the LOWEST loser id per winner: that is the one card the
            # grouped alert allows to speak for the whole burst.
            prior = burst_losers.get(won_id)
            if prior is None or listing_id < prior["id"]:
                burst_losers[won_id] = listing
            drained += 1
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # A failure claiming one listing must not stall the queue
            try:
                await db.run_async(
                    db.mark_listing_failed,
                    listing_id,
                    f"quarantine claim error: {str(exc)[:500]}",
                )
            except Exception:
                pass
            logger.exception("Error claiming quarantined listing #%s", listing_id)
            m._record_failure("drain_held_listings.claim", str(exc))

    async def _safe_eval(l: dict) -> None:
        lid = l["id"]
        try:
            await m._evaluate_listing(client, bot_client, l)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            try:
                await db.run_async(
                    db.mark_listing_failed,
                    lid,
                    f"quarantine evaluation error: {str(exc)[:500]}",
                )
                await db.run_async(
                    db.record_audit,
                    "quarantine_error_failed",
                    lid,
                    detail=str(exc)[:500],
                )
            except Exception:
                logger.exception(
                    "Could not mark listing #%s failed after quarantine error",
                    lid,
                )
            logger.exception("Error evaluating quarantined listing #%s", lid)
            m._record_failure("drain_held_listings", str(exc))

    if winners:
        await asyncio.gather(*[_safe_eval(w) for w in winners])

    # One grouped card per burst, emitted only after every twin in this batch has
    # been marked, so the card can name the complete set of dropped ids.
    for won_id, loser in burst_losers.items():
        try:
            await m._alert_admin_on_skip(
                bot_client,
                {
                    "channel_username": loser.get("supplier_username"),
                    "display_name": loser.get("supplier_display_name"),
                },
                loser["id"],
                filters.REASON_DUPLICATE,
                duplicate_of=won_id,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # A failed alert must never undo the dedup that already happened.
            logger.exception(
                "Failed to send grouped duplicate alert for winner #%s", won_id
            )
            m._record_failure("drain_held_listings.alert", str(exc))

    return drained


async def held_listings_worker(
    client: TelegramClient, stop_event: asyncio.Event, bot_client: Optional[TelegramClient]
) -> None:
    """Drain the dedup quarantine: decide each listing once its hold expires.

    Ingest only parks a listing as 'held' (see _process_supplier_message). This
    worker is where every decision actually happens, which is the whole point:
    by the time a row is due, the rest of its burst has arrived, so the claim can
    see the twins that a decision made on arrival would have missed.

    Crash safety needs no repair path: a row stranded in 'held' by a hard kill
    is already past its hold_until, so the drain query picks it up. The claim is
    idempotent, so re-draining a row that was mid-evaluation is harmless.
    """
    ticks = 0
    while not stop_event.is_set():
        m._mark_worker_heartbeat("held_worker")
        ticks += 1
        try:
            await drain_held_listings(client, bot_client, 10)
            if ticks % 6 == 0:
                # Crash recovery for stale 'received' listings (Task 5)
                stale_received = await db.run_async(db.claim_stale_received_listing, 120, 5)
                for stale in stale_received:
                    logger.info("held_worker: recovering stale received listing #%s", stale["id"])
                    await m._evaluate_listing(client, bot_client, stale)
            m._clear_worker_failure("held_worker")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # WORKER-1: the underlying read fault is already reported with full
            # detail and rate limited by drain_held_listings(). Logging another
            # traceback here on every 5s tick is what buried the journal during
            # the outage, so keep this line short and let the rate limiter own
            # the detail.
            m._note_worker_failure("held_worker")
            logger.error("Held listings worker tick failed: %s", exc)
            m._record_failure("held_listings_worker", "loop error")
            await m._alert_stuck_workers(bot_client)

        try:
            await m._wait_or_wake(m.get_wake_held_worker(), stop_event, timeout=1.0)
        except asyncio.CancelledError:
            raise


async def _publish_one_approved(
    client: TelegramClient, listing: dict, bot_client: Optional[TelegramClient]
) -> None:
    """Publish ONE approved listing. Raises on failure; the caller isolates
    the failure to this row (bounded backoff / quarantine) so a poison row
    can never stall the listings behind it."""
    listing_id = listing["id"]
    # DEDUP-RECHECK: the last line of defence before an external
    # send. Dedup used to run only at ingest, so a listing that sat
    # in the review queue for hours published with no duplicate check
    # at all — and two rows both awaiting the admin could each win
    # their own claim and both ship. Fails closed.
    unique_ok, twin_id = await db.run_async(
        db.assert_still_unique, listing_id, m.DEDUP_HOURS
    )
    if not unique_ok:
        await db.run_async(
            db.mark_duplicate_of, listing_id, twin_id
        )
        await db.run_async(
            db.record_audit,
            "duplicate_at_publish",
            listing_id,
            detail=f"already published as #{twin_id}",
        )
        logger.warning(
            "Listing #%s blocked at publish: identical copy already "
            "published as #%s. Marked skipped_duplicate.",
            listing_id,
            twin_id,
        )
        await m._alert_admin_duplicate_at_publish(
            bot_client, listing_id, twin_id
        )
        return
    # clean_text already holds the AI-rewritten body (or the raw fallback
    # for listings captured before AI was available).
    content_text = listing.get("clean_text") or listing.get("raw_text") or ""
    content_lines = [ln.strip() for ln in content_text.split("\n") if ln.strip()]
    # Stable across retries (F29): reserved once on the row, never redrawn.
    post_number = await db.run_async(db.reserve_post_number, listing_id)

    # F3: atomic claim BEFORE any external send. Only the single
    # winner proceeds; a second worker, admin double-tap, or
    # crash-retry sees status 'publishing' / non-NULL msg id here and
    # must NOT send another Telegram message.
    #
    # The claim is ALSO the authoritative final dedup gate, so a
    # twin that committed between the pre-check above and here makes
    # this return False. Distinguish the two causes: re-read the twin
    # to tell "a copy beat me to the channel" from "someone else
    # already owns this row".
    claimed = await db.run_async(
        db.claim_listing_for_publish,
        listing_id,
        post_number,
        m.DEDUP_HOURS,
    )
    if not claimed:
        race_twin = None
        if not listing.get("manual_override"):
            race_twin = await db.run_async(
                db.get_earlier_duplicate_twin, listing_id, m.DEDUP_HOURS
            )
        if race_twin is not None:
            await db.run_async(
                db.mark_duplicate_of, listing_id, race_twin
            )
            await db.run_async(
                db.record_audit,
                "duplicate_at_publish",
                listing_id,
                detail=f"lost publish claim race to #{race_twin}",
            )
            logger.warning(
                "Listing #%s lost the publish claim race to twin #%s; "
                "marked skipped_duplicate.",
                listing_id,
                race_twin,
            )
            await m._alert_admin_duplicate_at_publish(
                bot_client, listing_id, race_twin
            )
        else:
            logger.info(
                "Listing #%s already claimed for publishing by another "
                "path; skipping.",
                listing_id,
            )
        return

    out_text, entities = parser.build_ai_message(
        content_lines=content_lines,
        platform=listing.get("platform_name"),
        contact_username=m.CONTACT_USERNAME,
        header_emoji=await db.header_emoji_for_listing(listing_id),
        post_number=post_number,
        source_text=listing.get("raw_text"),
    )

    # PublishError / unexpected errors propagate to the worker's per-listing
    # isolation handler, which applies bounded retry/backoff and quarantine
    # instead of failing the listing terminally on the first bad tick.
    try:
        published_msg_id = await m.publish_to_destination(
            client, out_text, entities, listing=listing
        )
    except publish_guard.PublishUnknownError as exc:
        # F5: may already be live; the claim stays 'publishing' and stale
        # recovery resolves it by verification. Never requeue/failed here.
        logger.warning(
            "Approved listing #%s publish outcome unverifiable (%s); "
            "claim kept for recovery.", listing_id, exc,
        )
        return

    try:
        await db.run_async(
            db.update_listing_status,
            listing_id=listing_id,
            status="published",
            published_message_id=published_msg_id,
            published_chat_id=m.get_dest_channel(),
            post_number=post_number,
        )
        await db.run_async(db.record_audit, "published_approved", listing_id, detail=published_msg_id)
        await m.enqueue_destination_forwardings(listing_id, published_msg_id)
    except Exception as exc:
        logger.exception(
            "Worker published approved listing #%s (msg id %s) but bookkeeping failed: %s",
            listing_id, published_msg_id, exc,
        )
        try:
            await db.run_async(
                db.update_listing_status,
                listing_id=listing_id,
                status="published",
                published_message_id=published_msg_id,
                published_chat_id=m.get_dest_channel(),
                post_number=post_number,
            )
            await m.enqueue_destination_forwardings(listing_id, published_msg_id)
        except Exception:
            logger.exception("Could not record published state for listing #%s", listing_id)
    logger.info(
        "Worker published approved listing #%s to %s (msg id: %s)",
        listing_id,
        m.DEST_CHANNEL,
        published_msg_id,
    )


async def approved_listings_worker(
    client: TelegramClient, stop_event: asyncio.Event, bot_client: Optional[TelegramClient]
) -> None:
    """Publish admin-approved listings (DLQ-safe: requires published_message_id IS NULL).

    Approval is the deliberate signal to publish: the queue drain runs even
    while "All Stop" is on. Pausing only gates the AUTOMATIC publish paths
    (buy-intent auto-publish and the deterministic AI-down fallback), never a
    listing an admin has explicitly approved.
    """
    while not stop_event.is_set():
        m._mark_worker_heartbeat("approved_worker")
        try:
            # F3: first resolve claims that died mid-publish (crash between the
            # claim and the DB bookkeeping). Verification-based recovery either
            # records the message that actually landed or releases the claim.
            try:
                await _recover_stale_publish_claims(client)
            except asyncio.CancelledError:
                raise
            except Exception:
                # A recovery failure must not stall fresh approved publishes.
                logger.exception("Stale publish-claim recovery failed; continuing")
            approved = await db.run_async(db.get_approved_listings_to_publish, 5)
            for listing in approved:
                try:
                    await _publish_one_approved(client, listing, bot_client)
                except asyncio.CancelledError:
                    raise
                except m.PublishFloodWaitError as exc:
                    # FloodWait is throttling, not a failed attempt (F29):
                    # defer to publish_retry_at, retry budget untouched,
                    # and the rest of the queue keeps moving.
                    await db.run_async(
                        db.defer_publish_floodwait, listing["id"], exc.seconds
                    )
                    logger.warning(
                        "Approved listing #%s deferred %.0fs for publish "
                        "FloodWait (attempt budget untouched).",
                        listing["id"], exc.seconds,
                    )
                except Exception as exc:
                    # Poison-row isolation: whatever this row did (bad data,
                    # render error, publish failure), it backs off
                    # exponentially and quarantines after a bounded number of
                    # attempts — the rest of the batch still publishes now.
                    listing_id = listing["id"]
                    try:
                        result = await db.run_async(
                            db.record_approved_publish_failure,
                            listing_id,
                            str(exc)[:500],
                            max_attempts=getattr(m, "APPROVED_PUBLISH_MAX_ATTEMPTS", 5),
                            base_seconds=getattr(
                                m, "APPROVED_PUBLISH_RETRY_BASE_SECONDS", 30
                            ),
                            cap_seconds=getattr(
                                m, "APPROVED_PUBLISH_RETRY_CAP_SECONDS", 3600
                            ),
                        )
                    except Exception:
                        logger.exception(
                            "Could not record publish failure for listing #%s",
                            listing_id,
                        )
                        continue
                    if result["quarantined"]:
                        logger.error(
                            "Approved listing #%s quarantined after %d publish "
                            "attempts: %s",
                            listing_id, result["attempts"], exc,
                        )
                        await db.run_async(
                            db.record_audit, "publish_quarantined", listing_id,
                            detail=str(exc)[:500],
                        )
                        if bot_client and m.ADMIN_USER_ID:
                            try:
                                await bot_client.send_message(
                                    m.ADMIN_USER_ID,
                                    f"🧪 Approved listing #{listing_id} was "
                                    f"quarantined after {result['attempts']} "
                                    f"failed publish attempts and will not "
                                    f"block the queue. Last error: "
                                    f"{str(exc)[:300]}",
                                    parse_mode=None,
                                )
                            except Exception:
                                logger.exception(
                                    "Failed to alert admin about quarantined "
                                    "listing #%s", listing_id,
                                )
                    else:
                        logger.warning(
                            "Approved listing #%s publish attempt %d failed; "
                            "retry after %s: %s",
                            listing_id, result["attempts"],
                            result["retry_at"], exc,
                        )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Error in approved listings worker")

        try:
            await m._wait_or_wake(m.get_wake_approved_worker(), stop_event, timeout=1.0)
        except asyncio.CancelledError:
            raise


async def health_check_worker(
    stop_event: asyncio.Event, bot_client: Optional[TelegramClient] = None
) -> None:
    """Periodic health check logging every hour.

    Also carries the once-a-day destination-health DM (DEST-HEALTH), which
    rides along here rather than getting its own task: this loop already owns
    "tell the admin when something is wrong", and the report is throttled
    independently so it fires at most once a day.
    """
    while not stop_event.is_set():
        try:
            stats = await db.run_async(db.get_today_stats)
            m._mark_worker_heartbeat("health_check")
            await db.run_async(
                db.set_setting, "last_heartbeat_at", datetime.now(timezone.utc).isoformat()
            )
            logger.info(
                "Periodic Health Check: Active Suppliers=%s | Today Processed=%s | "
                "Published=%s | Pending=%s | Skipped=%s | Errors=%s%s",
                stats["active_suppliers"],
                stats["total_processed"],
                stats["published"],
                stats["pending"],
                stats["total_skipped"],
                stats["errors"],
                m._runtime_health_suffix(),
            )
            # A worker that has been failing for minutes is the difference
            # between "no listings arrived" and "listings arrived and were
            # thrown away", which the counters above look identical for. Say so
            # explicitly instead of leaving it buried in the suffix.
            for _name, _count, _elapsed in m._stuck_workers():
                logger.error(
                    "STUCK WORKER: %s has failed %dx over %.0f min. Listings are "
                    "not being quarantined, evaluated, or published.",
                    _name,
                    _count,
                    _elapsed / 60,
                )
            # Log the health picture every hour, but only DM the admin when
            # something is actually broken (throttled to once a day).
            try:
                _health_rows = await db.run_async(db.get_destination_health)
                _unhealthy = [r for r in _health_rows if r.get("is_dead") or r.get("is_flapping")]
                if _unhealthy:
                    logger.warning(
                        "Destination health: %d unhealthy of %d configured (%d not "
                        "delivering at all).",
                        len(_unhealthy),
                        len(_health_rows),
                        len([r for r in _health_rows if r.get("is_dead")]),
                    )
            except Exception:
                logger.exception("Could not read destination health for logging")
            await m._report_destination_health(bot_client)
            await m._alert_stuck_workers(bot_client)
            # Forwarder account health: an unauthorized/dead session used
            # to sit in the pool forever, silently eating forwards.
            try:
                import admin_bot as _ab
                import services.forwarders_manager as _fwd_mgr

                _main_id = None
                if _ab.user_client_ref is not None:
                    try:
                        _me = await _ab.user_client_ref.get_me()
                        _main_id = getattr(_me, "id", None)
                    except Exception:
                        _main_id = None
                _seen: set = set()
                for _fc in list(m.forward_clients_pool):
                    _probe = await _fwd_mgr.check_and_record_account_health(
                        _fc, bot_client=bot_client,
                        admin_user_id=m.ADMIN_USER_ID, main_user_id=_main_id,
                        seen_user_ids=_seen,
                    )
                    if _probe["user_id"]:
                        _seen.add(_probe["user_id"])
                    if _probe["status"] in (
                        "unauthorized", "dead", "rejected_main", "duplicate",
                    ):
                        if _fc in m.forward_clients_pool:
                            m.forward_clients_pool.remove(_fc)
                        _ab.remove_forward_client(_fc)
                        try:
                            await _fc.disconnect()
                        except Exception:
                            pass
            except Exception:
                logger.exception("Forwarder account health sweep failed")
        except Exception:
            logger.exception("Error in health check worker")

        try:
            await asyncio.wait_for(stop_event.wait(), timeout=3600)
        except asyncio.TimeoutError:
            pass


async def retention_worker(stop_event: asyncio.Event) -> None:
    """Delete all message data older than m.RETENTION_HOURS, every few minutes.

    First pass runs immediately at startup so a bot that was offline for a
    while does not show stale lists until the first interval elapses."""
    logger.info(
        "Retention enabled: keeping the last %.1fh of messages (sweep every %.0f min).",
        m.RETENTION_HOURS,
        m.RETENTION_SWEEP_MINUTES,
    )
    while not stop_event.is_set():
        try:
            expired_pending = await db.run_async(
                db.expire_stale_pending_listings, m.PENDING_MAX_AGE_HOURS
            )
            if expired_pending > 0:
                logger.info(
                    "Expired %d stale pending listing(s) older than %.1fh",
                    expired_pending,
                    m.PENDING_MAX_AGE_HOURS,
                )
            counts = await db.run_async(db.purge_expired_data, m.RETENTION_HOURS)
            m._mark_worker_heartbeat("retention")
            if any(counts.values()):
                logger.info(
                    "Retention purge (>%.1fh): %s",
                    m.RETENTION_HOURS,
                    ", ".join(f"{k}={v}" for k, v in counts.items() if v),
                )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Error in retention worker")
        try:
            await asyncio.wait_for(
                stop_event.wait(), timeout=m.RETENTION_SWEEP_MINUTES * 60
            )
        except asyncio.TimeoutError:
            pass


async def backup_worker(stop_event: asyncio.Event) -> None:
    """Perform periodic zero-downtime online database backups using sqlite3.Connection.backup."""
    backup_interval = get_float_env("BACKUP_INTERVAL_HOURS", 24)
    backup_retention = get_int_env("BACKUP_RETENTION_DAYS", 7)
    logger.info(
        "Automated backup enabled: snapshot every %.1fh (keeping %d days).",
        backup_interval,
        backup_retention,
    )
    while not stop_event.is_set():
        try:
            backup_path = await db.run_async(
                db.backup_database,
                retention_days=backup_retention,
            )
            m._mark_worker_heartbeat("backup")
            if backup_path:
                logger.info("Automated database backup completed: %s", backup_path)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Error in database backup worker")
        try:
            await asyncio.wait_for(
                stop_event.wait(), timeout=backup_interval * 3600
            )
        except asyncio.TimeoutError:
            pass


# ---------------------------------------------------------------------------
# One-time stale-body rephrase sweep
# ---------------------------------------------------------------------------
async def rephrase_unpublished() -> None:
    """Re-run AI rewriting over unpublished listings whose stored body is still
    the regex fallback (emoji-stripped source), so admin previews show real AI
    rephrasing instead. Already-AI bodies are left untouched to avoid churn.

    Bounded (REPHR-1): the sweep is capped per run and only touches listings
    older than REPHRASE_SWEEP_MIN_AGE_SECONDS, so startup recovery stays fast,
    burns a bounded amount of AI quota, and never races a listing the live
    pipeline or the approval worker is still working on. Identical content
    re-uses the fingerprint-keyed ai_cache. Re-running the sweep later covers
    the next oldest slice of the queue.
    """
    if not ai_rephraser.is_available():
        logger.info("AI not available; skipping stale rephrase sweep.")
        return
    listings = db.get_unpublished_listings(
        limit=m.REPHRASE_SWEEP_LIMIT,
        min_age_seconds=m.REPHRASE_SWEEP_MIN_AGE_SECONDS,
    )
    refreshed = 0
    for listing in listings:
        listing_id = listing["id"]
        clean = (listing.get("clean_text") or "").strip()
        raw = listing.get("raw_text") or ""
        if clean and clean != parser.strip_all_emoji(raw):
            continue
        analysis = await ai_rephraser.analyze_message(raw)
        if not analysis:
            logger.warning(
                "Rephrase sweep: AI returned nothing for listing #%s",
                listing_id,
            )
            continue
        content_lines = analysis.get("content") or []
        if not content_lines:
            continue
        ai_clean_text = "\n".join(content_lines)
        await db.run_async(
            db.update_listing_fields,
            listing_id,
            platform_name=analysis.get("platform"),
            intent=analysis.get("intent"),
        )
        await db.run_async(db.update_listing_content, listing_id, clean_text=ai_clean_text)
        refreshed += 1
        logger.info(
            "Rephrase sweep: listing #%s body refreshed via AI (platform=%s)",
            listing_id,
            analysis.get("platform"),
        )
        await asyncio.sleep(0.05)
    logger.info(
        "Rephrase sweep finished: %s unpublished listing(s) refreshed (%d considered).",
        refreshed,
        len(listings),
    )


async def _is_trusted_group_adder(event, self_id: int) -> Tuple[bool, Optional[int]]:
    """Verify whether a `user_added` ChatAction was initiated by a trusted account.

    Returns (is_trusted, adder_id). Self-joins (`event.user_joined`) bypass this check.
    For `event.user_added`, only `self_id`, `ADMIN_USER_ID`, `user_client`, or another
    connected forwarder account in `forward_clients_pool` is trusted to trigger
    auto-registration and multi-account cascading joins (S1).
    """
    adder_id: Optional[int] = None
    added_by = getattr(event, "added_by", None)
    if added_by is not None:
        adder_id = getattr(added_by, "id", None)
    if adder_id is None:
        action_msg = getattr(event, "action_message", None)
        if action_msg is not None:
            adder_id = getattr(action_msg, "sender_id", None)
            if adder_id is None:
                from_id = getattr(action_msg, "from_id", None)
                adder_id = getattr(from_id, "user_id", None)
    if adder_id is None:
        return False, None

    trusted_ids = {int(self_id)}
    if m.ADMIN_USER_ID:
        trusted_ids.add(int(m.ADMIN_USER_ID))
    if int(adder_id) in trusted_ids:
        return True, int(adder_id)

    candidates = list(m.forward_clients_pool)
    user_cl = getattr(admin_bot, "user_client_ref", None)
    if user_cl is not None and user_cl not in candidates:
        candidates.append(user_cl)
    for cl in candidates:
        if cl and (not hasattr(cl, "is_connected") or cl.is_connected()):
            try:
                cl_me = await cl.get_me()
                cl_id = getattr(cl_me, "id", None)
                if cl_id is not None and int(cl_id) == int(adder_id):
                    return True, int(adder_id)
            except Exception:
                pass
    return False, int(adder_id)


def attach_forward_client_listeners(
    forward_client: TelegramClient, bot_client: Optional[TelegramClient] = None
) -> None:
    """Listen for when any forward account joins or is added to groups in real time."""
    @forward_client.on(events.ChatAction)
    async def on_forward_chat_action(event):
        try:
            if event.user_joined or event.user_added:
                me = await forward_client.get_me()
                users = getattr(event, "users", None) or []
                user_ids = [getattr(u, "id", None) for u in users] if users else []
                if event.user_id == me.id or me.id in user_ids:
                    if event.user_added and not event.user_joined:
                        trusted, adder_id = await _is_trusted_group_adder(event, me.id)
                        if not trusted:
                            logger.warning(
                                "Ignoring untrusted third-party group add (added_by=%s) on forward client; "
                                "skipping destination auto-registration and pool cascade.",
                                adder_id,
                            )
                            return
                    chat = await event.get_chat()
                    await m.handle_joined_destination_group(forward_client, chat, bot_client)
        except Exception:
            logger.exception("Error handling chat action on forward client")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
async def _prewarm_dialogs_cache(client: TelegramClient, limit: int, label: str) -> None:
    """Pre-warm dialogs/entities cache in the background without blocking startup.

    Paginated over ALL dialogs: the old fixed limit left accounts in
    >200 groups without access_hashes for the rest."""
    try:
        import services.forwarders_manager as fwd_mgr

        await fwd_mgr.all_dialogs(client)
        logger.debug("Warmed up %s dialogs cache.", label)
    except Exception:
        logger.debug("Could not pre-warm %s dialogs cache.", label)
