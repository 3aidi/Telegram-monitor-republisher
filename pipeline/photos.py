"""Photo references for listings: capture, storage form, and sending.

Storage design (PHOTO-1): a listing row carries ``photo_refs`` — a JSON list
of Telegram media references ``{kind, id, access_hash, file_reference,
source_message_id}`` — plus ``grouped_id`` for albums. No image bytes are
downloaded to disk:

* The publishing client is the same user account that monitors the supplier
  chats, so it can re-send the photo by ``InputPhoto``/``InputDocument``
  reference (id + access_hash + file_reference) with no download/upload.
* ``file_reference`` values expire. When Telegram rejects one as expired,
  the reference is refreshed by re-fetching the source message (the stored
  ``source_message_id`` + supplier peer), and only if that also fails are
  the bytes downloaded and re-uploaded. A deleted source post therefore
  still publishes from the stored reference while it remains valid.
* The admin bot is a DIFFERENT account that may never have seen the photo
  (and may not be a member of the supplier chat), so a stored reference is
  not reliable for the Pending card. The card instead downloads the bytes
  through the user client (which is a member) and the bot sends those bytes.
  Bytes live only in memory for that one send.

Albums: Telegram delivers each album item as its own message sharing a
``grouped_id``; ingest absorbs siblings into ONE listing whose photo_refs
holds every item, so the admin reviews (and approves) the album once and it
publishes as one album post.
"""

import asyncio
import base64
import io
import json
import logging
from typing import Any, List, Optional, Tuple

logger = logging.getLogger("monitor")

# Telegram media caption limit for non-premium accounts. Posts longer than
# this cannot ride as a photo caption; they publish as photo(s) + text.
CAPTION_LIMIT = 1024

# Errors that definitively mean "nothing was sent, the media reference is
# bad" — only these may trigger the refresh/download retry inside a send.
# Anything else (timeout, network) is ambiguous: the post may have landed,
# and the caller's destination-confirmation logic owns that decision.
_MEDIA_REF_ERRORS = (
    "FileReferenceExpiredError",
    "FileReferenceInvalidError",
    "MediaInvalidError",
    "PhotoInvalidError",
    "PhotoIdInvalidError",
    "DocumentInvalidError",
)


def _ref_from_media(kind: str, media: Any, source_message_id: Optional[int]) -> Optional[dict]:
    media_id = getattr(media, "id", None)
    access_hash = getattr(media, "access_hash", None)
    if media_id is None or access_hash is None:
        return None
    file_reference = getattr(media, "file_reference", None) or b""
    if isinstance(file_reference, str):
        file_reference = file_reference.encode("utf-8", "surrogateescape")
    return {
        "kind": kind,
        "id": int(media_id),
        "access_hash": int(access_hash),
        "file_reference": base64.b64encode(bytes(file_reference)).decode("ascii"),
        "source_message_id": source_message_id,
    }


def extract_photo_ref(msg: Any) -> Optional[dict]:
    """Photo reference for one supplier message, or None if it has no photo.

    Covers compressed photos (``msg.photo`` / ``MessageMediaPhoto``) and
    image documents (a screenshot sent as a file). Stickers, videos, and
    other media return None — they keep the existing media-only handling.
    """
    if msg is None:
        return None
    source_message_id = getattr(msg, "id", None)
    photo = getattr(msg, "photo", None)
    if photo is not None:
        return _ref_from_media("photo", photo, source_message_id)
    media = getattr(msg, "media", None)
    inner_photo = getattr(media, "photo", None)
    if inner_photo is not None:
        return _ref_from_media("photo", inner_photo, source_message_id)
    document = getattr(msg, "document", None) or getattr(media, "document", None)
    if document is not None:
        mime = (getattr(document, "mime_type", "") or "").lower()
        attrs = getattr(document, "attributes", None) or []
        is_sticker = any(type(a).__name__ == "DocumentAttributeSticker" for a in attrs)
        if mime.startswith("image/") and not is_sticker:
            return _ref_from_media("document", document, source_message_id)
    return None


def serialize_photo_refs(refs: List[dict]) -> Optional[str]:
    return json.dumps(refs) if refs else None


def parse_photo_refs(raw: Any) -> List[dict]:
    """Stored photo_refs (JSON text, or an already-parsed list) -> ref dicts."""
    if not raw:
        return []
    if isinstance(raw, list):
        refs = raw
    else:
        try:
            refs = json.loads(raw)
        except (TypeError, ValueError):
            logger.warning("Unparseable photo_refs value; treating as no photo")
            return []
    if not isinstance(refs, list):
        return []
    return [r for r in refs if isinstance(r, dict) and r.get("id") is not None]


