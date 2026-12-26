"""Supplier resolution, joined-group handling, message ingestion and backfill."""

import asyncio
import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from telethon import TelegramClient

import storage.db as db
import pipeline.parser as parser
import pipeline.photos as photos
import core.texts as texts

import main as m
from core.runtime import is_group_chat

logger = logging.getLogger("monitor")

def zero_resolved_suppliers_alert_text(active_total: int, resolved_ok: int) -> Optional[str]:
    """Return a loud admin alert when suppliers exist but NONE resolved.

    A bot that has configured suppliers yet zero resolvable channel ids is
    technically running while monitoring NOTHING — a silent failure distinct from
    a crash. active_total is the number of active supplier rows, resolved_ok the
    number that actually carry a channel_id. Fires only when something IS
    configured but nothing resolved (0 configured is a valid calm state).
    """
    if active_total > 0 and resolved_ok == 0:
        return texts.ZERO_RESOLVED_ALERT.format(active_total=active_total)
    return None


async def _warn_if_zero_suppliers_resolved(
    bot_client: Optional[TelegramClient],
    active_total: int,
    resolved_ok: int,
) -> Optional[str]:
    """Startup watchdog: log clearly and DM the admin when nothing resolved."""
    alert_text = zero_resolved_suppliers_alert_text(active_total, resolved_ok)
    if not alert_text:
        return None
    logger.error("%s", alert_text)
    if bot_client and m.ADMIN_USER_ID:
        try:
            await bot_client.send_message(m.ADMIN_USER_ID, alert_text)
        except Exception:
            logger.exception("Could not DM admin about 0-resolved suppliers")
    return alert_text


async def resolve_supplier_entities(
    client: TelegramClient, only_unresolved: bool = False
) -> List[Dict[str, Any]]:
    """
    Resolve supplier identities so events match on chat_id even when a
    channel has no username.

    - Username-based suppliers are resolved to numeric channel ids.
    - Numeric-id suppliers are validated against the live chat and get a friendly
      display_name (username preferred, else channel/group title). A failed lookup
      is logged LOUDLY so stale IDs (deleted channel / you left the group) are
      discovered instead of monitoring silently doing nothing.
    - When a row that was stored without a channel_id finally resolves to one
      already owned by a different row, the two are MERGED into that owner instead
      of racing the UNIQUE(channel_id) constraint and creating a duplicate.

    Returns the freshly-resolved rows (with their final channel_id).
    """
    if only_unresolved:
        rows = db.get_unresolved_suppliers(active_only=True)
    else:
        rows = db.list_suppliers(active_only=True)
    resolved: List[Dict[str, Any]] = []
    for supplier in rows:
        channel_id = supplier.get("channel_id")
        username = supplier.get("channel_username")
        reference = channel_id if channel_id is not None else username
        if reference is None:
            continue
        try:
            entity = await client.get_entity(reference)
        except asyncio.CancelledError:
            raise
        except Exception:
            if channel_id is not None:
                logger.warning(
                    "Configured source ID %s did NOT resolve: the channel/group may "
                    "have been deleted, or your account left it. Verify/remove it in "
                    ".env SOURCE_CHANNELS or the admin Sources menu.",
                    channel_id,
                )
            else:
                logger.debug(
                    "Could not resolve supplier entity @%s yet (channel may be private). "
                    "Only events matched by chat_id will be processed.",
                    username,
                )
            continue

        entity_id = db.normalize_channel_id(entity)
        if entity_id is None:
            continue

        display = getattr(entity, "username", None) or getattr(entity, "title", None)
        if display:
            await db.run_async(
                db.set_supplier_display_name,
                channel_id if channel_id is not None else username,
                display,
            )

        real_owner = db.get_supplier_by_chat(chat_id=entity_id, username=None)
        if real_owner is not None and real_owner["id"] != supplier["id"]:
            await db.run_async(db.merge_supplier_rows, real_owner["id"], supplier["id"])
            resolved.append({**real_owner, "channel_id": entity_id})
            logger.info(
                "Supplier %s resolved into existing row id %s (%s)",
                m._supplier_label({**supplier, "display_name": None}),
                real_owner["id"],
                display,
            )
            continue

        if channel_id is None:
            await db.run_async(db.set_supplier_channel_id, username, entity_id)
            channel_id = entity_id
        elif channel_id != entity_id:
            await db.run_async(
                db.set_supplier_channel_id, username or str(channel_id), entity_id
            )
            channel_id = entity_id

        resolved.append({**supplier, "channel_id": channel_id})
        logger.info(
            "Resolved source %s -> %s (id %s)",
            m._supplier_label({**supplier, "display_name": None}),
            display or "?",
            entity_id,
        )
    return resolved


