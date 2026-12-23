"""Admin notification cards: approval, review, published, skipped, digest."""

import asyncio
import html as _html
import logging
import re
import time
from typing import List, Optional, Tuple

from telethon import Button, TelegramClient

import admin_bot as ab
import pipeline.photos as photos

logger = logging.getLogger("admin_bot")


def _plain(html_text: str) -> str:
    """Strip HTML tags for the plain-text fallback send (parse_mode=None)."""
    return _html.unescape(re.sub(r"<[^>]+>", "", html_text))

async def _send_listing_card(
    bot_client: TelegramClient,
    admin_id: int,
    listing: dict,
    text: str,
    buttons=None,
    parse_mode: Optional[str] = "html",
) -> None:
    """Send one admin card, with the listing's photo(s) when it has any.

    PHOTO-1: the admin must SEE the image before approving. The bot is a
    different account from the one monitoring suppliers (and may not be in
    the supplier chat), so the stored media reference is not reliable for
    it — bytes are downloaded through the user client and sent by the bot.

    Single photo: the card text rides as the photo caption with its
    buttons, one message. Album (or a card too long for a caption): the
    photos go first, then the card with its buttons — albums cannot carry
    buttons at all. If the photo cannot be loaded, the card still sends,
    with a loud warning to check the source before approving.
    """
    refs = photos.listing_photo_refs(listing)
    if not refs:
        await bot_client.send_message(
            admin_id, text, buttons=buttons, parse_mode=parse_mode
        )
        return

    note = ab.texts.REVIEW_PHOTO_NOTE.format(count=len(refs))
    user_client = ab.user_client_ref
    blobs = []
    if user_client is not None:
        try:
            blobs = await photos.download_photo_bytes(user_client, listing, refs)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception(
                "Could not download photo(s) for listing #%s", listing.get("id")
            )
    if not blobs:
        await bot_client.send_message(
            admin_id,
            f"{text}\n\n{ab.texts.REVIEW_PHOTO_LOAD_FAIL}",
            buttons=buttons,
            parse_mode=parse_mode,
        )
        return

    card_text = f"{text}\n\n{note}"
    if len(blobs) == 1 and len(card_text) <= photos.CAPTION_LIMIT:
        await bot_client.send_file(
            admin_id,
            blobs[0],
            caption=card_text,
            buttons=buttons,
            parse_mode=parse_mode,
        )
        return
    # Album / long card: photos first (short caption), then the card.
    await bot_client.send_file(
        admin_id,
        blobs if len(blobs) > 1 else blobs[0],
        caption=note,
        parse_mode=None,
    )
    await bot_client.send_message(
        admin_id, text, buttons=buttons, parse_mode=parse_mode
    )

async def send_approval_prompt(
    bot_client: TelegramClient,
    admin_id: int,
    listing: dict,
    as_next: bool = False,
    queue_pos: Optional[str] = None,
) -> None:
    """Send a listing to the admin with inline Approve / Skip buttons.

    ``as_next`` marks the card as the automatically-advanced next review in the
    inbox flow (header becomes '📬 Next Review — #id'). ``queue_pos`` — e.g.
    "1/4" or "3 remaining" — is rendered in the header so the admin always sees
    where the current card sits in the inbox."""
    listing_id = listing["id"]
    platform = listing.get("platform_name") or listing.get("game_name") or "Unknown"
    review_reason = listing.get("_review_reason", "")
    ai_preview = (listing.get("clean_text") or "")[:400]
    raw_preview = (listing.get("raw_text") or "")[:400]

    reason_label = ab.texts.REASONS.get(review_reason, ab.texts.REASON_DEFAULT)

    if queue_pos:
        if as_next:
            header = ab.texts.REVIEW_HEADER_NEXT_POS.format(pos=queue_pos, id=listing_id)
        else:
            header = ab.texts.REVIEW_HEADER_POS.format(pos=queue_pos, reason=reason_label, id=listing_id)
    elif as_next:
        header = ab.texts.REVIEW_HEADER_NEXT.format(id=listing_id)
    else:
        header = ab.texts.REVIEW_HEADER.format(reason=reason_label, id=listing_id)
    price_info = ab.texts.REVIEW_PRICE
    age = ab._relative_time(listing.get("created_at"))
    if age:
        price_info += "\n" + ab.texts.REVIEW_AGE.format(age=age)

    platform_display = platform.title() if platform and platform != "Unknown" else ab.texts.REVIEW_PLATFORM_NONE

    content_section = ai_preview if ai_preview else raw_preview

    advisory = ""
    try:
        fuzzy_match = ab.db.check_fuzzy_similarity_warning(
            clean_text=listing.get("clean_text") or listing.get("raw_text") or "",
            platform=listing.get("platform_name"),
            exclude_listing_id=listing_id,
        )
        if fuzzy_match:
            matched_id, score = fuzzy_match[0], fuzzy_match[1]
            advisory = f"\n⚠️ <i>Advisory: {score:.0f}% similarity with #{matched_id}</i>"
    except Exception:
        pass

    text = ab.texts.REVIEW_CARD.format(
        header=ab._esc_html(header),
        source=ab._esc_html(ab._pretty_source(listing.get("supplier_username"), listing.get("supplier_display_name"))),
        platform=ab._esc_html(platform_display),
        price=ab._esc_html(price_info),
        content=ab._esc_html(content_section),
        actions=ab.texts.REVIEW_ACTIONS,
    ) + advisory

    buttons = ab._listing_action_buttons(listing)

    send_buttons = buttons if buttons else None
    try:
        await _send_listing_card(bot_client, admin_id, listing, text, send_buttons)
        logger.info("Sent approval prompt for listing #%s to admin %s", listing_id, admin_id)
    except Exception:
        try:
            await bot_client.send_message(admin_id, _plain(text), buttons=None, parse_mode=None)
            logger.info("Sent approval prompt (plain fallback) for listing #%s to admin %s", listing_id, admin_id)
        except Exception:
            logger.exception("Failed to send approval prompt to admin for listing #%s", listing_id)
    await ab._refresh_home_keyboard(bot_client, admin_id)


