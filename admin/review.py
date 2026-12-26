"""Review inbox, digests, sold execution, forwarder activation."""

import logging
from datetime import datetime, timezone
from typing import List, Optional, Tuple

from telethon import Button, TelegramClient

import admin_bot as ab

logger = logging.getLogger("admin_bot")

def _relative_time(iso_ts: Optional[str]) -> str:
    """Compact human age for a skip timestamp ('2h ago'), '' when unknown.

    Stdlib only; naive timestamps are assumed UTC (skips are stored aware via
    datetime.now(timezone.utc).isoformat())."""
    if not iso_ts:
        return ""
    try:
        ts = datetime.fromisoformat(str(iso_ts).replace("Z", "+00:00"))
    except ValueError:
        return ""
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    secs = int(max((datetime.now(timezone.utc) - ts).total_seconds(), 0))
    if secs < 60:
        return "just now"
    mins = secs // 60
    if mins < 60:
        return f"{mins}m ago"
    hours = mins // 60
    if hours < 24:
        return f"{hours}h ago"
    days = hours // 24
    if days < 7:
        return f"{days}d ago"
    return f"{days // 7}w ago"



def _age_short(iso_ts) -> str:
    """Age without the ' ago' suffix, for table cells ('5m', '2h', '3d')."""
    age = _relative_time(iso_ts)
    return "now" if age == "just now" else age.replace(" ago", "")


def _number_grid(buttons, per_row=4):
    return [buttons[i:i + per_row] for i in range(0, len(buttons), per_row)]


def _skipped_digest(
    skips: List[dict], page: int = 0, total: Optional[int] = None
) -> Tuple[str, List[List[object]]]:
    """Skipped list: compact number grid for manual review (4 per row).

    No reason and no source on this screen (Mahmoud, 25 Dec): the rich
    table above carries #/Platform/Age with the # linking to the source
    message; these buttons only pick which skip to re-review. Skips with
    no linked listing can't be reopened, so they drop to a count."""
    reopenable = [k for k in skips if k.get("listing_id")]
    grid = _number_grid([
        Button.inline(f"#{k['skip_id']}", data=f"reskip:{k['skip_id']}",
                      style="primary")
        for k in reopenable
    ])
    text = ab.texts.SKIPPED_TITLE
    if reopenable:
        dropped = len(skips) - len(reopenable)
        if dropped:
            text += ab.texts.SKIPPED_DROPPED_INFO.format(dropped=dropped)
    else:
        text += ab.texts.SKIPPED_NONE_OPEN
    buttons = list(grid)
    if total is not None:
        total = max(int(total), len(skips))
        _, _, page_count, _, _ = ab._page_window(total, page, page_size=ab._LIST_PAGE_SIZE)
        footer = ab._page_footer(page, page_count)
        if footer:
            text += f"\n\n{footer}"
        buttons.extend(ab._nav_row("skip", page, page_count))
    buttons.extend(ab._home_button_row())
    return text, buttons



def _published_digest(
    rows: List[dict], page: int = 0, total: Optional[int] = None
) -> Tuple[str, List[List[object]]]:
    """Published list: red Sold number grid (4 per row), nothing else.

    Post/buyer links live inside the rich table cells now, so the only
    buttons left are the Sold actions — tap a number to mark it sold
    (the sold: confirm flow itself is unchanged)."""
    text = ab.texts.PUBLISHED_TITLE
    grid = _number_grid([
        Button.inline(
            f"#{p['post_number']}" if p.get("post_number") is not None else f"#{p['id']}",
            data=f"sold:{p['id']}", style="danger",
        )
        for p in rows
        if p.get("published_message_id") and p.get("status") != "sold"
    ])
    buttons = list(grid)
    if total is not None:
        total = max(int(total), len(rows))
        _, _, page_count, _, _ = ab._page_window(total, page, page_size=ab._LIST_PAGE_SIZE)
        footer = ab._page_footer(page, page_count)
        if footer:
            text += f"\n\n{footer}"
        buttons.extend(ab._nav_row("pub", page, page_count))
    buttons.append([Button.inline(ab.texts.BTN_SEARCH_POST, data="published:search", style="primary")])
    buttons.extend(ab._home_button_row())
    return text, buttons