_supplier_cache_by_chat_id: Dict[int, Optional[dict]] = {}
_supplier_cache_by_username: Dict[str, Optional[dict]] = {}
_supplier_neg_cache: Dict[int, float] = {}


def invalidate_supplier_cache() -> None:
    """Clear in-memory supplier cache so newly added/updated suppliers are resolved."""
    _supplier_cache_by_chat_id.clear()
    _supplier_cache_by_username.clear()
    _supplier_neg_cache.clear()


async def resolve_supplier_for_event(event) -> Optional[dict]:
    """Find the active supplier matching this message event.

    Optimized for zero-overhead ingest:
    1. Checks in-memory fast cache first (<0.01ms).
    2. Uses event.chat_id to query DB without touching event.chat (avoids Telethon RPC).
    3. Falls back to username lookup only if chat_id didn't match.
    """
    chat_id = event.chat_id
    now = time.monotonic()
    if chat_id is not None:
        cached = _supplier_cache_by_chat_id.get(chat_id)
        if cached is not None and cached.get("active"):
            return cached
        if chat_id in _supplier_neg_cache and (now - _supplier_neg_cache[chat_id] < 5.0):
            return None

    # Step 1: Query by numeric chat_id first (no Telethon RPC)
    supplier = None
    if chat_id is not None:
        supplier = db.get_supplier_by_chat(chat_id=chat_id)
        if not supplier:
            norm = db.normalize_channel_id(chat_id)
            if norm is not None and norm != chat_id:
                supplier = db.get_supplier_by_chat(chat_id=norm)

    # Step 2: If not found, access chat username
    if not supplier:
        chat_username = None
        try:
            chat = getattr(event, "chat", None)
            chat_username = getattr(chat, "username", None)
        except Exception:
            chat_username = None
        if not chat_username and hasattr(event, "get_chat"):
            try:
                c = await event.get_chat()
                chat_username = getattr(c, "username", None)
            except Exception:
                chat_username = None
        if chat_username:
            supplier = db.get_supplier_by_chat(username=chat_username)

    # If supplier was stored without channel_id, update it now
    if supplier and supplier.get("channel_id") is None and chat_id is not None:
        await db.run_async(
            db.set_supplier_channel_id, supplier["channel_username"], chat_id
        )
        supplier["channel_id"] = chat_id

    if supplier and supplier.get("active"):
        if chat_id is not None:
            _supplier_cache_by_chat_id[chat_id] = supplier
            _supplier_neg_cache.pop(chat_id, None)
        if supplier.get("channel_username"):
            _supplier_cache_by_username[supplier["channel_username"].lower()] = supplier
        return supplier

    if chat_id is not None:
        _supplier_neg_cache[chat_id] = now
    return None