async def send_review_notification(
    bot_client: TelegramClient,
    admin_id: int,
    listing: dict,
) -> None:
    """Notification-only card alerting admin that an unclassified message was routed to the manual review queue."""
    listing_id = listing["id"]
    src = ab._esc_html(ab._pretty_source(
        listing.get("supplier_username"), listing.get("supplier_display_name")
    ))
    src_disp = src if src and src != "?" else "Unknown"
    platform = (listing.get("platform_name") or listing.get("game_name") or "—").title()
    review_reason = listing.get("_review_reason") or "unclassified"
    reason_label = ab.texts.REASONS.get(review_reason, review_reason.replace("_", " ").title())

    raw = (listing.get("clean_text") or listing.get("raw_text") or "").strip()
    if raw:
        snippet = " ".join(raw.split())
        if len(snippet) > 200:
            snippet = snippet[:197] + "..."
    else:
        snippet = "(No content)"

    text = (
        f"🔵 <b>Sent to Manual Review</b> · Listing #{listing_id}\n"
        f"<b>Source:</b> {src_disp}\n"
        f"<b>Platform:</b> {ab._esc_html(platform)}\n"
        f"<b>Reason:</b> {ab._esc_html(reason_label)}\n\n"
        f"<blockquote>{ab._esc_html(snippet)}</blockquote>\n"
        f"ℹ️ <i>Could not be automatically classified; placed in your /pending queue.</i>"
    )

    buttons = []
    src_url = ab._source_url({
        "supplier_username": listing.get("supplier_username") or listing.get("channel_username"),
        "supplier_channel_id": listing.get("supplier_channel_id") or listing.get("channel_id"),
        "source_message_id": listing.get("source_message_id") or listing.get("message_id"),
    })
    if src_url:
        buttons.append([Button.url(ab.texts.BTN_VIEW_BUYER, src_url, style="primary")])

    send_buttons = buttons if buttons else None
    try:
        await _send_listing_card(bot_client, admin_id, listing, text, send_buttons)
        logger.info("Sent review notification for listing #%s to admin %s", listing_id, admin_id)
    except Exception:
        try:
            await bot_client.send_message(admin_id, _plain(text), buttons=None, parse_mode=None)
            logger.info("Sent review notification (fallback) for listing #%s to admin %s", listing_id, admin_id)
        except Exception:
            logger.exception("Failed to send review notification for listing #%s", listing_id)
    await ab._refresh_home_keyboard(bot_client, admin_id)