def _review_position_label(remaining: int) -> str:
    """Queue position for the next card: "2/4" when the inbox session's total is
    known and the math still holds, else "N remaining" (e.g. a new listing
    arrived mid-session, or no /pending session is active)."""
    total = ab._review_session_total
    if total is None or total < 1:
        return ab.texts.REVIEW_POS_REMAINING.format(remaining=remaining)
    current = ab._review_session_done + 1
    if current > total:
        return ab.texts.REVIEW_POS_REMAINING.format(remaining=remaining)
    return f"{current}/{total}"


async def _advance_review(bot: TelegramClient) -> None:
    """Inbox flow: after a review decision, immediately surface the next pending
    listing's review card (or a queue-finished notice when the queue is empty).
    The next card is fetched from the database — never assumed to be the next
    sequential id."""
    next_listing = ab.db.get_pending_listings(limit=1)
    if next_listing:
        ab._review_session_done += 1
        remaining = ab.db.count_pending_listings()
        await ab.send_approval_prompt(
            bot,
            ab.ADMIN_USER_ID,
            next_listing[0],
            as_next=True,
            queue_pos=_review_position_label(remaining),
        )
    else:
        ab._review_session_total = 0
        ab._review_session_done = 0
        try:
            await bot.send_message(
                ab.ADMIN_USER_ID,
                ab.texts.QUEUE_FINISHED,
                buttons=ab._home_keyboard(),
            )
        except Exception:
            logger.exception("Failed to send review-queue-finished notice")


async def _send_pending_page(event, bot, page: int = 0) -> None:
    """Inbox entry: delete the tapped message and surface ONE pending listing
    card whose header carries its position in the queue ('1/N').

    After the admin acts on it (Approve / Skip / Edit → Save) ``_advance_review``
    picks up and shows the next card automatically — there is no multi-card dump
    and no separate count banner anymore.

    The ``page`` argument is accepted for API compatibility with ``pend:page:N``
    callbacks but is ignored; the inbox always starts from the oldest item.
    """
    await ab._answer_callback(event)
    total = ab.db.count_pending_listings()
    pending = ab.db.get_pending_listings(limit=1, offset=0)
    if not pending:
        await event.reply(ab.texts.NO_PENDING_PAGE, buttons=ab._home_keyboard())
        return
    ab._review_session_total = total
    ab._review_session_done = 0
    # Remove the tapped menu entry (so it's not lost in the chat) and send the
    # single review card below it — the header carries the queue position.
    try:
        await event.delete()
    except Exception:
        pass
    await ab.send_approval_prompt(
        bot, ab.ADMIN_USER_ID, pending[0], as_next=False, queue_pos=f"1/{total}"
    )


def _post_card(post: dict) -> Tuple[str, List[List[object]]]:
    """Render one published-post lookup card (shared by /post and the Published
    screen's 'Search Post' button)."""
    post_number = post.get("post_number")
    platform = (post.get("platform_name") or post.get("game_name") or "?").title()
    supplier = ab._esc_md(ab._pretty_source(post.get("supplier_username"), post.get("supplier_display_name")))
    if not supplier or supplier == "?":
        supplier = f"channel {post.get('supplier_channel_id')}"
    lines = ab.texts.POST_CARD.format(
        n=post_number,
        platform=platform,
        source=supplier,
    )
    buttons = []
    link_row = []
    src_url = ab._source_url(post)
    if src_url:
        link_row.append(Button.url(ab.texts.BTN_VIEW_BUYER, src_url))
    dest_url = ab._destination_url(post)
    if dest_url:
        link_row.append(Button.url(ab.texts.BTN_VIEW_DEST, dest_url))
    if link_row:
        buttons.append(link_row)
    if post.get("published_message_id") and post.get("status") != "sold":
        buttons.append([Button.inline(ab.texts.BTN_SOLD, data=f"sold:{post['id']}", style="danger")])
    buttons.append([
        Button.inline(ab.texts.BTN_BACK, data="home:published"),
        Button.inline(ab.texts.BTN_HOME, data="menu:home"),
    ])
    return lines, buttons