async def handle_joined_destination_group(
    primary_client: TelegramClient,
    chat: Any,
    bot_client: Optional[TelegramClient] = None,
    *,
    force: bool = False,
) -> bool:
    """When any forward account joins a group:
    1. Try joining the group from all other connected forward accounts in the pool.
    2. Check write permissions across all pool accounts.
    3. If writable from AT LEAST ONE account, register as an active destination.
    4. If no account can write, leave the group.
    """
    if not is_group_chat(chat):
        return False
    if not force and not db.auto_discover_enabled():
        return False

    # The main account is never a destination-sync subject: this flow
    # registers destinations and LEAVES unwritable groups.
    import admin_bot as _ab
    import services.forwarders_manager as _fwd_mgr

    if primary_client is _ab.user_client_ref or (
        _fwd_mgr.session_name_of(primary_client) == _fwd_mgr.MAIN_SESSION_NAME
    ):
        logger.warning("Refusing destination sync on the main account")
        return False

    chat_id = db.normalize_channel_id(chat)
    if not chat_id:
        return False

    if chat_id in m._in_flight_group_joins:
        return False
    m._in_flight_group_joins.add(chat_id)

    try:
        username = getattr(chat, "username", None)
        store_ref = f"@{username.lower()}" if username else str(chat_id)
        title = (getattr(chat, "title", None) or username or f"chat {chat_id}")[:100]

        # Never auto-register a monitored source (checked before any
        # cascade join, so other accounts are not pulled into it).
        if await db.run_async(db.get_supplier_by_chat, chat_id=chat_id) or (
            username
            and await db.run_async(db.get_supplier_by_chat, username=username)
        ):
            return False
        existing = await db.run_async(
            db.find_destination, store_ref,
            peer_id=chat_id, username=username,
        )
        if existing is not None:
            # Same group under either identity form: refresh the pinned
            # identity instead of registering a duplicate (F2/F19).
            await db.run_async(
                db.update_destination_identity, existing["id"],
                peer_id=chat_id, username=username, title=title,
            )
            return False
        pool = [
            c for c in m.forward_clients_pool
            if c and c is not _ab.user_client_ref
            and (not hasattr(c, "is_connected") or c.is_connected())
        ]
        if primary_client not in pool:
            pool.append(primary_client)

        other_clients = [c for c in pool if c != primary_client]

        # 1. Cascade-join the other forwarders through the classified
        # engine (per-account lock, verified membership, restriction
        # stops) — sequentially, never a parallel burst. The primary
        # forwarder (already a member) assists private groups by
        # exporting an invite; the main account is not involved.
        if other_clients:
            invite_link = None
            if not username:
                try:
                    from telethon.tl.functions.messages import ExportChatInviteRequest
                    inv = await primary_client(ExportChatInviteRequest(chat))
                    invite_link = getattr(inv, "link", None)
                except Exception as exc:
                    kind, _seconds = _fwd_mgr.classify_join_error(exc)
                    if kind in _fwd_mgr.STOP_KINDS:
                        logger.warning(
                            "Invite export stopped for %s: %s", title, exc
                        )
            dest_row = {
                "id": None, "chat_id": store_ref, "title": title,
                "invite_link": invite_link, "peer_id": chat_id,
            }
            for cl in other_clients:
                res = await _fwd_mgr.auto_join_destinations_for_client(
                    cl, destinations=[dest_row], delay_seconds=0,
                )
                if res["joined"] or res["already_member"]:
                    logger.info(
                        "Forward account %s in %s (%s)",
                        res.get("account_label"), title, store_ref,
                    )
                else:
                    logger.warning(
                        "Forward account %s could not join %s: %s",
                        res.get("account_label"), title,
                        res.get("stopped_reason") or res.get("details"),
                    )

        # 2. Check if writable from at least one account
        writable_accounts = []
        unwritable_accounts = []
        for cl in pool:
            try:
                can_write, reason = await m.check_can_write_to_destination(cl, chat)
                if can_write:
                    writable_accounts.append(cl)
                else:
                    unwritable_accounts.append((cl, reason))
            except Exception as chk_err:
                unwritable_accounts.append((cl, str(chk_err)))

        # 3. Decision: Writable from AT LEAST ONE account
        if writable_accounts:
            try:
                await db.run_async(
                    db.add_destination, store_ref, title, True,
                    peer_id=chat_id, username=username,
                )
            except ValueError as exc:
                # Main/source channel: never a destination (F18). Do not
                # leave it — accounts may legitimately belong there.
                logger.warning(
                    "Not registering %s as destination: %s", title, exc
                )
                return False
            logger.info(
                "Auto-registered new destination %s (%s): %d/%d forward account(s) can write",
                title, store_ref, len(writable_accounts), len(pool),
            )
            # Accounts that cannot write leave the group to save dialog quota
            for cl, _ in unwritable_accounts:
                try:
                    await m.leave_destination_chat(cl, chat)
                except Exception:
                    pass

            if bot_client and m.ADMIN_USER_ID:
                try:
                    w_cnt = len(writable_accounts)
                    tot_cnt = len(pool)
                    if w_cnt == tot_cnt or tot_cnt <= 1:
                        msg = texts.DEST_AUTO_DETECTED.format(title=title, ref=store_ref)
                    else:
                        msg = (
                            f"{texts.DEST_AUTO_DETECTED.format(title=title, ref=store_ref)}\n"
                            f"_(Writable by {w_cnt}/{tot_cnt} forwarder accounts)_"
                        )
                    await bot_client.send_message(m.ADMIN_USER_ID, msg, parse_mode="markdown")
                except Exception:
                    pass
            return True
        else:
            # None of the accounts can write -> leave from all
            logger.warning(
                "Joined group %s (%s) but no forward account has write permission; leaving group",
                title, store_ref,
            )
            for cl in pool:
                try:
                    await m.leave_destination_chat(cl, chat)
                except Exception:
                    pass

            if bot_client and m.ADMIN_USER_ID:
                try:
                    first_reason = unwritable_accounts[0][1] if unwritable_accounts else "write forbidden"
                    await bot_client.send_message(
                        m.ADMIN_USER_ID,
                        texts.DEST_CANNOT_WRITE.format(title=title, ref=store_ref, reason=first_reason),
                        parse_mode="markdown",
                    )
                except Exception:
                    pass
            return False
    finally:
        m._in_flight_group_joins.discard(chat_id)