async def send_edit_rejected_alert(
    bot_client: TelegramClient,
    admin_id: int,
    listing: dict,
    old_text: str,
    new_text: str,
    reason: str,
) -> None:
    """Alert admin when an edited source message is rejected by gates."""
    listing_id = listing["id"]
    post_num = listing.get("post_number") or "?"
    text = (
        f"⚠️ <b>Source Edit Rejected</b>\n"
        f"Listing <b>#{listing_id}</b> · Post <b>#{post_num}</b>\n\n"
        f"<b>Old Text</b>\n<blockquote>{ab._esc_html(old_text[:300])}</blockquote>\n"
        f"<b>Edited Source Text</b>\n<blockquote>{ab._esc_html(new_text[:300])}</blockquote>\n"
        f"<b>Reason:</b> {ab._esc_html(reason)}"
    )
    buttons = [
        [
            Button.inline("Apply", data=f"apply_edit:{listing_id}", style="success"),
            Button.inline("🔴 Ignore", data=f"ignore_edit:{listing_id}"),
        ]
    ]
    try:
        await bot_client.send_message(admin_id, text, buttons=buttons, parse_mode="html")
        logger.info("Sent edit rejected alert for listing #%s to admin %s", listing_id, admin_id)
    except Exception:
        logger.exception("Failed to send edit rejected alert for listing #%s", listing_id)


async def send_published_alert(
    bot_client: TelegramClient,
    admin_id: int,
    listing: dict,
) -> None:
    """Executive alert DM to the admin after every auto-published post."""
    listing_id = listing.get("id")
    post_number = listing.get("post_number")
    platform = (listing.get("platform_name") or listing.get("game_name") or "")[:60]
    post_disp = ab.texts.PUBLISHED_POST.format(n=post_number) if post_number is not None else ab.texts.PUBLISHED_LISTING.format(id=listing_id)
    platform_disp = platform.title() if platform else ab.texts.PLATFORM_UNKNOWN
    src = ab._esc_html(ab._pretty_source(listing.get("supplier_username"), listing.get("supplier_display_name")))

    raw = (listing.get("clean_text") or listing.get("raw_text") or "").strip()
    if raw:
        snippet = " ".join(raw.split())
        if len(snippet) > 140:
            snippet = snippet[:137] + "..."
    else:
        snippet = ""
    snippet_part = f"\n\n<blockquote>{ab._esc_html(snippet)}</blockquote>" if snippet else ""

    text = (
        f"🟢 <b>Published — Post {ab._esc_html(post_disp)}</b>\n"
        f"Platform: {ab._esc_html(platform_disp)} | Source: {src or '?'}"
        f"{snippet_part}"
    )

    buttons = ab._channel_view_buttons(listing)

    send_buttons = buttons if buttons else None
    try:
        await bot_client.send_message(admin_id, text, buttons=send_buttons, parse_mode="html")
        logger.info("Sent published alert for listing #%s to admin %s", listing_id, admin_id)
    except Exception:
        try:
            await bot_client.send_message(admin_id, _plain(text), buttons=None, parse_mode=None)
            logger.info("Sent published alert (fallback) for listing #%s to admin %s", listing_id, admin_id)
        except Exception:
            logger.exception("Failed to send published alert to admin for listing #%s", listing_id)



async def _build_preview_text(listing: dict) -> str:
    """Render the exact formatted post for a listing (used by /preview and 👁️ Preview button).

    Uses the stored AI-rewritten body (clean_text) directly — no re-AI call, so the
    button answers instantly and previews always match what will be published.
    """
    content_text = listing.get("clean_text") or listing.get("raw_text") or ""
    content_lines = [ln.strip() for ln in content_text.split("\n") if ln.strip()]
    platform = listing.get("platform_name") or listing.get("game_name")

    preview_text, _ = ab.parser.build_ai_message(
        content_lines=content_lines,
        platform=platform,
        contact_username=ab.CONTACT_USERNAME,
        header_emoji=await ab.db.header_emoji_for_listing(listing["id"]),
        post_number=listing.get("post_number"),
        source_text=listing.get("raw_text"),
    )
    if ab.db.get_setting("user_client_premium") == "0":
        preview_text += "\n\n_(preview uses fallback glyphs)_"
    return preview_text


def _skip_notification(k: dict) -> Tuple[str, List[List[object]]]:
    """One-line notification for a single skipped message.

    Compact by design: just the reason + supplier on one line, with a small
    Re-review button (and a source-link button when the supplier's channel
    resolves to a t.me URL) so it is actionable without being a big card.
    """
    src = ab._esc_md(ab._pretty_source(k.get("channel_username"), k.get("display_name"))) or "?"
    listing_part = f" — Listing #{k['listing_id']}" if k.get("listing_id") else ""
    reason = k.get("reason", "unknown")
    text = (
        f"🔴 Skipped — {reason} — {src}{listing_part}"
    )
    buttons = [[Button.inline(ab.texts.BTN_REREVIEW, data=f"reskip:{k['skip_id']}", style="primary")]]
    src_url = ab._source_url({
        "supplier_username": k.get("channel_username"),
        "supplier_channel_id": None,
        "source_message_id": k.get("message_id"),
    })
    if src_url:
        buttons[0].append(Button.url(ab.texts.BTN_VIEW_BUYER, src_url))
    return text, buttons