async def _execute_sold(
    event,
    listing_id: Optional[int] = None,
    post_number: Optional[int] = None,
) -> None:
    """Mark a listing as sold — atomically claimed, idempotent, tracked.

    1. Claim published -> sold in ONE atomic UPDATE (F17). A second tap
       (or the retry button) resumes only outstanding work: an un-sent
       main-channel reply and copies not yet confirmed deleted. Finished
       steps are never repeated.
    2. Reply SOLD in the main channel (state persisted before/after, so
       a retry never posts it twice; a crash mid-send is reconciled by
       scanning for the exact reply).
    3. Cancel pending forwardings; delete forwarded copies with the
       account that sent each (failover across the pool), recording the
       outcome PER COPY (deleted / failed / unknown + attempts).
    4. Report honestly: reply sent or not, deleted X of Y copies, and a
       Retry button while any copy remains.
    """
    listing = None
    if listing_id is not None:
        listing = ab.db.get_listing_by_id(listing_id)
    elif post_number is not None:
        listing = ab.db.get_post_by_number(post_number)
        if not listing:
            listing = ab.db.get_listing_by_id(post_number)

    if not listing:
        ref_label = str(post_number if post_number is not None else listing_id)
        msg = ab.texts.SOLD_NOT_FOUND.format(post=ref_label)
        if hasattr(event, "answer"):
            await event.answer("Listing not found", alert=True)
        await event.reply(msg)
        return

    actual_id = listing["id"]
    post_num = listing.get("post_number") or actual_id
    published_msg_id = listing.get("published_message_id")
    if not published_msg_id:
        msg = ab.texts.SOLD_NOT_PUBLISHED.format(post=post_num)
        if hasattr(event, "answer"):
            await event.answer("Post not published yet", alert=True)
        await event.reply(msg)
        return

    claimed = await ab.db.run_async(ab.db.claim_listing_sold, actual_id)
    if not claimed:
        # Already sold (double tap / retry / crash resume): re-read and
        # finish only what is outstanding. Anything else is not sellable.
        listing = ab.db.get_listing_by_id(actual_id) or listing
        if listing.get("status") != "sold":
            msg = ab.texts.SOLD_NOT_PUBLISHED.format(post=post_num)
            if hasattr(event, "answer"):
                await event.answer("Post not published yet", alert=True)
            await event.reply(msg)
            return
    is_retry = not claimed

    # 1. Reply to published post in main channel (once, tracked).
    reply_state = listing.get("sold_reply_status")
    reply_sent = reply_state == "sent"
    # Reply in the post's OWN channel (F1), not today's main.
    dest_channel = listing.get("published_chat_id") or ab.get_dest_channel()
    sender = ab.user_client_ref if (
        ab.user_client_ref and ab.user_client_ref.is_connected()
    ) else (event.client if hasattr(event, "client") else None)
    if not reply_sent and dest_channel and sender:
        dest_peer = ab.db.to_peer_reference(dest_channel)
        platform_val = listing.get("platform_name") or listing.get("game_name")
        reply_text = ab.texts.format_sold_reply(post_num, platform_val)
        if reply_state == "sending" and hasattr(sender, "get_messages"):
            # A previous attempt crashed mid-send: reconcile before
            # risking a duplicate reply.
            try:
                msgs = await sender.get_messages(dest_peer, limit=25)
                for msg_obj in msgs or []:
                    reply_to = getattr(msg_obj, "reply_to_msg_id", None)
                    if reply_to is None:
                        reply_to = getattr(
                            getattr(msg_obj, "reply_to", None),
                            "reply_to_msg_id", None,
                        )
                    if (
                        getattr(msg_obj, "text", None) == reply_text
                        and reply_to == published_msg_id
                    ):
                        await ab.db.run_async(
                            ab.db.set_sold_reply_state,
                            actual_id, "sent", getattr(msg_obj, "id", None),
                        )
                        reply_sent = True
                        break
            except Exception:
                logger.debug("Sold reply reconciliation scan failed",
                             exc_info=True)
        if not reply_sent:
            await ab.db.run_async(
                ab.db.set_sold_reply_state, actual_id, "sending"
            )
            try:
                import inspect

                sig = inspect.signature(sender.send_message)
                send_kwargs = {}
                if "reply_to" in sig.parameters or any(
                    p.kind == inspect.Parameter.VAR_KEYWORD
                    for p in sig.parameters.values()
                ):
                    send_kwargs["reply_to"] = published_msg_id
                sent = await sender.send_message(
                    dest_peer, reply_text, **send_kwargs
                )
                await ab.db.run_async(
                    ab.db.set_sold_reply_state,
                    actual_id, "sent", getattr(sent, "id", None),
                )
                reply_sent = True
                logger.info(
                    "Replied SOLD to post #%s (msg %s) in %s: %s",
                    post_num, published_msg_id, dest_channel, reply_text,
                )
            except Exception as exc:
                await ab.db.run_async(
                    ab.db.set_sold_reply_state,
                    actual_id, "failed", None, str(exc),
                )
                logger.warning(
                    "Could not send SOLD reply to %s msg %s: %s",
                    dest_channel, published_msg_id, exc,
                )

    # 2. Cancel pending forwardings (in-flight rows get delete tracking).
    cancelled = await ab.db.run_async(
        ab.db.cancel_pending_forwardings_for_listing, actual_id
    )

    # 3. Delete forwarded copies, per-copy tracked. Each copy goes with
    #    the SAME forwarder account that sent it (forwardings.forwarded_by)
    #    first, failing over across the pool: a group member cannot delete
    #    another account's message.
    del_senders: List[TelegramClient] = []
    for fc in list(ab.forward_clients_ref):
        if fc and hasattr(fc, "is_connected") and fc.is_connected() \
                and fc not in del_senders:
            del_senders.append(fc)
    for extra in (ab.forward_client_ref, ab.user_client_ref,
                  getattr(event, "client", None)):
        if extra and extra not in del_senders and (
            not hasattr(extra, "is_connected") or extra.is_connected()
        ):
            del_senders.append(extra)

    async def _delete_pass() -> None:
        fwds = await ab.db.run_async(
            ab.db.get_forwardings_for_listing, actual_id
        )
        for f in fwds:
            if f.get("status") != "forwarded":
                continue
            if f.get("delete_status") == "deleted":
                continue
            dest_chat = f.get("destination_chat_id")
            dest_msg_id = f.get("destination_message_id")
            if not dest_chat:
                await ab.db.run_async(
                    ab.db.mark_forwarding_delete_result,
                    f["id"], "unknown", "destination chat unknown",
                )
                continue
            row_sender = ab._forward_client_for_identity(f.get("forwarded_by"))
            if row_sender is not None and not getattr(
                row_sender, "is_connected", lambda: False
            )():
                row_sender = None
            if row_sender is None:
                row_sender = del_senders[0] if del_senders else None
            if row_sender is None:
                await ab.db.run_async(
                    ab.db.mark_forwarding_delete_result,
                    f["id"], "failed", "no connected account available",
                )
                logger.warning(
                    "No account available to delete the copy in %s for "
                    "sold post #%s (sent by %r)",
                    dest_chat, post_num, f.get("forwarded_by"),
                )
                continue
            to_peer = ab.db.to_peer_reference(dest_chat)
            if not dest_msg_id and hasattr(row_sender, "get_messages"):
                # F10/F26: match origin channel + post id, deeper scan —
                # never delete another channel's forward sharing the id.
                try:
                    from pipeline.publish import _confirm_forward_checked

                    found_id, _scanned = await _confirm_forward_checked(
                        row_sender, to_peer, published_msg_id,
                        expected_source=(
                            f.get("published_chat_id")
                            or listing.get("published_chat_id")
                        ),
                        since=f.get("created_at"),
                    )
                    dest_msg_id = found_id
                except Exception:
                    pass
            if not dest_msg_id:
                await ab.db.run_async(
                    ab.db.mark_forwarding_delete_result,
                    f["id"], "unknown",
                    "copy message id unknown and not found in scan",
                )
                continue
            candidates = [row_sender] + [
                c for c in del_senders if c is not row_sender
            ]
            deleted_this = False
            last_del_err = None
            for cand in candidates:
                if not hasattr(cand, "delete_messages"):
                    continue
                try:
                    res = await cand.delete_messages(to_peer, [dest_msg_id])
                    pts_count = (
                        getattr(res[0], "pts_count", None)
                        if isinstance(res, (list, tuple)) and res
                        else getattr(res, "pts_count", None)
                    )
                    if pts_count == 0:
                        # Telegram confirmed nothing was deleted (not the
                        # author / no rights): NOT a success, fail over.
                        last_del_err = RuntimeError(
                            "delete confirmed 0 messages removed"
                        )
                        continue
                    deleted_this = True
                    break
                except Exception as del_err:
                    last_del_err = del_err
            if deleted_this:
                await ab.db.run_async(
                    ab.db.mark_forwarding_delete_result,
                    f["id"], "deleted", None,
                )
                logger.info(
                    "Deleted forwarded msg %s from %s for sold post #%s",
                    dest_msg_id, dest_chat, post_num,
                )
            else:
                await ab.db.run_async(
                    ab.db.mark_forwarding_delete_result,
                    f["id"], "failed",
                    str(last_del_err) if last_del_err
                    else "no account could delete this copy",
                )
                logger.warning(
                    "Could not delete forwarded msg %s from %s: %s",
                    dest_msg_id, dest_chat, last_del_err,
                )

    await _delete_pass()
    # A forward that was in flight when Sold claimed may have landed
    # during the first pass; one more pass owns those copies too.
    fwds_after = await ab.db.run_async(
        ab.db.get_forwardings_for_listing, actual_id
    )
    if any(
        f.get("status") == "forwarded"
        and f.get("delete_status") != "deleted"
        and (f.get("delete_attempts") or 0) == 0
        for f in fwds_after
    ):
        await _delete_pass()
        fwds_after = await ab.db.run_async(
            ab.db.get_forwardings_for_listing, actual_id
        )

    copies = [f for f in fwds_after if f.get("status") == "forwarded"]
    deleted_count = sum(
        1 for f in copies if f.get("delete_status") == "deleted"
    )
    failed_count = len(copies) - deleted_count

    # 4. Audit with honest counts.
    await ab.db.run_async(
        ab.db.record_audit,
        "sold_retry" if is_retry else "sold",
        actual_id,
        actor_id=event.sender_id,
        detail=(
            f"post #{post_num} marked sold (reply "
            f"{'sent' if reply_sent else 'NOT sent'}, deleted "
            f"{deleted_count}/{len(copies)} copies, "
            f"{failed_count} remaining, {cancelled} pending cancelled)"
        ),
    )

    # 5. Honest admin confirmation + retry button while work remains.
    lines = [f"🔴 Post #{post_num} marked as SOLD."]
    lines.append(
        "• Replied in main channel" if reply_sent
        else "• ⚠️ Main-channel reply NOT sent (retry below)"
    )
    lines.append(
        f"• Deleted {deleted_count}/{len(copies)} forwarded copies"
    )
    if cancelled:
        lines.append(f"• Cancelled {cancelled} pending forward(s)")
    if failed_count:
        lines.append(
            f"• ⚠️ {failed_count} cop"
            f"{'y' if failed_count == 1 else 'ies'} still in destination "
            f"chats"
        )
    done_text = "\n".join(lines)
    buttons = None
    if failed_count or not reply_sent:
        buttons = [[
            Button.inline(
                "Retry Sold cleanup", data=f"soldretry:{actual_id}",
                style="danger",
            )
        ]]
    if hasattr(event, "answer"):
        try:
            await event.answer("🔴 Marked as SOLD", alert=False)
        except Exception:
            pass
    try:
        if buttons:
            await event.reply(done_text, parse_mode="markdown", buttons=buttons)
        else:
            await event.reply(done_text, parse_mode="markdown")
    except Exception:
        await event.client.send_message(
            ab.ADMIN_USER_ID, done_text, parse_mode="markdown",
            buttons=buttons,
        )