async def sync_destinations_from_forward_client(
    forward_client: TelegramClient, bot_client: Optional[TelegramClient] = None,
    *, respect_toggle: bool = False,
) -> int:
    """Auto-sync groups/supergroups the forward account has joined into destinations.

    Ensures that when the second account joins groups, they are automatically
    registered as active destinations so publications are forwarded to them.
    """
    if respect_toggle and not db.auto_discover_enabled():
        return 0
    newly_added = 0
    import admin_bot as _ab
    import services.forwarders_manager as _fwd_mgr

    if forward_client is _ab.user_client_ref or (
        _fwd_mgr.session_name_of(forward_client) == _fwd_mgr.MAIN_SESSION_NAME
    ):
        logger.warning("Refusing /syncdestinations on the main account")
        return 0
    try:
        # All dialogs, paginated — accounts in >200 groups were truncated.
        dialogs = await _fwd_mgr.all_dialogs(forward_client)
        existing_rows = await db.run_async(db.list_destinations)
        existing = {}
        for d in existing_rows:
            existing[str(d["chat_id"])] = d
            if d.get("peer_id") is not None:
                existing[str(d["peer_id"])] = d
            if d.get("username"):
                existing[f"@{d['username']}"] = d

        for d in dialogs:
            entity = getattr(d, "entity", None)
            # Destinations must ONLY be groups, NEVER broadcast channels
            if not is_group_chat(entity):
                continue
            chat_id = db.normalize_channel_id(entity)
            if not chat_id:
                continue
            username = getattr(entity, "username", None)
            store_ref = f"@{username.lower()}" if username else str(chat_id)

            if store_ref in existing or str(chat_id) in existing:
                continue

            added = await handle_joined_destination_group(
                forward_client, entity, bot_client,
                force=not respect_toggle,
            )
            if added:
                existing[store_ref] = {"chat_id": store_ref}
                existing[str(chat_id)] = {"chat_id": str(chat_id)}
                newly_added += 1

        if newly_added and bot_client and m.ADMIN_USER_ID:
            try:
                await bot_client.send_message(
                    m.ADMIN_USER_ID,
                    texts.SYNC_AUTO.format(n=newly_added),
                )
            except Exception:
                pass
    except Exception:
        logger.exception("Error syncing destinations from forward client dialogs")
    return newly_added


async def forwarding_worker(
    client: TelegramClient,
    stop_event: asyncio.Event,
    interval: float = None,
    forward_client: Optional[TelegramClient] = None,
    bot_client: Optional[TelegramClient] = None,
) -> None:
    """Background loop draining the persistent destination-forward queue.

    Runs independently of the publish path, so a temporarily unavailable
    destination never delays main-channel publishing. Pending rows live in
    SQLite, so a crash between 'published' and 'forwarded' recovers on restart
    by simply draining whatever is still pending.
    """
    interval = m.FORWARD_WORKER_INTERVAL if interval is None else interval
    reconcile_interval = float(
        getattr(m, "FORWARD_RECONCILE_INTERVAL_SECONDS", 60) or 60
    )
    last_reconcile = 0.0
    last_discover = 0.0
    discover_interval = float(
        getattr(m, "DESTINATION_DISCOVER_INTERVAL_SECONDS", 43200) or 43200
    )
    while not stop_event.is_set():
        try:
            # F7/F8/F21 reconciliation sweeper: queue missing fan-out rows
            # for published posts, reset stale forwarding claims, expire
            # stale queued rows, cancel sold rows. Periodic, not just at
            # startup, so a fast restart cannot strand a claimed row.
            now_mono = time.monotonic()
            if now_mono - last_reconcile >= reconcile_interval:
                last_reconcile = now_mono
                try:
                    counts = await db.run_async(
                        db.reconcile_forwardings,
                        max_age_hours=getattr(
                            m, "DESTINATION_PENDING_MAX_AGE_HOURS", 12
                        ),
                        stale_claim_grace_seconds=getattr(
                            m, "FORWARD_STALE_CLAIM_GRACE_SECONDS", 300
                        ),
                    )
                    if any(counts.values()):
                        logger.info("Forwarding reconciliation: %s", counts)
                except Exception:
                    logger.exception("Forwarding reconciliation failed")
            # Periodic auto-discovery (existing sync flow): groups a
            # forwarder joined while no ChatAction fired get registered
            # if at least one forwarder can write there.
            if now_mono - last_discover >= discover_interval:
                last_discover = now_mono
                try:
                    for fc in list(m.forward_clients_pool):
                        if fc and fc is not client and (
                            not hasattr(fc, "is_connected") or fc.is_connected()
                        ):
                            await sync_destinations_from_forward_client(
                                fc, bot_client, respect_toggle=True
                            )
                except Exception:
                    logger.exception("Destination auto-discovery failed")
            await m._drain_forward_queue(client, forward_client, bot_client=bot_client)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Destination forwarding worker crashed (will retry next tick)")
        try:
            await m._wait_or_wake(m.get_wake_forward_worker(), stop_event, timeout=interval)
        except asyncio.CancelledError:
            raise


