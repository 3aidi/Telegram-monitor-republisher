"""Listing callback actions."""

import asyncio
import logging
import re

from telethon import Button
from telethon.errors import MessageIdInvalidError, MessageNotModifiedError

import admin_bot as ab
import pipeline.photos as photos

logger = logging.getLogger("admin_bot")

async def handle(bot, event, data_str):
    # ---- Edit propagation rejected review actions (Task 1) ------------
    if data_str.startswith("apply_edit:"):
        try:
            listing_id = int(data_str.split(":", 1)[1])
        except ValueError:
            await event.answer("Invalid listing ID", alert=True)
            return True
        listing = ab.db.get_listing_by_id(listing_id)
        if not listing or listing.get("status") != "published" or not listing.get("published_message_id"):
            await event.answer("Listing not published or not found", alert=True)
            return True
        pending_raw = ab.db.get_setting(f"pending_edit:{listing_id}") or listing.get("raw_text") or ""
        # Apply must go through the same sanitizer; it only skips the auto-gate
        raw_lines = [ln.strip() for ln in pending_raw.splitlines() if ln.strip()]
        sanitized_lines, body_ok = ab.parser.prepare_body(raw_lines, pending_raw)
        if not sanitized_lines:
            sanitized_lines = [pending_raw[:100]]

        header_emoji = await ab.db.header_emoji_for_listing(listing_id)
        updated_text, entities = ab.parser.build_ai_message(
            content_lines=sanitized_lines,
            platform=listing.get("platform_name"),
            contact_username=ab.CONTACT_USERNAME,
            header_emoji=header_emoji,
            post_number=listing.get("post_number"),
            source_text=pending_raw,
        )
        published_msg_id = listing["published_message_id"]
        # F1: edit the channel the post actually went to.
        dest_peer = ab.db.to_peer_reference(
            listing.get("published_chat_id") or ab.get_dest_channel()
        )
        if not (ab.user_client_ref and ab.user_client_ref.is_connected()):
            # Never claim success / drop the pending edit while the channel
            # post itself cannot be edited.
            await event.answer("User client disconnected — edit kept, try again later", alert=True)
            return True
        try:
            try:
                await ab.user_client_ref.edit_message(
                    dest_peer, published_msg_id, updated_text, formatting_entities=entities
                )
            except MessageNotModifiedError:
                logger.info("Destination message %s already matches desired text", published_msg_id)
            await ab.db.run_async(ab.db.update_listing_raw_text, listing_id, pending_raw)
            await ab.db.run_async(ab.db.update_listing_content, listing_id, clean_text="\n".join(sanitized_lines))
            await ab.db.run_async(ab.db.delete_setting, f"pending_edit:{listing_id}")
            await ab.db.run_async(
                ab.db.record_audit,
                "edit_applied_manual",
                listing_id,
                actor_id=event.sender_id,
                detail=f"msg {published_msg_id}",
            )
            # F16: sync the forwarded copies too (stale + retry if a copy
            # cannot be edited).
            try:
                import services.copy_sync as copy_sync

                fresh = ab.db.get_listing_by_id(listing_id) or listing
                sync = await copy_sync.propagate_edit_to_copies(
                    fresh,
                    updated_text,
                    entities,
                    [ab.user_client_ref, *list(ab.forward_clients_ref)],
                    identity_of=ab.forwarder_identity,
                    bot_client=bot,
                    admin_user_id=ab.ADMIN_USER_ID,
                )
                if sync["stale"]:
                    await event.answer(
                        f"Edit applied; {sync['stale']} forwarded "
                        f"cop{'y' if sync['stale'] == 1 else 'ies'} stale "
                        f"(retry sent).",
                        alert=True,
                    )
                else:
                    await event.answer("Edit applied to channel post!")
            except Exception:
                logger.exception(
                    "Edit propagation failed for listing #%s", listing_id
                )
                await event.answer("Edit applied to channel post!")
            try:
                await event.delete()
            except Exception:
                pass
        except MessageIdInvalidError as exc:
            logger.warning("Failed to apply edit for listing #%s: message %s invalid: %s", listing_id, published_msg_id, exc)
            await event.answer(f"Channel post {published_msg_id} was deleted or invalid", alert=True)
        except Exception as exc:
            logger.exception("Failed to apply edit for listing #%s: %s", listing_id, exc)
            await event.answer(f"Failed to edit message: {exc}", alert=True)
        return True

    if data_str.startswith("ignore_edit:"):
        try:
            listing_id = int(data_str.split(":", 1)[1])
        except ValueError:
            await event.answer("Invalid listing ID", alert=True)
            return True
        await ab.db.run_async(ab.db.delete_setting, f"pending_edit:{listing_id}")
        await ab.db.run_async(
            ab.db.record_audit,
            "edit_ignored",
            listing_id,
            actor_id=event.sender_id,
        )
        await event.answer("Edit ignored")
        try:
            await event.delete()
        except Exception:
            pass
        return True

    # ---- Skipped re-review ---------------------------------------------
    reskip_lid_match = re.match(r"^reskip_lid:(\d+)$", data_str)
    if reskip_lid_match:
        lid = int(reskip_lid_match.group(1))
        listing = ab.db.get_listing_by_id(lid)
        if not listing:
            await event.answer(ab.texts.NOT_FOUND_LISTING, alert=True)
            return True
        await ab.db.run_async(ab.db.send_to_manual_review, lid)
        await ab.db.run_async(
            ab.db.record_audit,
            "skipped_sent_to_review",
            lid,
            actor_id=event.sender_id,
        )
        await event.answer("Moved to manual review queue! 📬")
        try:
            await event.delete()
        except Exception:
            pass
        return True

    if data_str.startswith("reskip:"):
        try:
            skip_id = int(data_str.split(":", 1)[1])
        except ValueError:
            await event.answer(ab.texts.SKIP_INVALID, alert=True)
            return True
        skip = ab.db.get_skip_by_id(skip_id)
        if not skip or not skip.get("listing_id"):
            await event.answer(ab.texts.SKIP_NOT_FOUND, alert=True)
            return True
        reason = str(skip.get("reason") or "unknown").replace("_", " ")
        src = ab._esc_md(ab._pretty_source(skip.get("channel_username"), skip.get("display_name")))
        age = ab._relative_time(skip.get("timestamp"))
        warn = (
            f"⚠️ **This listing was skipped**\n\n"
            f"• Reason: {reason}\n"
            f"• Source: {src}\n"
            + (f"• Skipped: {age}\n" if age else "")
            + "\nReviewing it puts it back in the pending queue with a live Approve button. "
              "Check it is not expired or a duplicate first."
        )
        await ab._message_delete_send(
            event,
            warn,
            buttons=[
                [Button.inline("Review anyway", data=f"reskip_yes:{skip_id}", style="success")],
                [Button.inline(ab.texts.BTN_BACK, data="home:skipped")],
            ],
            parse_mode="markdown",
        )
        return True

    if data_str.startswith("reskip_yes:"):
        try:
            skip_id = int(data_str.split(":", 1)[1])
        except ValueError:
            await event.answer(ab.texts.SKIP_INVALID, alert=True)
            return True
        await event.answer()
        reopened = await ab.db.run_async(ab.db.reopen_skipped, skip_id)
        if not reopened:
            await event.answer(ab.texts.SKIP_NOT_FOUND, alert=True)
            return True
        await ab.db.run_async(
            ab.db.record_audit,
            "skipped_reopen",
            reopened["id"],
            actor_id=event.sender_id,
            detail=f"skip #{skip_id}",
        )
        try:
            await event.delete()
        except Exception:
            pass
        listing_dict = ab.db.get_listing_by_id(reopened["id"])
        if listing_dict:
            listing_dict["_review_reason"] = "skipped_reopen"
            await ab.send_approval_prompt(bot, ab.ADMIN_USER_ID, listing_dict)
        return True

    # ---- Previews / listing actions ------------------------------------
    preview_match = re.match(r"^preview:(\d+)$", data_str)
    if preview_match:
        listing = ab.db.get_listing_by_id(int(preview_match.group(1)))
        if not listing:
            await event.answer(ab.texts.NOT_FOUND_LISTING, alert=True)
            return True
        listing_id = listing["id"]
        # Answer the button IMMEDIATELY so Telegram doesn't consider the
        # callback expired (which made the button appear dead).
        await event.answer(ab.texts.PREVIEW_BUILDING.format(id=listing_id))
        try:
            preview_text = await ab._build_preview_text(listing)
        except Exception:
            logger.exception("Failed to build preview for listing #%s", listing_id)
            await event.answer(ab.texts.PREVIEW_FAIL, alert=True)
            return True
        if photos.listing_photo_refs(listing):
            # Photo listing: an edit cannot attach the image, so send
            # the photo card first, then remove the tapped card.
            try:
                await ab._send_listing_card(
                    event.client,
                    ab.ADMIN_USER_ID,
                    listing,
                    ab.texts.PREVIEW_FULL.format(
                        id=listing_id,
                        source=ab._esc_md(ab._pretty_source(listing.get('supplier_username'), listing.get('supplier_display_name'))),
                        status=listing['status'],
                        text=preview_text,
                    ),
                    buttons=ab._listing_action_buttons(listing),
                    parse_mode="markdown",
                )
            except Exception:
                logger.exception("Failed to send preview message for listing #%s", listing_id)
                await event.answer(ab.texts.PREVIEW_SEND_FAIL, alert=True)
                return True
            # Only now is the tapped card removed.
            try:
                await event.delete()
            except Exception:
                pass
        else:
            # Edit the tapped card into the preview in place (the helper falls
            # back to delete+send if the card cannot be edited, e.g. media).
            await ab._message_edit_in_place(
                event,
                ab.texts.PREVIEW_FULL.format(
                    id=listing_id,
                    source=ab._esc_md(ab._pretty_source(listing.get('supplier_username'), listing.get('supplier_display_name'))),
                    status=listing['status'],
                    text=preview_text,
                ),
                buttons=ab._listing_action_buttons(listing),
                parse_mode="markdown",
            )
        return True

    edit_match = re.match(r"^edit:(\d+)$", data_str)
    if edit_match:
        listing = ab.db.get_listing_by_id(int(edit_match.group(1)))
        if not listing:
            await event.answer(ab.texts.NOT_FOUND_LISTING, alert=True)
            return True
        if not ab.listing_is_editable(listing["status"]):
            await event.answer(ab.texts.EDIT_CANT.format(status=listing['status']), alert=True)
            return True
        listing_id = listing["id"]
        ab._wizard_state[ab.ADMIN_USER_ID] = {"step": "edit", "listing_id": listing_id}
        # Edit the tapped card into the wizard prompt; it stays the anchor
        # (prompt_message_id) for cancel/cleanup.
        prompt_id = await ab._message_edit_in_place(
            event,
            ab._edit_prompt(listing, ab._drafts.get(listing_id)),
            buttons=[Button.inline(ab.texts.BTN_CANCEL, data="wiz:cancel")],
            parse_mode="markdown",
        )
        if prompt_id:
            state = dict(ab._wizard_state.get(ab.ADMIN_USER_ID) or {})
            state["prompt_message_id"] = prompt_id
            ab._wizard_state[ab.ADMIN_USER_ID] = state
        return True

    sold_match = re.match(r"^sold:(\d+)$", data_str)
    if sold_match:
        lid = int(sold_match.group(1))
        listing = ab.db.get_listing_by_id(lid)
        if not listing:
            await event.answer(ab.texts.NOT_FOUND_LISTING, alert=True)
            return True
        post_num = listing.get("post_number") or lid
        await ab._message_delete_send(
            event,
            ab.texts.SOLD_CONFIRM.format(post=post_num),
            buttons=[
                [Button.inline(ab.texts.BTN_SOLD_YES, data=f"sold_yes:{lid}", style="danger")],
                [Button.inline(ab.texts.BTN_CANCEL, data="home:published")],
            ],
            parse_mode="markdown",
        )
        return True

    sold_yes_match = re.match(r"^sold_yes:(\d+)$", data_str)
    if sold_yes_match:
        await ab._execute_sold(event, listing_id=int(sold_yes_match.group(1)))
        return True

    sold_retry_match = re.match(r"^soldretry:(\d+)$", data_str)
    if sold_retry_match:
        # Idempotent resume: only the un-sent reply / un-deleted copies run.
        await ab._execute_sold(
            event, listing_id=int(sold_retry_match.group(1))
        )
        return True

    edit_retry_match = re.match(r"^editretry:(\d+)$", data_str)
    if edit_retry_match:
        lid = int(edit_retry_match.group(1))
        listing = ab.db.get_listing_by_id(lid)
        if not listing or not listing.get("pending_copy_edit_text"):
            await event.answer("No pending copy edit for this post.", alert=True)
            return True
        import services.copy_sync as copy_sync

        sync = await copy_sync.retry_stale_copy_edits(
            listing,
            [ab.user_client_ref, *list(ab.forward_clients_ref)],
            identity_of=ab.forwarder_identity,
        )
        await event.answer(
            f"Copy edit: {sync['edited']}/{sync['total']} edited, "
            f"{sync['stale']} still stale.",
            alert=bool(sync["stale"]),
        )
        return True

    if data_str.startswith("sold_info:"):
        await event.answer("This post is already marked as SOLD.", alert=True)
        return True

    if data_str == "skip_all_pending":
        count = ab.db.count_pending_listings()
        if count == 0:
            await event.answer(ab.texts.NO_PENDING, alert=True)
            try:
                await event.delete()
            except Exception:
                pass
            await ab._advance_review(bot)
            return True
        await event.answer()
        confirm_buttons = [
            [
                Button.inline(ab.texts.BTN_SKIP_ALL_YES, data="confirm_skip_all_pending", style="danger"),
                Button.inline(ab.texts.BTN_CANCEL, data="cancel_skip_all"),
            ]
        ]
        await ab._message_edit_in_place(
            event,
            ab.texts.SKIP_ALL_CONFIRM.format(count=count),
            buttons=confirm_buttons,
            parse_mode="markdown",
        )
        return True

    if data_str == "confirm_skip_all_pending":
        skipped_count = await ab.db.run_async(
            ab.db.skip_all_pending_listings, actor_id=event.sender_id
        )
        ab._drafts.clear()
        ab._review_session_total = 0
        ab._review_session_done = 0
        await event.answer(f"Skipped {skipped_count} listing(s)")
        await ab._message_edit_in_place(
            event,
            ab.texts.SKIP_ALL_DONE.format(count=skipped_count),
            buttons=ab._home_button_row(),
            parse_mode="markdown",
        )
        await ab._refresh_home_keyboard(bot)
        return True

    if data_str == "cancel_skip_all":
        await event.answer(ab.texts.CANCELLED)
        await ab._send_pending_page(event, bot)
        return True

    match = re.match(r"^(approve|skip):(\d+)$", data_str)
    if not match:
        await event.answer(ab.texts.UNKNOWN_ACTION, alert=True)
        return True

    action, listing_id_str = match.groups()
    listing_id = int(listing_id_str)
    listing = ab.db.get_listing_by_id(listing_id)

    if not listing:
        await event.answer(ab.texts.NOT_FOUND_LISTING, alert=True)
        return True

    # Approve / Skip only valid on pending listings (never on already-approved,
    # preventing double-publish races on re-taps).
    if not ab.listing_is_editable(listing["status"]):
        await event.answer(
            ab.texts.ALREADY_DONE.format(status=listing['status']), alert=True
        )
        # The listing was already handled by another action, a second tap, or
        # the worker — move the inbox to the next pending listing.
        await ab._advance_review(bot)
        return True

    if action == "skip":
        # Skip: the admin decided it is not worth publishing right now; it
        # stays re-reviewable from /skipped (status skipped_admin is in the
        # reopenable set).
        ab._drafts.pop(listing_id, None)
        await ab.db.run_async(ab.db.update_listing_status, listing_id, "skipped_admin")
        await ab.db.run_async(
            ab.db.record_audit, "skipped_admin", listing_id, actor_id=event.sender_id
        )
        await ab.db.run_async(
            ab.db.log_skip,
            listing.get("supplier_id"),
            listing.get("source_message_id"),
            "admin_skip",
            listing.get("raw_text") or listing.get("clean_text") or "",
        )
        await event.answer(ab.texts.SKIPPED_ANSWER)
        await ab._message_edit_in_place(
            event,
            ab.texts.SKIPPED_MSG.format(id=listing_id),
            buttons=ab._home_button_row(),
            parse_mode="markdown",
        )
        await ab._advance_review(bot)
        return True

    if action == "approve":
        # Re-check the listing's CURRENT status immediately before applying any
        # draft. The listing loaded above is a snapshot taken when the callback
        # arrived; if it has since moved out of the editable set (published,
        # skipped, requeued) the draft must NOT be silently applied to
        # a stale listing. Discard it and say so instead.
        fresh = ab.db.get_listing_by_id(listing_id)
        if fresh is not None and not ab.listing_is_editable(fresh["status"]):
            ab._drafts.pop(listing_id, None)
            await event.answer(
                ab.texts.APPROVE_STALE_ALERT.format(id=listing_id, status=fresh['status']),
                alert=True,
            )
            await ab._message_delete_send(
                event,
                ab.texts.APPROVE_STALE.format(id=listing_id, status=fresh['status']),
                buttons=ab._home_button_row(),
            )
            await ab._advance_review(bot)
            return True

        # A draft (from ✏️ Edit) replaces the source content.
        draft = ab._drafts.pop(listing_id, None)
        content_text = draft or listing.get("clean_text") or listing.get("raw_text") or ""
        content_lines = [ln.strip() for ln in content_text.split("\n") if ln.strip()]
        platform_name = listing.get("platform_name") or listing.get("game_name")

        await event.answer(ab.texts.APPROVE_PROCESSING)  # Processing...
        # Approve is a deliberate one-at-a-time human decision: it always
        # publishes immediately, even while "All Stop" is on. Pausing only
        # gates AUTOMATIC publishing (auto-publish paths in main.py).
        # The tap was consumed: delete the prompt so no stale screen lingers,
        # then any confirmation below is a fresh message, never an in-place edit.
        try:
            await event.delete()
        except Exception:
            pass

        post_number = await ab.db.run_async(
            ab.db.reserve_post_number, listing_id
        )
        republished_text, entities = ab.parser.build_ai_message(
            content_lines=content_lines,
            platform=platform_name,
            contact_username=ab.CONTACT_USERNAME,
            header_emoji=await ab.db.header_emoji_for_listing(listing_id),
            post_number=post_number,
            source_text=listing.get("raw_text"),
        )

        if ab.user_client_ref and ab.user_client_ref.is_connected() and ab.DEST_CHANNEL:
            # DEDUP-RECHECK: last line of defence before an external send.
            # Dedup only ever ran at ingest, so a listing that sat in review
            # for hours (or was reopened from /skipped) would publish with no
            # duplicate check at all — and two identical rows both awaiting
            # the admin could each win their own claim and both ship. Runs
            # BEFORE claim_listing_for_publish so a blocked approve does not
            # consume the claim. Fails closed.
            unique_ok, twin_id = await ab.db.run_async(
                ab.db.assert_still_unique, listing_id, ab.DEDUP_HOURS
            )
            if not unique_ok:
                await ab.db.run_async(ab.db.mark_duplicate_of, listing_id, twin_id)
                await ab.db.run_async(
                    ab.db.record_audit,
                    "duplicate_at_publish",
                    listing_id,
                    actor_id=event.sender_id,
                    detail=f"already published as #{twin_id}",
                )
                await event.client.send_message(
                    ab.ADMIN_USER_ID,
                    ab.texts.APPROVE_DUP.format(id=listing_id, twin=twin_id),
                    parse_mode="markdown",
                    buttons=ab._home_keyboard(),
                )
                await ab._advance_review(bot)
                return True
            # CONC-3: share the same lock + rate-limit as the worker and the
            # auto-publish path so admin-approve and worker never interleave.
            #
            # F3: atomic claim BEFORE the external send. Only the single
            # winner may publish; a second Approve tap, a second worker, or a
            # crash-retry sees status 'publishing' and must not send again.
            #
            # The claim is ALSO the authoritative final dedup gate, so it can
            # return False because a twin won the race between the pre-check
            # above and here. Distinguish that from a plain double-tap.
            claimed = await ab.db.run_async(
                ab.db.claim_listing_for_publish,
                listing_id,
                post_number,
                ab.DEDUP_HOURS,
            )
            if not claimed:
                race_twin = None
                if not listing.get("manual_override"):
                    race_twin = await ab.db.run_async(
                        ab.db.get_earlier_duplicate_twin, listing_id, ab.DEDUP_HOURS
                    )
                if race_twin is not None:
                    await ab.db.run_async(
                        ab.db.mark_duplicate_of, listing_id, race_twin
                    )
                    await ab.db.run_async(
                        ab.db.record_audit,
                        "duplicate_at_publish",
                        listing_id,
                        actor_id=event.sender_id,
                        detail=f"lost publish claim race to #{race_twin}",
                    )
                    try:
                        await event.client.send_message(
                            ab.ADMIN_USER_ID,
                            ab.texts.APPROVE_RACE.format(id=listing_id, twin=race_twin),
                            parse_mode="markdown",
                            buttons=ab._home_keyboard(),
                        )
                    except Exception:
                        pass
                else:
                    try:
                        await event.client.send_message(
                            ab.ADMIN_USER_ID,
                            ab.texts.APPROVE_BUSY.format(id=listing_id),
                            parse_mode="markdown",
                        )
                    except Exception:
                        pass
                await ab._advance_review(bot)
                return True
            await ab.publish_guard.throttle()
            published_msg_id = None
            extra_photo_ids = []
            dest_chan = ab.get_dest_channel()
            dest_peer = ab.db.to_peer_reference(dest_chan)
            # F6: heartbeat the claim through FloodWait sleeps.
            _hb = ab.publish_guard.publish_claim_heartbeat(listing_id)
            await _hb.__aenter__()
            try:
                # PHOTO-1: approve publishes WITH the photo(s) the admin
                # just reviewed (caption post, or photo(s)+text past the
                # caption limit); extra ids are stored + forwarded below.
                async def _record_photo_ids(ids):
                    # F27: persist overflow/album ids the moment they land.
                    stored = await ab.db.run_async(
                        ab.db.add_published_photo_message_ids,
                        listing_id, ids,
                    )
                    import json as _json

                    listing["published_photo_message_ids"] = _json.dumps(stored)

                published_msg_id, extra_photo_ids = (
                    await ab.publish_guard.run_with_floodwait_retry(
                        lambda text=republished_text, ent=entities: photos.send_post_with_photos(
                            ab.user_client_ref, dest_peer, text, ent, listing,
                            on_photo_ids=_record_photo_ids,
                        ),
                        f"approve send listing #{listing_id}",
                        max_total_sleep=ab.APPROVE_FLOODWAIT_BUDGET_SECONDS,
                    )
                )
                if extra_photo_ids:
                    await _record_photo_ids(extra_photo_ids)
            except asyncio.CancelledError:
                await _hb.__aexit__(None, None, None)
                raise
            except Exception as e:
                logger.exception("Send failed for listing #%s via user_client: %s", listing_id, e)
                # Ambiguous failure: the message may actually have landed even
                # though the response was lost. Confirm against the channel
                # before re-queueing — otherwise the worker republishes it.
                confirmed_id, scanned = (
                    await ab.publish_guard.confirm_message_on_destination_checked(
                        ab.user_client_ref, dest_peer, republished_text
                    )
                )
                if not scanned:
                    # F5: could not verify — keep the claim for stale-claim
                    # recovery; never re-queue (duplicate) or fail it.
                    await _hb.__aexit__(None, None, None)
                    logger.warning(
                        "Approve send for listing #%s unverifiable (%r); "
                        "claim kept for recovery, NOT re-queued.",
                        listing_id, e,
                    )
                    try:
                        await event.client.send_message(
                            ab.ADMIN_USER_ID,
                            "⚠️ Publish outcome could not be verified — the "
                            "post may already be live. It was NOT resent; "
                            "automatic verification will finish it.",
                            buttons=ab._home_keyboard(),
                            parse_mode="markdown",
                        )
                    except Exception:
                        pass
                    await ab._advance_review(bot)
                    return True
                if confirmed_id is not None:
                    logger.warning(
                        "Approve send for listing #%s reported %r but the message "
                        "is on the destination (msg id %s) — recording as published, "
                        "NOT re-queueing.",
                        listing_id,
                        e,
                        confirmed_id,
                    )
                    published_msg_id = confirmed_id
                else:
                    # Provably not on the destination — release the claim and
                    # re-queue for the worker. A FloodWait defers to
                    # publish_retry_at without eating attempt budget (F29).
                    await _hb.__aexit__(None, None, None)
                    flood_seconds = getattr(e, "seconds", 0) or 0
                    if flood_seconds and type(e).__name__ == "FloodWaitError":
                        await ab.db.run_async(
                            ab.db.defer_publish_floodwait,
                            listing_id, flood_seconds,
                        )
                    else:
                        await ab.db.run_async(
                            ab.db.release_publish_claim, listing_id, "approved"
                        )
                    ab.notify_approved()
                    await ab.db.run_async(
                        ab.db.record_audit,
                        "approved_queued",
                        listing_id,
                        actor_id=event.sender_id,
                        detail=str(e)[:200],
                    )
                    try:
                        await event.client.send_message(
                            ab.ADMIN_USER_ID,
                            ab.texts.APPROVE_SEND_FAIL.format(id=listing_id, error=e),
                            buttons=ab._home_keyboard(),
                            parse_mode="markdown",
                        )
                    except Exception:
                        pass
                    return True

            await _hb.__aexit__(None, None, None)
            # Message IS on the channel now — under no circumstance re-queue it.
            try:
                await ab.db.run_async(
                    ab.db.update_listing_status,
                    listing_id=listing_id,
                    status="published",
                    published_message_id=published_msg_id,
                    published_chat_id=dest_chan,
                    post_number=post_number,
                )
                await ab.db.run_async(
                    ab.db.record_audit,
                    "published_admin",
                    listing_id,
                    actor_id=event.sender_id,
                    detail=published_msg_id,
                )
                await ab.db.run_async(
                    ab.db.queue_forwarding, listing_id, dest_chan, published_msg_id
                )
                for extra_id in extra_photo_ids:
                    await ab.db.run_async(
                        ab.db.queue_forwarding, listing_id, dest_chan, extra_id
                    )
                ab.notify_forward()
            except Exception as exc:
                logger.exception(
                    "Listing #%s WAS published (msg id %s) but bookkeeping failed: %s",
                    listing_id, published_msg_id, exc,
                )
                try:
                    await ab.db.run_async(
                        ab.db.update_listing_status,
                        listing_id=listing_id,
                        status="published",
                        published_message_id=published_msg_id,
                        post_number=post_number,
                    )
                    await ab.db.run_async(
                        ab.db.queue_forwarding, listing_id, dest_chan, published_msg_id
                    )
                    for extra_id in extra_photo_ids:
                        await ab.db.run_async(
                            ab.db.queue_forwarding, listing_id, dest_chan, extra_id
                        )
                    ab.notify_forward()
                except Exception:
                    logger.exception("Could not record published state for listing #%s", listing_id)

            try:
                confirmation = ab.texts.APPROVE_DONE.format(id=listing_id, post=post_number)
                approved_view = dict(listing)
                approved_view["published_message_id"] = published_msg_id
                approved_view["published_chat_id"] = dest_chan
                await event.client.send_message(
                    ab.ADMIN_USER_ID,
                    confirmation,
                    buttons=ab._channel_view_buttons(approved_view),
                    parse_mode="markdown",
                )
            except Exception:
                pass
            await ab._advance_review(bot)
            return True
        else:
            await ab.db.run_async(ab.db.update_listing_status, listing_id, "approved")
            ab.notify_approved()
            await ab.db.run_async(
                ab.db.record_audit,
                "approved",
                listing_id,
                actor_id=event.sender_id,
                detail="queued for worker publish",
            )
            try:
                await event.client.send_message(
                    ab.ADMIN_USER_ID,
                    ab.texts.APPROVE_QUEUED.format(id=listing_id),
                    buttons=ab._home_keyboard(),
                    parse_mode="markdown",
                )
            except Exception:
                pass
            await ab._advance_review(bot)
            return True
    return False