async def _activate_authenticated_forwarder(
    bot: TelegramClient, generation: Optional[int] = None
) -> Optional[str]:
    """Save newly authenticated forwarder, register listeners/pool, and start auto-join.

    Refuses unauthorized sessions and the main account itself; a re-added
    account replaces its previous session in the pool instead of doubling.
    """
    import services.forwarders_manager as fwd_mgr

    main_user_id = None
    if ab.user_client_ref is not None:
        try:
            main_me = await ab.user_client_ref.get_me()
            main_user_id = getattr(main_me, "id", None)
        except Exception:
            main_user_id = None
    acct = await fwd_mgr.save_and_activate_account(
        ab.ADMIN_USER_ID, generation=generation, main_user_id=main_user_id
    )
    if not acct:
        return None
    if acct.get("error"):
        reason = {
            "main_account": "That is the **main account** — it cannot also "
                            "be a forwarder (its isolation is the point). "
                            "The duplicate session was logged out.",
            "not_authorized": "That session is **not authorized** — "
                              "nothing was added. Try the login again.",
        }.get(acct["error"], f"Could not add account: {acct['error']}")
        try:
            await bot.send_message(ab.ADMIN_USER_ID, f"⚠️ {reason}",
                                   parse_mode="markdown")
        except Exception:
            pass
        return None
    new_cl = acct["client"]
    previous_session = acct.get("previous_session_name")
    if previous_session:
        for cl in list(ab.forward_clients_ref):
            if ab.forwarder_identity(cl) == previous_session:
                ab.remove_forward_client(cl)
                main_mod = ab._get_main_module()
                pool = getattr(main_mod, "forward_clients_pool", None)
                if pool is not None and cl in pool:
                    pool.remove(cl)
                await fwd_mgr.remove_forward_account_session(
                    cl, previous_session
                )
    ab.add_forward_client(new_cl)
    main_mod = ab._get_main_module()
    if hasattr(main_mod, "forward_clients_pool") and new_cl not in main_mod.forward_clients_pool:
        main_mod.forward_clients_pool.append(new_cl)
    if hasattr(main_mod, "attach_forward_client_listeners"):
        main_mod.attach_forward_client_listeners(new_cl, bot)
    ab._spawn_background(
        fwd_mgr.auto_join_destinations_for_client(
            new_cl, bot_client=bot, admin_user_id=ab.ADMIN_USER_ID, user_client=ab.user_client_ref
        )
    )
    return acct.get("display_name") or acct.get("phone")