# ---------------------------------------------------------------------------
# Core pipeline
# ---------------------------------------------------------------------------
# Per-message in-flight locks (CONC-2). Telegram handlers run concurrently and
# the same source message may be delivered twice; this serializes processing
# per (supplier_id, source_msg_id).
#
# Each entry carries a holder count (current holders + waiters). An entry is
# removed from the dict ONLY when the count drops to zero: a waiter that has
# already captured the entry object still runs against the same Lock, and a
# NEW caller can never get a fresh lock while another task is still using the
# key. This bounds memory without introducing a removal race (CONC-3).
class _ProcessingLockEntry:
    __slots__ = ("lock", "holders")

    def __init__(self) -> None:
        self.lock = asyncio.Lock()
        self.holders = 0


_processing_locks: Dict[Tuple[int, int], _ProcessingLockEntry] = {}


def _acquire_processing_lock(supplier_id: int, source_msg_id: int) -> _ProcessingLockEntry:
    key = (supplier_id, source_msg_id)
    entry = _processing_locks.get(key)
    if entry is None:
        entry = _ProcessingLockEntry()
        _processing_locks[key] = entry
    entry.holders += 1
    return entry


def _release_processing_lock(
    supplier_id: int, source_msg_id: int, entry: _ProcessingLockEntry
) -> None:
    """Drop a holder/waiter reference; remove the entry once nobody is left.

    The check-and-pop runs without awaiting, so no other task can interleave:
    by the time the count reaches zero all processing for the key is done.
    """
    key = (supplier_id, source_msg_id)
    entry.holders -= 1
    if entry.holders == 0 and _processing_locks.get(key) is entry:
        del _processing_locks[key]


async def process_supplier_message(
    client: TelegramClient,
    bot_client: Optional[TelegramClient],
    supplier: dict,
    msg,
) -> None:
    """Serialized entry point for one message (event or backfill)."""
    if not msg:
        return
    source_msg_id = getattr(msg, "id", None)
    if source_msg_id is None:
        return
    entry = _acquire_processing_lock(supplier["id"], source_msg_id)
    try:
        async with entry.lock:
            try:
                await _process_supplier_message(client, bot_client, supplier, msg)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # ERR-1: an unexpected pipeline failure must never leave the listing
                # stuck as 'received' with no audit trail and no admin alert.
                try:
                    listing = db.get_listing_by_source(supplier["id"], source_msg_id)
                    if listing:
                        await db.run_async(
                            db.mark_listing_failed,
                            listing["id"],
                            f"pipeline error: {str(exc)[:500]}",
                        )
                        await db.run_async(
                            db.record_audit,
                            "pipeline_error_failed",
                            listing["id"],
                            detail=str(exc)[:500],
                        )
                except Exception:
                    logger.exception(
                        "Could not mark/fail listing for source message %s", source_msg_id
                    )
                logger.exception(
                    "Pipeline error processing source message %s from supplier %s",
                    source_msg_id,
                    m._supplier_label(supplier),
                )
                m._record_failure("process_supplier_message", str(exc))
    finally:
        m._mark_activity()
        _release_processing_lock(supplier["id"], source_msg_id, entry)