def listing_photo_refs(listing: Optional[dict]) -> List[dict]:
    if not listing:
        return []
    return parse_photo_refs(listing.get("photo_refs"))


def listing_has_photo(listing: Optional[dict]) -> bool:
    return bool(listing_photo_refs(listing))


def input_media(ref: dict):
    """Telethon InputPhoto/InputDocument for a stored reference."""
    from telethon.tl.types import InputDocument, InputPhoto

    try:
        file_reference = base64.b64decode(ref.get("file_reference") or "")
    except (TypeError, ValueError):
        file_reference = b""
    cls = InputDocument if ref.get("kind") == "document" else InputPhoto
    return cls(
        id=int(ref["id"]),
        access_hash=int(ref.get("access_hash") or 0),
        file_reference=file_reference,
    )


def supplier_peer(listing: dict) -> Any:
    """Peer reference for the supplier chat a listing came from (or None)."""
    channel_id = listing.get("supplier_channel_id")
    if channel_id is not None:
        try:
            return int(channel_id)
        except (TypeError, ValueError):
            pass
    username = listing.get("supplier_username") or listing.get("channel_username")
    if username:
        username = str(username).strip()
        if username.lstrip("-").isdigit():
            return int(username)
        return username if username.startswith("@") else f"@{username}"
    return None


async def _fetch_source_message(client, peer, source_message_id):
    if client is None or peer is None or not source_message_id:
        return None
    try:
        msg = await client.get_messages(peer, ids=int(source_message_id))
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.debug(
            "Could not re-fetch source message %s from %r", source_message_id, peer
        )
        return None
    if isinstance(msg, (list, tuple)):
        msg = msg[0] if msg else None
    return msg


async def refresh_photo_refs(client, listing: dict, refs: List[dict]) -> List[dict]:
    """Re-read references from the source messages (fresh file_reference).

    Falls back to the stored ref per item when the source message is gone.
    """
    peer = supplier_peer(listing)
    refreshed = []
    for ref in refs:
        msg = await _fetch_source_message(client, peer, ref.get("source_message_id"))
        fresh = extract_photo_ref(msg) if msg is not None else None
        refreshed.append(fresh or ref)
    return refreshed


def _named_image(data: bytes) -> io.BytesIO:
    """Bytes as a named file object so Telethon sends a PHOTO, not a document.

    Telethon decides photo-vs-document from the file extension; raw bytes
    have none and would land as a file attachment the admin has to tap
    open — defeating the point of showing the image in the card.
    """
    if data.startswith(b"\x89PNG"):
        name = "photo.png"
    elif data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        name = "photo.webp"
    elif data.startswith((b"GIF87a", b"GIF89a")):
        name = "photo.gif"
    else:  # Telegram compressed photos download as JPEG
        name = "photo.jpg"
    buf = io.BytesIO(data)
    buf.name = name
    return buf


async def download_photo_bytes(
    client, listing: dict, refs: List[dict]
) -> List[io.BytesIO]:
    """Download every photo through ``client`` (the user account).

    Source-message download first (always a fresh file_reference), stored
    reference second. Items that fail both are skipped, never fatal: the
    caller decides how to present a partial/failed load. Returned as named
    BytesIO (see _named_image) ready for send_file.
    """
    peer = supplier_peer(listing)
    blobs: List[io.BytesIO] = []
    for ref in refs:
        data = None
        msg = await _fetch_source_message(client, peer, ref.get("source_message_id"))
        if msg is not None:
            try:
                data = await client.download_media(msg, file=bytes)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.debug("Source-message photo download failed", exc_info=True)
        if not data:
            try:
                data = await client.download_media(input_media(ref), file=bytes)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.debug("Stored-reference photo download failed", exc_info=True)
        if data:
            blobs.append(_named_image(bytes(data)))
    return blobs


def _is_media_ref_error(exc: BaseException) -> bool:
    return type(exc).__name__ in _MEDIA_REF_ERRORS