# Human labels for the skip reasons the pipeline can report.
_SKIP_REASON_LABELS = {
    "duplicate": "duplicate",
    "chatter": "chatter",
    "no_content": "no_content",
    "not_a_listing": "not_a_listing",
    "admin_skip": "admin_skip",
}

_HUMAN_SKIP_REASONS = {
    "not_a_listing": "Off-Topic / Not an Ad",
    "duplicate": "Duplicate Post",
    "chatter": "Rule Post / Chat Greeting",
    "no_content": "Empty / No Content",
    "payment_proof": "Payment Receipt / Proof",
    "category_blocked": "Restricted Platform Category",
    "admin_skip": "Manual Skip by Admin",
    "self_echo": "Self Echo / Outbound Mirror",
    "low_quality": "Low Quality / Missing Details",
}


async def send_skipped_alert(
    bot_client: TelegramClient,
    admin_id: int,
    listing: dict,
    reason: str,
) -> None:
    """Alert the admin that an inbound message was dropped.

    main.py has called this on every skip since long before the function existed,
    so each call raised AttributeError and was swallowed by the caller's bare
    ``except`` — the admin was never told a duplicate had been dropped. This is
    that missing function.

    Duplicates are GROUPED per burst. When the quarantine collapses five identical
    re-posts it calls this five times; each call looks up the other copies that
    lost to the same winner, and only the FIRST one (the lowest suppressed id)
    speaks. The result names the winner and every id folded into it, so a burst
    arrives as a single "kept #1, dropped #2 #3 #4 #5" card instead of five
    separate notifications — which is what made the review queue look flooded.
    Every other reason alerts individually with an executive card layout.
    """
    if reason in ("admin_skip", "expired"):
        return

    listing_id = listing.get("id")
    winner_id = listing.get("duplicate_of")

    if reason == "duplicate" and winner_id:
        suppressed = [
            sid
            for sid in ab.db.get_duplicate_suppressed_ids(winner_id)
            if sid != listing_id
        ]
        # Only the lowest-id member of the burst speaks for the group, so N twins
        # produce exactly one alert.
        if suppressed and listing_id != min([listing_id] + suppressed):
            return
        dropped = sorted(suppressed + [listing_id])
        dropped_text = " ".join(f"#{i}" for i in dropped if i is not None)
        src = ab._esc_html(ab._pretty_source(
            listing.get("supplier_username"), listing.get("supplier_display_name")
        ))
        text = ab.texts.DUP_BURST.format(
            winner=winner_id,
            source=src,
            count=len(dropped),
            suffix="y" if len(dropped) == 1 else "ies",
            dropped=dropped_text,
        )
        buttons = []
        action_row = []
        if listing_id:
            action_row.append(Button.inline("Manual Review", data=f"reskip_lid:{listing_id}", style="primary"))

        src_url = ab._source_url({
            "supplier_username": listing.get("supplier_username") or listing.get("channel_username"),
            "supplier_channel_id": listing.get("supplier_channel_id") or listing.get("channel_id"),
            "source_message_id": listing.get("source_message_id") or listing.get("message_id"),
        })
        if src_url:
            action_row.append(Button.url(ab.texts.BTN_VIEW_BUYER, src_url))

        if action_row:
            buttons.append(action_row)
    else:
        label = _SKIP_REASON_LABELS.get(reason, reason)
        human_desc = _HUMAN_SKIP_REASONS.get(reason, label.replace("_", " ").title())
        src = ab._esc_html(ab._pretty_source(
            listing.get("supplier_username"), listing.get("supplier_display_name")
        ))
        src_disp = src if src and src != "?" else "Unknown"
        lid_disp = f"#{listing_id}" if listing_id else "N/A"
        platform = (listing.get("platform_name") or listing.get("game_name") or "—").title()

        raw = (listing.get("raw_text") or listing.get("clean_text") or "").strip()
        if raw:
            snippet = " ".join(raw.split())
            if len(snippet) > 200:
                snippet = snippet[:197] + "..."
        else:
            snippet = "(No content)"

        text = (
            f"⏭️ <b>Skipped — {ab._esc_html(label)}</b> · {lid_disp}\n"
            f"<b>Source:</b> {src_disp}\n"
            f"<b>Platform:</b> {ab._esc_html(platform)}\n"
            f"<b>Reason:</b> {ab._esc_html(human_desc)}\n\n"
            f"<blockquote>{ab._esc_html(snippet)}</blockquote>"
        )

        buttons = []
        action_row = []
        if listing_id:
            action_row.append(Button.inline("Manual Review", data=f"reskip_lid:{listing_id}", style="primary"))

        src_url = ab._source_url({
            "supplier_username": listing.get("supplier_username") or listing.get("channel_username"),
            "supplier_channel_id": listing.get("supplier_channel_id") or listing.get("channel_id"),
            "source_message_id": listing.get("source_message_id") or listing.get("message_id"),
        })
        if src_url:
            action_row.append(Button.url(ab.texts.BTN_VIEW_BUYER, src_url))

        if action_row:
            buttons.append(action_row)

    send_buttons = buttons if buttons else None
    try:
        await bot_client.send_message(admin_id, text, buttons=send_buttons, parse_mode="html")
    except Exception:
        try:
            await bot_client.send_message(admin_id, _plain(text), buttons=None, parse_mode=None)
        except Exception:
            logger.exception(
                "Failed to send skip alert for listing #%s (reason %s)",
                listing_id,
                reason,
            )

    # Advance the skip digest marker so the background digest does not duplicate this alert
    try:
        recent = ab.db.get_skipped_listings(limit=1)
        if recent and recent[0].get("skip_id"):
            await ab.db.run_async(ab.db.set_skip_digest_marker, recent[0]["skip_id"])
    except Exception:
        pass