async def run_backfill(
    client: TelegramClient,
    bot_client: Optional[TelegramClient] = None,
    limit_per_supplier: int = m.BACKFILL_MAX_PER_SUPPLIER,
) -> Dict[str, int]:
    """Re-ingest supplier messages newer than each supplier's high-water mark.

    Recovery for the INGEST-1 gap (downtime, a dropped handler, a crashed
    worker): missed messages are fetched with ``min_id=<high-water mark>`` and
    run through the exact same entry point as live events. Re-ingestion is
    safe: listings are UNIQUE on (supplier_id, source_message_id), so anything
    already recorded is skipped by the existing dedup, and only messages NEWER
    than the mark are touched, so retention-purged history is never
    re-published (BACKFILL-1).
    """
    summary = {"suppliers": 0, "fetched": 0, "errors": 0}
    suppliers = await db.run_async(db.list_suppliers, True)
    for supplier in suppliers:
        source_ref = supplier.get("channel_id") or supplier.get("channel_username")
        if not source_ref:
            continue
        summary["suppliers"] += 1
        hwm = await db.run_async(db.get_last_source_message_id, supplier["id"])
        try:
            missed = await client.get_messages(
                source_ref, min_id=hwm, limit=limit_per_supplier
            )
        except Exception as exc:
            summary["errors"] += 1
            logger.warning(
                "Backfill: could not fetch history for %s: %s",
                m._supplier_label(supplier),
                exc,
            )
            continue
        if not missed:
            continue
        if not isinstance(missed, list):
            missed = [missed]
        for msg in reversed(missed):  # oldest first, matching live arrival order
            await m.process_supplier_message(client, bot_client, supplier, msg)
            summary["fetched"] += 1
        logger.info(
            "Backfill: %s -> %s message(s) newer than #%s re-ingested",
            m._supplier_label(supplier),
            len(missed),
            hwm,
        )
    return summary