async def _send_files(client, peer, files, caption, entities, buttons=None, parse_mode=None):
    """One send_file call shaped for single photo vs album.

    Albums cannot carry buttons (SendMultiMedia has no reply markup) and
    Telethon wants per-file caption/entity lists; a single photo takes the
    caption, entities, and buttons directly.
    """
    if len(files) == 1:
        return await client.send_file(
            peer,
            files[0],
            caption=caption,
            formatting_entities=entities or None,
            buttons=buttons,
            parse_mode=parse_mode,
        )
    return await client.send_file(
        peer,
        list(files),
        caption=[caption] if caption else None,
        formatting_entities=[entities] if entities else None,
        parse_mode=parse_mode,
    )


def _sent_ids(sent: Any) -> List[int]:
    if isinstance(sent, (list, tuple)):
        return [m.id for m in sent if getattr(m, "id", None) is not None]
    return [sent.id] if getattr(sent, "id", None) is not None else []


async def send_post_with_photos(
    client,
    peer,
    text: str,
    entities: Optional[list],
    listing: Optional[dict],
    on_photo_ids=None,
) -> Tuple[int, List[int]]:
    """Publish one post, with its photo(s) when the listing has any.

    Returns ``(main_message_id, extra_photo_message_ids)``: the main id is
    the message carrying the post text (photo caption, or the text message
    when the text exceeds the caption limit), extras are the remaining
    album/photo message ids so forwarding and SOLD cleanup can include
    every copy. No photo -> a plain send_message, exactly as before.

    Atomicity (F27): ``on_photo_ids(ids)`` (sync or async) is awaited the
    MOMENT photo messages land — for caption overflow that is before the
    text send — so the caller persists the ids incrementally. A crash or
    FloodWait between the photos and the text therefore never loses track
    of them, and a retry whose listing already carries stored overflow ids
    sends only the missing text instead of duplicating the photos.
    """
    refs = listing_photo_refs(listing)
    if not refs:
        sent = await client.send_message(peer, text, formatting_entities=entities)
        return sent.id, []

    async def _record(ids: List[int]) -> None:
        if ids and on_photo_ids is not None:
            outcome = on_photo_ids(list(ids))
            if asyncio.iscoroutine(outcome):
                await outcome

    # Overflow retry: photos from an earlier attempt are already on the
    # channel and recorded on the listing — only the text is missing.
    already_sent: List[int] = []
    if len(text) > CAPTION_LIMIT and listing:
        raw_ids = listing.get("published_photo_message_ids")
        try:
            parsed = json.loads(raw_ids) if isinstance(raw_ids, str) else raw_ids
        except (TypeError, ValueError):
            parsed = None
        if isinstance(parsed, list):
            already_sent = [int(i) for i in parsed if str(i).lstrip("-").isdigit()]
    if already_sent:
        sent_text = await client.send_message(
            peer, text, formatting_entities=entities
        )
        return sent_text.id, already_sent

    async def _attempt(files) -> Tuple[int, List[int]]:
        if len(text) <= CAPTION_LIMIT:
            sent = await _send_files(client, peer, files, text, entities)
            ids = _sent_ids(sent)
            if not ids:
                raise RuntimeError("photo send returned no message id")
            await _record(ids[1:])
            return ids[0], ids[1:]
        # Caption overflow: photo(s) first, then the full text as its own
        # message. Both are forwarded (extras), so destinations still get
        # the photo and the complete post. Ids are recorded BEFORE the text
        # send: that gap is exactly where a crash used to orphan/duplicate.
        sent_photos = await _send_files(client, peer, files, None, None)
        photo_ids = _sent_ids(sent_photos)
        if not photo_ids:
            raise RuntimeError("photo send returned no message id")
        await _record(photo_ids)
        if listing is not None:
            listing["published_photo_message_ids"] = json.dumps(photo_ids)
        sent_text = await client.send_message(
            peer, text, formatting_entities=entities
        )
        return sent_text.id, photo_ids

    try:
        return await _attempt([input_media(r) for r in refs])
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        if not _is_media_ref_error(exc):
            raise
        logger.warning(
            "Stored photo reference rejected (%s); refreshing from source", exc
        )
    # Definitive media-reference failure: nothing was sent. Refresh the
    # references from the source messages and retry once, then fall back to
    # downloading the bytes and re-uploading them.
    fresh_refs = await refresh_photo_refs(client, listing, refs)
    try:
        return await _attempt([input_media(r) for r in fresh_refs])
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        if not _is_media_ref_error(exc):
            raise
        logger.warning("Refreshed photo reference rejected (%s); re-uploading", exc)
    blobs = await download_photo_bytes(client, listing, fresh_refs)
    if not blobs:
        raise RuntimeError("photo could not be loaded from Telegram")
    return await _attempt(blobs)
