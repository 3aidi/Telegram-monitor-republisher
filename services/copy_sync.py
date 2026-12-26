"""Propagate a main-channel edit to forwarded copies (F16).

Forwarded copies are independent messages: editing the main post never
touched them, so a corrected price stayed wrong in every group with no
signal. This module is the one place that syncs them:

* the edited text/entities are persisted on the listing first, and every
  forwarded copy is flagged ``edit_status='stale'`` BEFORE any attempt —
  a crash mid-sync leaves retryable stale copies, never silent drift;
* each copy carrying the post text is edited with the account that sent
  it first (only the author — or a group admin — can edit a message),
  then the rest of the pool;
* copies Telegram will not let us edit (forwarded messages are often
  not editable at all) stay ``stale`` with the error recorded, the admin
  is notified once with a Retry button, and ``editretry:<id>`` re-runs
  exactly the outstanding copies from the persisted text.
"""

import asyncio
import json
import logging
from typing import Any, Callable, Dict, Optional

import storage.db as db

logger = logging.getLogger("monitor")

# Entity fields worth persisting for a later retry. Telethon entities are
# plain TL objects; storing type+offsets+payload rebuilds them exactly.
_ENTITY_FIELDS = ("offset", "length", "url", "document_id", "user_id", "language")


def serialize_entities(entities: Optional[list]) -> Optional[str]:
    if not entities:
        return None
    out = []
    for ent in entities:
        item = {"type": type(ent).__name__}
        for field in _ENTITY_FIELDS:
            value = getattr(ent, field, None)
            if value is not None:
                item[field] = value
        out.append(item)
    return json.dumps(out) if out else None


def deserialize_entities(raw: Optional[str]) -> list:
    if not raw:
        return []
    try:
        items = json.loads(raw)
    except (TypeError, ValueError):
        return []
    from telethon.tl import types as tl_types

    entities = []
    for item in items if isinstance(items, list) else []:
        cls = getattr(tl_types, str(item.get("type") or ""), None)
        if cls is None:
            continue
        kwargs = {k: v for k, v in item.items() if k != "type"}
        try:
            entities.append(cls(**kwargs))
        except Exception:
            logger.debug("Could not rebuild entity %r", item)
    return entities


def _connected(clients) -> list:
    seen, out = set(), []
    for client in clients or []:
        if client is None or id(client) in seen:
            continue
        seen.add(id(client))
        is_connected = getattr(client, "is_connected", None)
        if callable(is_connected) and not is_connected():
            continue
        out.append(client)
    return out


async def propagate_edit_to_copies(
    listing: dict,
    new_text: str,
    entities: Optional[list],
    clients: list,
    identity_of: Optional[Callable[[Any], Optional[str]]] = None,
    bot_client=None,
    admin_user_id: Optional[int] = None,
    notify: bool = True,
) -> Dict[str, Any]:
    """Edit every forwarded copy of ``listing`` to ``new_text`` where possible.

    Returns ``{total, edited, stale, skipped}`` — honest counts: a copy is
    only ``edited`` when an edit call actually succeeded (or Telegram said
    the copy already matches). Album photo siblings carry no post text and
    are ``skipped`` (marked current), never counted as edited.
    """
    listing_id = listing["id"]
    published_msg_id = listing.get("published_message_id")
    await db.run_async(
        db.set_pending_copy_edit,
        listing_id,
        new_text,
        serialize_entities(entities),
    )
    await db.run_async(db.set_forwardings_edit_stale, listing_id)
    fwds = await db.run_async(db.get_forwardings_for_listing, listing_id)
    pool = _connected(clients)
    result = {"total": 0, "edited": 0, "stale": 0, "skipped": 0}

    for row in fwds:
        if row.get("status") != "forwarded":
            continue
        if row.get("published_message_id") != published_msg_id:
            # Album/overflow photo copy: no caption text to sync.
            await db.run_async(
                db.mark_forwarding_edit_result, row["id"], "edited", None
            )
            result["skipped"] += 1
            continue
        result["total"] += 1
        dest_chat = row.get("destination_chat_id")
        dest_msg_id = row.get("destination_message_id")
        if not dest_chat or not dest_msg_id:
            await db.run_async(
                db.mark_forwarding_edit_result,
                row["id"], "stale", "destination copy id unknown",
            )
            result["stale"] += 1
            continue
        # Author account first, then the rest of the pool.
        candidates = list(pool)
        if identity_of is not None and row.get("forwarded_by"):
            author = next(
                (c for c in pool if identity_of(c) == row["forwarded_by"]),
                None,
            )
            if author is not None:
                candidates = [author] + [c for c in pool if c is not author]
        to_peer = db.to_peer_reference(dest_chat)
        edited = False
        last_error: Optional[Exception] = None
        for candidate in candidates:
            if not hasattr(candidate, "edit_message"):
                continue
            try:
                await candidate.edit_message(
                    to_peer, dest_msg_id, new_text,
                    formatting_entities=entities or None,
                )
                edited = True
                break
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if type(exc).__name__ == "MessageNotModifiedError":
                    edited = True
                    break
                last_error = exc
        if edited:
            await db.run_async(
                db.mark_forwarding_edit_result, row["id"], "edited", None
            )
            result["edited"] += 1
        else:
            error = (
                str(last_error)[:500] if last_error
                else "no connected account can edit this copy"
            )
            await db.run_async(
                db.mark_forwarding_edit_result, row["id"], "stale", error
            )
            result["stale"] += 1
            logger.warning(
                "Forwarded copy of listing #%s in %s could not be edited "
                "(stale): %s", listing_id, dest_chat, error,
            )

    if result["stale"] and notify and bot_client is not None and admin_user_id:
        try:
            from telethon import Button

            post_num = listing.get("post_number") or listing_id
            await bot_client.send_message(
                admin_user_id,
                f"⚠️ Post #{post_num} was edited on the main channel, but "
                f"{result['stale']} of {result['total']} forwarded "
                f"cop{'y' if result['total'] == 1 else 'ies'} could not be "
                f"edited and still show the old text.",
                buttons=[[
                    Button.inline(
                        "Retry copy edit", data=f"editretry:{listing_id}"
                    )
                ]],
            )
        except Exception:
            logger.exception(
                "Could not notify admin about stale copies of #%s", listing_id
            )
    return result


async def retry_stale_copy_edits(
    listing: dict,
    clients: list,
    identity_of: Optional[Callable[[Any], Optional[str]]] = None,
    bot_client=None,
    admin_user_id: Optional[int] = None,
) -> Dict[str, Any]:
    """Re-run edit sync from the persisted pending edit text (retry button)."""
    text = listing.get("pending_copy_edit_text")
    if not text:
        return {"total": 0, "edited": 0, "stale": 0, "skipped": 0}
    entities = deserialize_entities(listing.get("pending_copy_edit_entities"))
    return await propagate_edit_to_copies(
        listing, text, entities, clients,
        identity_of=identity_of, bot_client=bot_client,
        admin_user_id=admin_user_id, notify=False,
    )
