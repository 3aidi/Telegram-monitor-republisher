"""Listing evaluation: auto-publish gates, evaluate, edit/delete handling."""

import asyncio
import hashlib
import logging
from typing import Any, Optional

from telethon.errors import MessageIdInvalidError, MessageNotModifiedError
from telethon import TelegramClient

import admin_bot
import services.ai_rephraser as ai_rephraser
import storage.db as db
import pipeline.filters as filters
import pipeline.parser as parser
import pipeline.photos as photos
from pipeline import rules

import main as m

logger = logging.getLogger("monitor")

def _supplier_label(supplier: dict) -> str:
    """Human-friendly supplier label for logs: display_name when available,
    else the username, else the raw numeric id."""
    display = (supplier.get("display_name") or "").strip()
    username = (supplier.get("channel_username") or "").strip()
    if display:
        if db.is_numeric_identifier(display):
            return f"id {display}"
        return f"@{display}" if not display.startswith("@") else display
    if username:
        if db.is_numeric_identifier(username):
            return f"id {username}"
        return f"@{username}" if not username.startswith("@") else username
    return "?"


async def _skip_photo_listing(bot_client, supplier, listing, status, reason, detail):
    """Photo rule: a photo that is not a publishable listing is skipped
    outright (never pending) — captionless, payment proof, blocked, or
    AI says the caption is not a listing."""
    listing_id = listing["id"]
    await db.run_async(db.update_listing_status, listing_id, status)
    await db.run_async(
        db.log_skip, listing.get("supplier_id"),
        listing.get("source_message_id"), reason,
        listing.get("raw_text") or "",
    )
    await db.run_async(db.record_audit, reason, listing_id, detail=detail[:200])
    logger.info("Listing #%s skipped (%s).", listing_id, reason)
    await m._alert_admin_on_skip(bot_client, supplier, listing_id, reason)


def deterministic_fallback_publish_ok(
    paused: bool,
    risky_keyword: Optional[str],
    has_payment_proof: Optional[str],
    has_clear_signal: bool,
    body_ok: bool,
    raw_text: str = "",
    rendered_body: str = "",
    platform: Optional[str] = None,
    category_blocked: Optional[str] = None,
    has_photo: bool = False,
) -> bool:
    """Gate the deterministic AI-down fallback auto-publish.

    Fallback must NEVER auto-publish by default (FALLBACK_AUTOPUBLISH=0).
    If FALLBACK_AUTOPUBLISH=1, allow auto-publish ONLY when ALL are true:
    - explicit buy-intent keywords matched deterministically
    - no sell-phrase match (WTS, selling, for sale, stock, available, supplier handle)
    - keyword screen clean
    - no payment-proof signal
    - sanitizer clean (body_ok)
    - platform matched from a known allowlist
    - buyer framing clean
    - not paused
    """
    if not m.FALLBACK_AUTOPUBLISH or not m.DETERMINISTIC_FALLBACK:
        return False
    # PHOTO-1: a photo is never auto-published, fallback included — nobody
    # has looked at the image yet.
    if has_photo:
        return False
    if paused or risky_keyword or has_payment_proof or not body_ok or not has_clear_signal or category_blocked:
        return False
    if not filters.detect_buy_intent(raw_text):
        return False
    if filters.detect_sell_intent(raw_text):
        return False
    plat = platform or filters.detect_platform_from_text(raw_text)
    if not plat or plat not in filters.KNOWN_PLATFORMS:
        return False
    if not rules.check_buyer_framing(rendered_body or raw_text):
        return False
    return True


def auto_publish_ok(
    intent: str,
    paused: bool,
    body_ok: bool,
    has_payment_proof: Optional[str],
    rendered_body: Optional[Any] = None,
    risky_keyword: Optional[str] = None,
    category_blocked: Optional[str] = None,
    has_photo: bool = False,
) -> bool:
    """Gate automatic publishing for valid listings (both buy and sell).

    A listing auto-publishes when:
    - Not paused
    - Valid listing intent ('buy' or 'sell')
    - Substantive sanitized body (body_ok)
    - No payment-proof signal
    - No blocked/risky keywords
    - No category blocklist hit
    - For buy intent: satisfies buyer framing if rendered_body given
    - No photo (PHOTO-1): a photo listing always waits for a human to look
      at the image, however clean its caption is
    """
    if has_photo:
        return False
    if paused or not body_ok or has_payment_proof or risky_keyword or category_blocked:
        return False
    if intent == "buy":
        return rendered_body is None or rules.check_buyer_framing(rendered_body)
    if intent == "sell":
        return True
    return False