def _published_rich(rows: List[dict], page: int = 0, total: Optional[int] = None) -> str:
    from services.rich_messages import clip, link, paragraph, screen, table

    body = []
    for p in rows:
        num = f"#{p['post_number']}" if p.get("post_number") is not None else f"#{p.get('id')}"
        buyer = ab._pretty_source(p.get("supplier_username"), p.get("supplier_display_name"))
        if not buyer or buyer == "?":
            buyer = "—"
        body.append([
            link(num, ab._destination_url(p)),
            link(clip(buyer, 7), ab._source_url(p)),
            clip((p.get("platform_name") or p.get("game_name") or "").title(), 10),
            _age_short(p.get("created_at")),
        ])
    footer = ""
    if total is not None:
        _, _, page_count, _, _ = ab._page_window(
            max(int(total), len(rows)), page, page_size=ab._LIST_PAGE_SIZE
        )
        footer = ab._page_footer(page, page_count)
    return screen(
        "Published",
        table(["#", "Buyer", "Platform", "Age"], body)
        if body else paragraph("Nothing published."),
        paragraph("Tap a number → Sold."),
        paragraph(footer),
    )



def _skipped_rich(skips: List[dict], page: int = 0, total: Optional[int] = None) -> str:
    from services.rich_messages import clip, link, paragraph, screen, table

    body = []
    for k in skips:
        src_ref = k.get("channel_username")
        src_url = None
        if src_ref and k.get("message_id"):
            ref = str(src_ref)
            if not ref.startswith("@") and not ref.startswith("-100"):
                ref = f"@{ref}"
            src_url = ab._tgram_chat_link(ref, k.get("message_id")) if hasattr(ab, "_tgram_chat_link") else None
        body.append([
            link(f"#{k['skip_id']}", src_url),
            clip((k.get("platform_name") or k.get("game_name") or "—").title(), 10),
            _age_short(k.get("timestamp")),
        ])
    footer = ""
    if total is not None:
        _, _, page_count, _, _ = ab._page_window(
            max(int(total), len(skips)), page, page_size=ab._LIST_PAGE_SIZE
        )
        footer = ab._page_footer(page, page_count)
    return screen(
        "Skipped",
        table(["#", "Platform", "Age"], body)
        if body else paragraph("Nothing skipped."),
        paragraph("Tap a number → manual review."),
        paragraph(footer),
    )