async def skip_digest_worker(bot: TelegramClient) -> None:
    """Per-skip DM cards for skipped messages (SKIP-1): fires at most once per
    10-minute window, only when new un-alerted skips exist since the last marker,
    sending ONE card per newly-skipped message (capped by SKIP_DIGEST_MAX_CARDS)
    so each card carries its own Re-review + source-link buttons."""
    while True:
        try:
            await asyncio.sleep(60)
            if not bot.is_connected():
                continue
            marker = ab.db.get_skip_digest_marker()
            now = time.monotonic()
            if now - ab._skip_digest_last_sent < ab.SKIP_DIGEST_MIN_INTERVAL:
                continue
            recent = await asyncio.to_thread(ab.db.get_skipped_listings, 1000)
            unseen = [k for k in recent if k["skip_id"] > marker]
            if not unseen:
                continue

            max_seen_id = max(k["skip_id"] for k in unseen)

            # Do NOT send notifications for admin_skip, duplicate, or expired
            notify_skips = [
                k for k in unseen
                if k.get("reason") not in ("admin_skip", "duplicate", "expired")
            ]

            for k in notify_skips[:ab.SKIP_DIGEST_MAX_CARDS]:
                text, buttons = _skip_notification(k)
                send_buttons = buttons if buttons else None
                try:
                    await bot.send_message(
                        ab.ADMIN_USER_ID, text, buttons=send_buttons, parse_mode="markdown"
                    )
                except Exception:
                    try:
                        await bot.send_message(
                            ab.ADMIN_USER_ID, text, buttons=None, parse_mode=None
                        )
                    except Exception:
                        logger.exception(
                            "Failed to send skip notification for skip #%s", k["skip_id"]
                        )
                        continue
            await ab.db.run_async(
                ab.db.set_skip_digest_marker,
                max_seen_id,
            )
            ab._skip_digest_last_sent = now
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Error in skip digest worker")


def _listing_with_draft(listing: dict, draft: str) -> dict:
    """Copy of a listing whose content is taken from an admin draft."""
    updated = dict(listing)
    updated["clean_text"] = draft
    return updated


def _edit_prompt(listing: dict, existing_draft: Optional[str]) -> str:
    """Prompt for the ✏️ Edit wizard, seeded with the current content so the
    admin can copy-tweak-resend the body instead of retyping it from scratch.

    The current body comes from the last draft (if any), else the listing's
    clean_text, else its raw_text — rendered in a monospace code block for
    1-tap copying on mobile."""
    content = (existing_draft or "").strip()
    if not content:
        content = (listing.get("clean_text") or "").strip()
    if not content:
        content = (listing.get("raw_text") or "").strip()
    lines = [ln.strip() for ln in content.splitlines() if ln.strip()]
    if not lines:
        body = ab.texts.EDIT_EMPTY
    else:
        raw_clean = "\n".join(lines).replace("```", "'''")
        body = f"📋 **Tap below to copy:**\n```{raw_clean}```"
    return ab.texts.EDIT_PROMPT.format(id=listing["id"], body=body)