async def _evaluate_listing(
    client: TelegramClient,
    bot_client: Optional[TelegramClient],
    listing: dict,
) -> None:
    """Decide one quarantined listing: filter, analyze, publish or route to review.

    Split out of the ingest path (QUARANTINE) so the held-listings worker can
    call it long after the Telegram event was received. Everything it needs comes
    from the ``listing`` row plus its joined supplier, because the in-memory
    values from ingest no longer exist by the time the hold expires.

    The dedup check that used to live here is GONE — the worker's atomic claim
    (``db.claim_held_listing``) is now the dedup decision, and it must run
    before this function is called. Re-checking here would reintroduce the
    read-then-write race the claim exists to close.
    """
    listing_id = listing["id"]
    supplier_id = listing.get("supplier_id")
    source_msg_id = listing.get("source_message_id")
    raw_text = listing.get("raw_text") or ""
    fallback_clean_text = listing.get("clean_text") or parser.strip_all_emoji(
        raw_text
    )
    supplier = {
        "id": supplier_id,
        "channel_username": listing.get("supplier_username"),
        "display_name": listing.get("supplier_display_name"),
    }
    media_only = raw_text.startswith(m.MEDIA_ONLY_MARKER)
    # PHOTO-1: any listing carrying a photo is manual-review-only. The
    # caption still runs through the normal analysis below so the pending
    # card and the approved post carry the AI-rewritten body — only the
    # auto-publish decision is taken away.
    has_photo = photos.listing_has_photo(listing)
    m._mark_activity()

    # Photo with NO caption: automatically skipped (Mahmoud's rule) —
    # never pending, never published. An album whose caption arrives on a
    # later item resurrects this row at ingest (see pipeline/ingest.py).
    if has_photo and (media_only or not raw_text.strip()):
        await _skip_photo_listing(
            bot_client, supplier, listing,
            "skipped_photo_no_caption", "photo_no_caption",
            "Photo with no caption auto-skipped",
        )
        return

    # Other media-only posts (no photo ref) have no analyzable text: route
    # straight to admin review (never silently dropped, never auto-published).
    if media_only:
        await db.run_async(db.update_listing_status, listing_id, "pending_review")
        await db.run_async(
            db.record_audit,
            "media_only_review",
            listing_id,
            detail="Media-only post (no caption) routed for manual review",
        )
        logger.info(
            "Listing #%s is a media-only post (no caption); routed to pending_review.",
            listing_id,
        )
        if bot_client and m.ADMIN_USER_ID:
            listing_dict = db.get_listing_by_id(listing_id)
            if listing_dict:
                listing_dict["supplier_username"] = supplier.get("channel_username")
                listing_dict["_review_reason"] = "media_only"
                await admin_bot.send_review_notification(
                    bot_client, m.ADMIN_USER_ID, listing_dict
                )
        return

    # Step 1: content-based dedup is NOT re-checked here. It already happened,
    # atomically, in db.claim_held_listing — a listing only reaches this function
    # after winning that claim, so an older identical twin does not exist. A
    # second check here would be a plain read that races the writes happening
    # around it, which is exactly what the claim replaced.

    # Step 1.5 (optional): cheap chatter pre-filter. Obvious non-listings
    # (rule posts, admin pins, welcome greetings, bot tests) never reach the AI
    # model, saving quota for real ads. Conservative: any listing signal vetoes.
    if m.PRE_FILTER_CHATTER and not has_photo:
        chatter_reason = filters.obvious_non_listing(raw_text)
        if chatter_reason == filters.REASON_CHATTER:
            await db.run_async(db.update_listing_status, listing_id, f"skipped_{chatter_reason}")
            await db.run_async(db.log_skip, supplier_id, listing.get("source_message_id"), chatter_reason, raw_text)
            await db.run_async(db.record_audit, chatter_reason, listing_id, detail=raw_text[:200])
            logger.info(
                "Listing #%s skipped by chatter pre-filter '%s'.",
                listing_id,
                chatter_reason,
            )
            await m._alert_admin_on_skip(bot_client, supplier, listing_id, chatter_reason)
            return

    # Step 1.75: payment-proof / confirmation messages are NEVER auto-published.
    # A "I paid $X / here is the proof" message is not a listing, leaks buyer
    # payment details, and is the #1 misclassification into the buy auto-publish
    # path — so it is caught BEFORE the AI and routed to manual review.
    payment_proof = filters.detect_payment_proof(raw_text)
    if payment_proof and has_photo:
        await _skip_photo_listing(
            bot_client, supplier, listing,
            "skipped_filter", "payment_proof", payment_proof,
        )
        return
    if payment_proof:
        await db.run_async(db.update_listing_status, listing_id, "pending_review")
        await db.run_async(
            db.record_audit,
            "payment_proof_review",
            listing_id,
            detail=payment_proof[:200],
        )
        logger.warning(
            "Listing #%s flagged as payment proof ('%s') — manual review, not published.",
            listing_id,
            payment_proof,
        )
        if bot_client and m.ADMIN_USER_ID:
            listing_dict = db.get_listing_by_id(listing_id)
            if listing_dict:
                listing_dict["supplier_username"] = supplier.get("channel_username")
                listing_dict["_review_reason"] = "payment_proof"
                await admin_bot.send_review_notification(bot_client, m.ADMIN_USER_ID, listing_dict)
        return

    # Step 2: AI analysis + rewriting — ONE call decides everything. Nothing
    # else gates publishing: platform/price are recorded for display only.
    analysis = await ai_rephraser.analyze_message(raw_text)

    if analysis is None:
        # Deterministic fallback (no AI): keep real listings publishing during
        # an AI outage via the regex/emoji-strip path already used for previews.
        # Fallback NEVER auto-publishes unless FALLBACK_AUTOPUBLISH=1 and all checks pass.
        risky_keyword = filters.contains_blocked_keyword(raw_text)
        fb_content_lines = [
            ln.strip()
            for ln in fallback_clean_text.split("\n")
            if ln.strip()
        ] or ["Available"]
        fb_lines, fb_body_ok = parser.prepare_body(fb_content_lines, raw_text)
        fb_platform = filters.detect_platform_from_text(raw_text)
        fb_intent = (
            "buy"
            if filters.detect_buy_intent(raw_text) and not filters.detect_sell_intent(raw_text)
            else (
                "sell"
                if filters.detect_sell_intent(raw_text) and not filters.detect_buy_intent(raw_text)
                else "neutral"
            )
        )
        fb_rendered = "\n".join(fb_lines)

        await db.run_async(
            db.update_listing_fields,
            listing_id,
            intent=fb_intent,
            platform_name=fb_platform,
        )

        if deterministic_fallback_publish_ok(
            paused=await db.run_async(db.is_paused),
            risky_keyword=risky_keyword,
            has_payment_proof=filters.detect_payment_proof(raw_text),
            has_clear_signal=filters.has_clear_listing_signal(raw_text),
            body_ok=fb_body_ok,
            raw_text=raw_text,
            rendered_body=fb_rendered,
            platform=fb_platform,
            category_blocked=filters.check_category_blocked(
                raw_text, fb_platform, m.BLOCKED_PLATFORM_CATEGORIES
            ),
            has_photo=has_photo,
        ):
            content_lines = fb_lines
            post_number = await db.run_async(db.reserve_post_number, listing_id)
            claimed = await db.run_async(
                db.claim_listing_for_publish, listing_id, post_number
            )
            if claimed:
                out_text, entities = parser.build_ai_message(
                    content_lines=content_lines,
                    platform=fb_platform,
                    contact_username=m.CONTACT_USERNAME,
                    header_emoji=await db.header_emoji_for_listing(listing_id),
                    post_number=post_number,
                    source_text=raw_text,
                )
                try:
                    published_msg_id = await m.publish_to_destination(client, out_text, entities, listing=listing)
                    await db.run_async(
                        db.update_listing_status,
                        listing_id=listing_id,
                        status="published",
                        published_message_id=published_msg_id,
                        published_chat_id=m.get_dest_channel(),
                        post_number=post_number,
                    )
                    await db.run_async(
                        db.record_audit,
                        "published_deterministic_fallback",
                        listing_id,
                        detail=f"AI unavailable (msg_id {published_msg_id})",
                    )
                    await m.enqueue_destination_forwardings(listing_id, published_msg_id)
                    logger.info(
                        "Listing #%s published via deterministic fallback (AI down) -> %s (msg_id: %s)",
                        listing_id,
                        m.DEST_CHANNEL,
                        published_msg_id,
                    )
                    await m._alert_admin_on_published(bot_client, supplier, listing_id)
                except m.PublishUnknownError as exc:
                    # F5: may be live already; claim stays for recovery.
                    logger.warning(
                        "Listing #%s deterministic fallback publish "
                        "unverifiable (%s); claim kept for recovery.",
                        listing_id, exc,
                    )
                except m.PublishFloodWaitError as exc:
                    await db.run_async(
                        db.defer_publish_floodwait, listing_id, exc.seconds
                    )
                    logger.warning(
                        "Listing #%s deferred %.0fs for publish FloodWait "
                        "(fallback; attempt budget untouched).",
                        listing_id, exc.seconds,
                    )
                except m.PublishError as exc:
                    await db.run_async(db.mark_listing_failed, listing_id, str(exc))
                    logger.error(
                        "Listing #%s deterministic fallback exhausted publish retries; "
                        "moved to failed queue. Last error: %s",
                        listing_id,
                        exc,
                    )
                except asyncio.CancelledError:
                    raise
                except Exception:
                    await db.run_async(
                        db.mark_listing_failed,
                        listing_id,
                        "unexpected deterministic fallback publish error",
                    )
                    logger.exception(
                        "Failed to publish listing #%s via deterministic fallback",
                        listing_id,
                    )
                return
            else:
                await m._handle_unclaimed_auto_publish(
                    listing_id,
                    supplier_id,
                    source_msg_id,
                    raw_text,
                    "Listing #%s deterministic fallback could not be claimed for publish; skipping.",
                )
                return

        # Fallback could not auto-publish: route to pending_approval with proper category
        review_reason = (
            "photo_review"
            if has_photo
            else (
                "blocked_keyword"
                if risky_keyword
                else ("unknown_platform" if not fb_platform else "manual_review")
            )
        )
        reason_detail = (
            f"blocked-keyword screen: {risky_keyword}"
            if risky_keyword
            else f"manual review: {review_reason}"
        )
        await db.run_async(db.update_listing_status, listing_id, "pending_approval")
        await db.run_async(db.record_audit, review_reason, listing_id, detail=reason_detail)
        logger.info(
            "Listing #%s routed to pending_approval (%s).",
            listing_id,
            reason_detail,
        )
        if bot_client and m.ADMIN_USER_ID:
            listing_dict = db.get_listing_by_id(listing_id)
            if listing_dict:
                listing_dict["supplier_username"] = supplier.get("channel_username")
                listing_dict["_review_reason"] = review_reason
                await admin_bot.send_review_notification(bot_client, m.ADMIN_USER_ID, listing_dict)
        return

    # Blocklist check (AI-detected illicit / hacked / stolen content).
    # A wrong "blocked" would silently destroy a real listing, so flagged
    # messages go to admin review, not the trash.
    risky_keyword = filters.contains_blocked_keyword(raw_text)
    if (analysis.get("blocked") or risky_keyword) and has_photo:
        reason = analysis.get("block_reason") or f"blocked-keyword screen: {risky_keyword}"
        await db.run_async(db.record_blocklist_hit, listing_id, reason[:200])
        await _skip_photo_listing(
            bot_client, supplier, listing,
            "skipped_filter", "photo_blocked", reason,
        )
        return
    if analysis.get("blocked") or risky_keyword:
        reason = analysis.get("block_reason") or f"blocked-keyword screen: {risky_keyword}"
        await db.run_async(db.update_listing_status, listing_id, "pending_review")
        await db.run_async(db.record_blocklist_hit, listing_id, reason[:200])
        await db.run_async(db.record_audit, "ai_blocked_review", listing_id, detail=reason)
        logger.warning(
            "Listing #%s flagged as blocked by AI (%s) — routed to manual review.",
            listing_id,
            reason,
        )
        if bot_client and m.ADMIN_USER_ID:
            listing_dict = db.get_listing_by_id(listing_id)
            if listing_dict:
                listing_dict["supplier_username"] = supplier.get("channel_username")
                listing_dict["_review_reason"] = "ai_blocked_review"
                await admin_bot.send_review_notification(bot_client, m.ADMIN_USER_ID, listing_dict)
        return

    # Not a legitimate listing (spam / admin chatter / nonsense) — skipped,
    # photo or not: the caption decides, per Mahmoud's photo rule.
    if not analysis.get("is_listing"):
        await db.run_async(db.update_listing_status, listing_id, "skipped_filter")
        await db.run_async(db.log_skip, supplier_id, source_msg_id, "not_a_listing", raw_text)
        await db.run_async(db.record_audit, "not_a_listing", listing_id, detail="AI: not a listing")
        logger.info(
            "Listing #%s skipped (AI classified as not a listing).",
            listing_id,
        )
        await m._alert_admin_on_skip(bot_client, supplier, listing_id, "not_a_listing")
        return

    platform_name = analysis.get("platform")
    if not platform_name:
        platform_name = filters.detect_platform_from_text(raw_text)

    intent = analysis.get("intent") or "neutral"
    if intent == "neutral":
        if filters.detect_buy_intent(raw_text) and not filters.detect_sell_intent(raw_text):
            intent = "buy"
        elif filters.detect_sell_intent(raw_text) and not filters.detect_buy_intent(raw_text):
            intent = "sell"

    content_lines = analysis.get("content") or []
    ai_clean_text = "\n".join(content_lines) if content_lines else fallback_clean_text

    # Check category blocklist (Task 11)
    category_blocked = filters.check_category_blocked(raw_text, platform_name, m.BLOCKED_PLATFORM_CATEGORIES)
    if category_blocked and has_photo:
        await _skip_photo_listing(
            bot_client, supplier, listing,
            "skipped_filter", f"category_{category_blocked}",
            f"category '{category_blocked}' blocked",
        )
        return
    if category_blocked:
        await db.run_async(db.update_listing_status, listing_id, "pending_review")
        await db.run_async(
            db.record_audit,
            "category_blocked_review",
            listing_id,
            detail=f"category '{category_blocked}' blocked",
        )
        logger.warning(
            "Listing #%s belongs to blocked category '%s' — routed to pending_review.",
            listing_id,
            category_blocked,
        )
        if bot_client and m.ADMIN_USER_ID:
            listing_dict = db.get_listing_by_id(listing_id)
            if listing_dict:
                listing_dict["supplier_username"] = supplier.get("channel_username")
                listing_dict["_review_reason"] = f"category_{category_blocked}"
                await admin_bot.send_review_notification(bot_client, m.ADMIN_USER_ID, listing_dict)
        return

    # Persist the AI-rewritten body so the worker / admin preview reuse it as-is.
    header_id, header_emoji = await m.resolve_listing_header(listing_id)
    await db.run_async(
        db.update_listing_fields,
        listing_id,
        platform_name=platform_name,
        intent=intent,
        header_id=header_id,
    )
    if ai_clean_text:
        await db.run_async(db.update_listing_content, listing_id, clean_text=ai_clean_text)

    # Sanitize the AI body now and gate auto-publish.
    body_lines, body_ok = parser.prepare_body(content_lines, ai_clean_text or raw_text)
    temp_rendered = "\n".join(body_lines)
    listing_auto_ok = auto_publish_ok(
        intent=intent,
        paused=await db.run_async(db.is_paused),
        body_ok=body_ok,
        has_payment_proof=filters.detect_payment_proof(raw_text),
        rendered_body=temp_rendered,
        risky_keyword=filters.contains_blocked_keyword(raw_text),
        category_blocked=category_blocked,
        has_photo=has_photo,
    )

    if listing_auto_ok:
        post_number = await db.run_async(db.reserve_post_number, listing_id)
        claimed = await db.run_async(
            db.claim_listing_for_publish, listing_id, post_number
        )
        if not claimed:
            await m._handle_unclaimed_auto_publish(
                listing_id,
                supplier_id,
                source_msg_id,
                raw_text,
                "Listing #%s could not be claimed for publish (already claimed or published); skipping.",
            )
            return

        our_text, entities = parser.build_ai_message(
            content_lines=body_lines,
            platform=platform_name,
            contact_username=m.CONTACT_USERNAME,
            header_emoji=header_emoji,
            post_number=post_number,
            source_text=raw_text,
        )

        try:
            published_msg_id = await m.publish_to_destination(client, our_text, entities, listing=listing)
            await db.run_async(
                db.update_listing_status,
                listing_id=listing_id,
                status="published",
                published_message_id=published_msg_id,
                published_chat_id=m.get_dest_channel(),
                post_number=post_number,
            )
            await db.run_async(db.record_audit, "published_auto", listing_id, detail=published_msg_id)
            await m.enqueue_destination_forwardings(listing_id, published_msg_id)
            logger.info(
                "Published listing #%s -> %s (msg_id: %s, post #%s)",
                listing_id,
                m.DEST_CHANNEL,
                published_msg_id,
                post_number,
            )
            await m._alert_admin_on_published(bot_client, supplier, listing_id)
        except m.PublishUnknownError as exc:
            logger.warning(
                "Listing #%s publish unverifiable (%s); claim kept for "
                "recovery, not marked failed.", listing_id, exc,
            )
        except m.PublishFloodWaitError as exc:
            await db.run_async(
                db.defer_publish_floodwait, listing_id, exc.seconds
            )
            logger.warning(
                "Listing #%s deferred %.0fs for publish FloodWait "
                "(auto-publish; attempt budget untouched).",
                listing_id, exc.seconds,
            )
        except m.PublishError as exc:
            await db.run_async(db.mark_listing_failed, listing_id, str(exc))
            logger.error(
                "Listing #%s exhausted publish retries; moved to failed queue. Last error: %s",
                listing_id,
                exc,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            await db.run_async(db.mark_listing_failed, listing_id, "unexpected publish error")
            logger.exception("Failed to publish message for listing #%s", listing_id)
    else:
        # Not auto-publishable (unclassified, neutral, weak body, paused, or risk flagged)
        # -> route to manual approval queue with the exact reason attached.
        gate_reason = None
        if has_photo:
            gate_reason = "photo_review"
            await db.run_async(
                db.record_audit,
                "photo_review",
                listing_id,
                detail="Photo listing routed for manual review",
            )
        elif await db.run_async(db.is_paused):
            gate_reason = "system_paused"
        elif filters.detect_payment_proof(raw_text):
            gate_reason = "payment_proof"
        elif not body_ok:
            gate_reason = "weak_body"
        elif intent not in ("buy", "sell"):
            gate_reason = "unclassified_intent"
        elif filters.contains_blocked_keyword(raw_text):
            gate_reason = f"risky_keyword:{filters.contains_blocked_keyword(raw_text)}"
        elif category_blocked:
            gate_reason = f"category_{category_blocked}"
        else:
            gate_reason = "unclassified"

        await db.run_async(db.update_listing_status, listing_id, "pending_approval")
        logger.info(
            "Listing #%s marked pending_approval (gate=%s). Alerting admin...",
            listing_id,
            gate_reason,
        )

        if bot_client and m.ADMIN_USER_ID:
            listing_dict = db.get_listing_by_id(listing_id)
            if listing_dict:
                listing_dict["supplier_username"] = supplier.get("channel_username")
                listing_dict["_review_reason"] = gate_reason
                await admin_bot.send_review_notification(bot_client, m.ADMIN_USER_ID, listing_dict)


async def process_edited_message(
    client: TelegramClient, event, bot_client: Optional[TelegramClient] = None
) -> None:
    """Handle edited message in a monitored supplier channel."""
    msg = event.message
    if not msg:
        return

    supplier = await m.resolve_supplier_for_event(event)
    if not supplier:
        return

    supplier_id = supplier["id"]
    source_msg_id = msg.id
    raw_text = msg.text or ""

    existing = db.get_listing_by_source(supplier_id, source_msg_id)
    if not existing:
        logger.debug("Edit on unindexed source message %s; ignoring", source_msg_id)
        return

    listing_id = existing["id"]
    status = existing.get("status")

    # PHOTO-1: an edit can add/replace a photo (caption unchanged), so this
    # runs BEFORE the text-hash idempotency return below. Record the
    # reference so re-evaluation gates it to manual review and the pending
    # card can show it. (A published post is not rewritten with a photo
    # here — that stays a text edit, as before.)
    edit_photo_ref = photos.extract_photo_ref(msg)
    photo_added = False
    if edit_photo_ref and status != "published":
        refs = photos.listing_photo_refs(existing)
        if not any(r.get("id") == edit_photo_ref["id"] for r in refs):
            refs.append(edit_photo_ref)
            await db.run_async(
                db.set_listing_photo_refs,
                listing_id,
                photos.serialize_photo_refs(refs),
                getattr(msg, "grouped_id", None),
            )
            existing["photo_refs"] = photos.serialize_photo_refs(refs)
            photo_added = True

    stored_raw = existing.get("raw_text") or ""
    # Idempotent: ignore edit events whose text hash equals stored raw_text
    # hash — unless the edit just added a photo to a pending listing, which
    # must be re-evaluated so it cannot slip through a prior decision.
    if not photo_added and hashlib.sha256(raw_text.encode("utf-8")).hexdigest() == hashlib.sha256(stored_raw.encode("utf-8")).hexdigest():
        logger.debug("Edit event text hash equals stored raw_text hash for msg %s; ignoring", source_msg_id)
        return

    # If the listing is still held: update raw_text, recompute fingerprint, keep original hold_until
    if status == "held":
        await db.run_async(db.update_listing_raw_text, listing_id, raw_text)
        edit_price, _ = parser.extract_price(raw_text)
        await db.run_async(
            db.set_listing_fingerprint,
            listing_id,
            raw_text,
            price=edit_price,
        )
        logger.info("Updated raw_text and fingerprint for held listing #%s; hold_until preserved.", listing_id)
        return

    # If the listing is received, pending_*, or approved (not yet published):
    # update raw_text and re-run the full pipeline. Invalidate the ai_cache entry for old fingerprint.
    if status in ("received", "approved") or (isinstance(status, str) and status.startswith("pending_")):
        await db.run_async(db.update_listing_raw_text, listing_id, raw_text)
        old_fp = existing.get("fingerprint")
        if old_fp:
            await db.run_async(db.delete_ai_cache, old_fp)
        edit_price, _ = parser.extract_price(raw_text)
        await db.run_async(
            db.set_listing_fingerprint,
            listing_id,
            raw_text,
            price=edit_price,
        )
        fresh_listing = db.get_listing_by_id(listing_id)
        if fresh_listing:
            fresh_listing["supplier_username"] = supplier.get("channel_username")
            fresh_listing["supplier_display_name"] = supplier.get("display_name")
            await _evaluate_listing(client, bot_client, fresh_listing)
        return

    # If the listing is already published:
    if status == "published" and existing.get("published_message_id"):
        old_fp = existing.get("fingerprint")
        if old_fp:
            await db.run_async(db.delete_ai_cache, old_fp)

        # Run edited text through filters, AI, and sanitizer into candidate body WITHOUT touching published post
        risky_keyword = filters.contains_blocked_keyword(raw_text)
        has_payment_proof = filters.detect_payment_proof(raw_text)
        cat_blocked = filters.check_category_blocked(raw_text, None, m.BLOCKED_PLATFORM_CATEGORIES)

        analysis = await ai_rephraser.analyze_message(raw_text)

        content_lines = analysis.get("content") or [] if analysis else []
        sanitized_lines, body_ok = parser.prepare_body(content_lines, raw_text)
        rendered_candidate = "\n".join(sanitized_lines)
        is_blocked = bool((analysis and analysis.get("blocked")) or risky_keyword or cat_blocked)
        intent = (analysis.get("intent") if analysis else None) or (existing.get("intent") or "sell")
        is_listing = bool(analysis and analysis.get("is_listing"))
        paused = await db.run_async(db.is_paused)

        auto_ok = auto_publish_ok(
            intent=intent,
            paused=paused,
            body_ok=body_ok,
            has_payment_proof=has_payment_proof,
            rendered_body=rendered_candidate,
            risky_keyword=risky_keyword,
            category_blocked=cat_blocked,
        )

        all_gates_pass = (
            not is_blocked
            and is_listing
            and auto_ok
        )

        if all_gates_pass:
            # Edit the published post
            platform_name = (analysis.get("platform") if analysis else None) or existing.get("platform_name")
            header_emoji = await db.header_emoji_for_listing(existing["id"])
            updated_text, entities = parser.build_ai_message(
                content_lines=sanitized_lines,
                platform=platform_name,
                contact_username=m.CONTACT_USERNAME,
                header_emoji=header_emoji,
                post_number=existing.get("post_number"),
                source_text=raw_text,
            )
            published_msg_id = existing["published_message_id"]
            # F1: edit the channel the post actually went to.
            dest_peer = db.to_peer_reference(
                existing.get("published_chat_id") or m.get_dest_channel()
            )
            try:
                await client.edit_message(
                    dest_peer, published_msg_id, updated_text, formatting_entities=entities
                )
                logger.info("Updated destination post %s for edited source msg %s", published_msg_id, source_msg_id)
            except MessageNotModifiedError:
                logger.info("Destination post %s already up to date for edited source msg %s", published_msg_id, source_msg_id)
            except MessageIdInvalidError as exc:
                logger.warning(
                    "Cannot edit destination post %s (message invalid or deleted): %s",
                    published_msg_id,
                    exc,
                )
                await db.run_async(
                    db.record_audit,
                    "edit_destination_failed",
                    listing_id,
                    detail=f"MessageIdInvalidError msg {published_msg_id}",
                )
                return
            except Exception as exc:
                logger.exception("Failed to edit destination message %s: %s", published_msg_id, exc)
                return

            await db.run_async(db.update_listing_raw_text, listing_id, raw_text)
            await db.run_async(
                db.update_listing_content,
                listing_id=listing_id,
                clean_text=rendered_candidate,
            )
            await db.run_async(
                db.update_listing_fields,
                listing_id=listing_id,
                platform_name=platform_name,
                intent=intent,
            )
            edit_price, _ = parser.extract_price(raw_text)
            await db.run_async(
                db.set_listing_fingerprint,
                listing_id,
                raw_text,
                price=edit_price,
            )
            await db.run_async(
                db.record_audit,
                "edited_destination",
                listing_id,
                detail=f"source {source_msg_id}",
            )
            # F16: the forwarded copies are independent messages — sync
            # them too, or mark them stale + notify with a retry button.
            try:
                import services.copy_sync as copy_sync

                fresh = db.get_listing_by_id(listing_id) or existing
                sync = await copy_sync.propagate_edit_to_copies(
                    fresh,
                    updated_text,
                    entities,
                    [client, *getattr(m, "forward_clients_pool", [])],
                    identity_of=admin_bot.forwarder_identity,
                    bot_client=bot_client,
                    admin_user_id=m.ADMIN_USER_ID,
                )
                if sync["total"]:
                    logger.info(
                        "Edit sync for listing #%s: %d/%d copies edited, "
                        "%d stale.",
                        listing_id, sync["edited"], sync["total"],
                        sync["stale"],
                    )
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception(
                    "Edit propagation to forwarded copies failed for #%s",
                    listing_id,
                )
            return

        # Otherwise leave published post UNCHANGED, set audit_log edit_rejected_review, and send alert card
        rejection_reasons = []
        if is_blocked:
            rejection_reasons.append("blocked content/keyword")
        if has_payment_proof:
            rejection_reasons.append("payment proof")
        if not (is_listing and intent in ("buy", "sell")):
            rejection_reasons.append("intent not valid listing")
        if not body_ok:
            rejection_reasons.append("sanitizer failed / link or handle / platform lost")
        if intent == "buy" and not rules.check_buyer_framing(rendered_candidate):
            rejection_reasons.append("seller framing (WTS/sell)")
        if paused:
            rejection_reasons.append("system paused")
        reason_str = ", ".join(rejection_reasons) or "gate rejected"

        await db.run_async(
            db.record_audit,
            "edit_rejected_review",
            listing_id,
            detail=reason_str,
        )
        await db.run_async(db.set_setting, f"pending_edit:{listing_id}", raw_text)
        logger.warning(
            "Listing #%s source edit rejected by gates (%s). Published post unchanged. Alerting admin.",
            listing_id,
            reason_str,
        )
        if bot_client and m.ADMIN_USER_ID:
            await admin_bot.send_edit_rejected_alert(
                bot_client,
                m.ADMIN_USER_ID,
                existing,
                stored_raw,
                raw_text,
                reason_str,
            )
        return


async def process_deleted_message(event) -> None:
    """Handle deleted message notification from source channels."""
    supplier = await m.resolve_supplier_for_event(event)
    if not supplier:
        return

    for deleted_id in event.deleted_ids:
        existing = db.get_listing_by_source(supplier["id"], deleted_id)
        if existing and existing.get("published_message_id"):
            logger.warning(
                "Source message %s was deleted in %s. Published post %s retained for review.",
                deleted_id,
                _supplier_label(supplier),
                existing.get("published_message_id"),
            )