async def _process_supplier_message(
    client: TelegramClient,
    bot_client: Optional[TelegramClient],
    supplier: dict,
    msg,
) -> None:
    """Pipeline for handling one message from a monitored supplier (event or backfill)."""
    if not msg:
        return

    supplier_id = supplier["id"]
    source_msg_id = getattr(msg, "id", None)
    raw_text = msg.text or ""
    has_media = bool(getattr(msg, "media", None))
    # PHOTO-1: capture the photo reference at ingest. The row stores only
    # the Telegram media reference (id/access_hash/file_reference); the
    # photo itself is re-sent by reference on approve, never downloaded.
    photo_ref = photos.extract_photo_ref(msg)
    grouped_id = getattr(msg, "grouped_id", None)

    # Media-only posts (screenshot/image ads with no caption) must never be
    # silently dropped: they are routed to manual review so the admin can see
    # them and type an Edit body if they are a real listing. Purely textless,
    # medialess noise (e.g. random emoji messages) is still dropped.
    if not source_msg_id:
        return
    if not raw_text.strip() and not has_media:
        return
    media_only = has_media and not raw_text.strip()
    if media_only:
        raw_text = m.MEDIA_ONLY_MARKER

    # Idempotency guard: if this source message is already recorded, ignore
    # re-deliveries so nothing is double-processed or double-published.
    existing = db.get_listing_by_source(supplier_id, source_msg_id)
    if existing:
        logger.debug(
            "Source message %s from supplier %s already processed (status=%s); ignoring.",
            source_msg_id,
            m._supplier_label(supplier),
            existing.get("status"),
        )
        return

    # PHOTO-1 albums: every album item is its own message sharing a
    # grouped_id, usually with the caption on ONE item. The first item
    # creates the listing; siblings are absorbed into it (their photo joins
    # photo_refs) instead of becoming separate captionless listings the
    # admin would have to approve one by one. Absorption is idempotent, so
    # re-deliveries/backfill of an absorbed sibling are harmless.
    if photo_ref and grouped_id:
        album = db.get_listing_by_grouped(supplier_id, grouped_id)
        if album is not None:
            await db.run_async(db.append_listing_photo_ref, album["id"], photo_ref)
            # Caption on a later item: the first item created a media-only
            # listing. Adopt the caption so the pending card (and the
            # approved post) carries the real text, not the marker. Only
            # while the listing is still undecided — a published/skipped
            # album is never rewritten under the admin.
            if (
                not media_only
                and (album.get("raw_text") or "").startswith(m.MEDIA_ONLY_MARKER)
                and album.get("status")
                in ("held", "claimed", "pending_review", "pending_approval",
                    "skipped_photo_no_caption")
            ):
                await db.run_async(db.update_listing_raw_text, album["id"], raw_text)
                await db.run_async(
                    db.update_listing_content,
                    album["id"],
                    clean_text=parser.strip_all_emoji(raw_text),
                )
                caption_price, _ = parser.extract_price(raw_text)
                await db.run_async(
                    db.set_listing_fingerprint,
                    album["id"],
                    raw_text,
                    price=caption_price,
                )
                if album.get("status") == "skipped_photo_no_caption":
                    # Caption arrived after the captionless first item was
                    # auto-skipped: resurrect for normal caption evaluation.
                    await db.run_async(
                        db.update_listing_status, album["id"], "held"
                    )
                    m.wake_held_worker()
                logger.info(
                    "Album listing #%s adopted caption from sibling message %s.",
                    album["id"],
                    source_msg_id,
                )
            logger.info(
                "Album photo from message %s absorbed into listing #%s "
                "(grouped_id %s, status=%s).",
                source_msg_id,
                album["id"],
                grouped_id,
                album.get("status"),
            )
            return

    logger.info(
        "Incoming message %s from supplier %s (chat_id: %s)",
        source_msg_id,
        m._supplier_label(supplier),
        getattr(msg.chat, "id", None) if getattr(msg, "chat", None) else None,
    )

    fallback_clean_text = parser.strip_all_emoji(raw_text)

    # Fingerprint is computed and stored with the row itself (CONC-2 race fix):
    # the dedup query reads fingerprints from the DB, so a concurrent identical
    # twin arriving right after this insert must be able to match this row while
    # it is still in-flight (status 'held').
    source_price, _ = parser.extract_price(raw_text)
    # Media-only posts share one marker text; fingerprint per source
    # message so unrelated image posts are not duplicates of each other.
    fingerprint = db.make_listing_fingerprint(
        f"media-only:{supplier_id}:{source_msg_id}" if media_only else raw_text,
        price=source_price,
    )

    # QUARANTINE: In fast mode (QUARANTINE_SECONDS=0, default), hold_until is
    # set to now so the listing is immediately due upon arrival and the held worker
    # is woken instantly (<1ms). If QUARANTINE_SECONDS > 0, the hold buffer is respected.
    if m.QUARANTINE_SECONDS > 0:
        hold_until = (
            datetime.now(timezone.utc) + timedelta(seconds=m.QUARANTINE_SECONDS)
        ).isoformat()
    else:
        hold_until = (
            datetime.now(timezone.utc) - timedelta(milliseconds=10)
        ).isoformat()
    try:
        listing_id = await db.run_async(
            db.insert_listing,
            supplier_id=supplier_id,
            source_message_id=source_msg_id,
            game_name=None,
            rank_tier=None,
            status="held",
            raw_text=raw_text,
            clean_text=fallback_clean_text,
            fingerprint=fingerprint,
            hold_until=hold_until,
            photo_refs=photos.serialize_photo_refs([photo_ref] if photo_ref else []),
            grouped_id=grouped_id if photo_ref else None,
        )
        m.wake_held_worker()
    except Exception as exc:
        # INGEST-1: a failed INSERT leaves no row, so the outer handler's
        # get_listing_by_source() returns None and there is nothing to mark or
        # audit. A 5-hour total outage was invisible for exactly that reason:
        # 26 messages died here and left no trace beyond a traceback. Log the
        # source id explicitly so every dropped message is greppable and can be
        # recovered with a backfill sweep. Re-raised so the outer handler still
        # releases the processing lock and records the failure counter.
        logger.error(
            "INGEST DROPPED MESSAGE: could not store source message %s from "
            "supplier %s (status=held). It will NOT be published; recover it "
            "with a backfill sweep. Cause: %s",
            source_msg_id,
            m._supplier_label(supplier),
            exc,
        )
        raise
    if m.QUARANTINE_SECONDS > 0:
        logger.info(
            "Listing #%s held for dedup quarantine until %s (%ds).",
            listing_id,
            hold_until,
            m.QUARANTINE_SECONDS,
        )
    else:
        logger.info(
            "Listing #%s held (fast mode, 0s delay); waking held worker immediately.",
            listing_id,
        )
    return
