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


def _skipped_digest(
    skips: List[dict], page: int = 0, total: Optional[int] = None
) -> Tuple[str, List[List[object]]]:
    """Buttons-only recent-skips list.

    The body is intentionally short: each Re-review button label carries
    reason -- supplier -- age ('duplicate -- @kycgroupke -- 2h ago'). Skips
    with no linked listing can't be reopened, so those drop to a one-line
    count instead of a dead text entry."""
    reopenable = [k for k in skips if k.get("listing_id")]
    buttons = []
    for k in reopenable:
        reason = (k.get("reason") or "unknown").replace("_", " ")
        src = ab._pretty_source(k.get("channel_username"), k.get("display_name")) or "?"
        age = _relative_time(k.get("timestamp"))
        label = f"{reason} -- {src}"
        if age:
            label += f" -- {age}"
        buttons.append([Button.inline(label, data=f"reskip:{k['skip_id']}")])
    text = ab.texts.SKIPPED_TITLE
    if reopenable:
        dropped = len(skips) - len(reopenable)
        if dropped:
            text += ab.texts.SKIPPED_DROPPED_INFO.format(dropped=dropped)
    else:
        text += ab.texts.SKIPPED_NONE_OPEN
    if total is not None:
        total = max(int(total), len(skips))
        _, _, page_count, _, _ = ab._page_window(total, page)
        footer = ab._page_footer(page, page_count)
        if footer:
            text += f"\n\n{footer}"
        buttons.extend(ab._nav_row("skip", page, page_count))
    buttons.extend(ab._home_button_row())
    return text, buttons


def _published_digest(
    rows: List[dict], page: int = 0, total: Optional[int] = None
) -> Tuple[str, List[List[object]]]:
    """Buttons-only published list: per post ONE row of two no-emoji URL buttons.

    Button A links the post's #number to the published post in our channel;
    Button B links the source group/channel name to the original source post.
    No text lines: the button labels carry all the meaning."""
    text = ab.texts.PUBLISHED_TITLE
    buttons = []
    for p in rows:
        post_num = p.get("post_number")
        num_disp = f"#{post_num} ↗" if post_num is not None else f"Listing {p.get('id')} ↗"
        src_disp = ab._pretty_source(p.get("supplier_username"), p.get("supplier_display_name"))
        if not src_disp or src_disp == "?":
            platform = (p.get("platform_name") or p.get("game_name") or "").title()
            src_disp = platform or "Source"
        src_url = ab._source_url(p)
        dest_url = ab._destination_url(p)
        row = []
        if dest_url:
            row.append(Button.url(num_disp, dest_url))
        if src_url:
            row.append(Button.url(f"{src_disp} ↗", src_url))
        if p.get("published_message_id") and p.get("status") != "sold":
            row.append(Button.inline(ab.texts.BTN_SOLD, data=f"sold:{p['id']}", style="danger"))
        if row:
            buttons.append(row)
    if total is not None:
        total = max(int(total), len(rows))
        _, _, page_count, _, _ = ab._page_window(total, page)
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
    """Mark a listing as sold:
    1. Replies to the published message in DEST_CHANNEL with SOLD OUT.
    2. Deletes the forwarded message from all destination groups/channels.
    3. Cancels any pending forwardings.
    4. Updates listing status to 'sold' in DB and writes audit log.
    5. Confirms action to the admin.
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

    if listing.get("status") == "sold":
        msg = ab.texts.SOLD_ALREADY.format(post=post_num)
        if hasattr(event, "answer"):
            await event.answer("Already marked as SOLD", alert=True)
        await event.reply(msg)
        return

    published_msg_id = listing.get("published_message_id")
    if not published_msg_id:
        msg = ab.texts.SOLD_NOT_PUBLISHED.format(post=post_num)
        if hasattr(event, "answer"):
            await event.answer("Post not published yet", alert=True)
        await event.reply(msg)
        return

    # 1. Reply to published post in main channel (DEST_CHANNEL)
    dest_channel = ab.get_dest_channel()
    if dest_channel:
        dest_peer = ab.db.to_peer_reference(dest_channel)
        sender = ab.user_client_ref if (ab.user_client_ref and ab.user_client_ref.is_connected()) else (
            event.client if hasattr(event, "client") else None
        )
        if sender:
            try:
                import inspect
                sig = inspect.signature(sender.send_message)
                send_kwargs = {}
                if "reply_to" in sig.parameters or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()):
                    send_kwargs["reply_to"] = published_msg_id
                platform_val = listing.get("platform_name") or listing.get("game_name")
                reply_text = ab.texts.format_sold_reply(post_num, platform_val)
                await sender.send_message(dest_peer, reply_text, **send_kwargs)
                logger.info("Replied SOLD to post #%s (msg %s) in %s: %s", post_num, published_msg_id, dest_channel, reply_text)
            except Exception as exc:
                logger.warning("Could not send SOLD reply to %s msg %s: %s", dest_channel, published_msg_id, exc)

    # 2. Cancel pending forwardings
    await ab.db.run_async(ab.db.cancel_pending_forwardings_for_listing, actual_id)

    # 3. Delete forwarded messages from destination groups. Each copy goes with
    #    the SAME forwarder account that sent it (forwardings.forwarded_by):
    #    a group member cannot delete another account's message, so deleting
    #    everything with the first pool account left copies behind as soon as
    #    the pool had more than one (DEST-ROUTE). Rows recorded before v15 have
    #    no account and fall back to the first connected pool account.
    fwds = await ab.db.run_async(ab.db.get_forwardings_for_listing, actual_id)
    del_senders: List[TelegramClient] = []
    for fc in list(ab.forward_clients_ref):
        if fc and hasattr(fc, "is_connected") and fc.is_connected() and fc not in del_senders:
            del_senders.append(fc)
    if (
        ab.forward_client_ref
        and hasattr(ab.forward_client_ref, "is_connected")
        and ab.forward_client_ref.is_connected()
        and ab.forward_client_ref not in del_senders
    ):
        del_senders.append(ab.forward_client_ref)
    if (
        ab.user_client_ref
        and hasattr(ab.user_client_ref, "is_connected")
        and ab.user_client_ref.is_connected()
        and ab.user_client_ref not in del_senders
    ):
        del_senders.append(ab.user_client_ref)
    if hasattr(event, "client") and event.client and event.client not in del_senders:
        del_senders.append(event.client)

    deleted_count = 0
    for f in fwds:
        if f.get("status") != "forwarded":
            continue
        dest_chat = f.get("destination_chat_id")
        dest_msg_id = f.get("destination_message_id")
        if not dest_chat:
            continue
        row_sender = ab._forward_client_for_identity(f.get("forwarded_by"))
        if row_sender is not None and not getattr(row_sender, "is_connected", lambda: False)():
            row_sender = None
        if row_sender is None:
            row_sender = del_senders[0] if del_senders else None
        if row_sender is None:
            logger.warning(
                "No forwarder account available to delete the copy in %s for sold post #%s (sent by %r)",
                dest_chat,
                post_num,
                f.get("forwarded_by"),
            )
            continue
        to_peer = ab.db.to_peer_reference(dest_chat)
        if not dest_msg_id and hasattr(row_sender, "get_messages"):
            try:
                msgs = await row_sender.get_messages(to_peer, limit=25)
                for m in msgs:
                    fwd_header = getattr(m, "fwd_from", None)
                    if fwd_header and getattr(fwd_header, "channel_post", None) == published_msg_id:
                        dest_msg_id = getattr(m, "id", None)
                        break
            except Exception:
                pass
        if dest_msg_id:
            # The account that sent the copy goes first; if it cannot delete
            # (not author / no rights), fail over across the rest of the pool.
            candidates = [row_sender] + [c for c in del_senders if c is not row_sender]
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
                    if pts_count == 0 and len(candidates) > 1:
                        continue
                    deleted_count += 1
                    deleted_this = True
                    logger.info("Deleted forwarded msg %s from %s for sold post #%s", dest_msg_id, dest_chat, post_num)
                    break
                except Exception as del_err:
                    last_del_err = del_err
            if not deleted_this and last_del_err is not None:
                logger.warning("Could not delete forwarded msg %s from %s: %s", dest_msg_id, dest_chat, last_del_err)

    # 4. Mark listing as sold in DB & audit log
    await ab.db.run_async(ab.db.mark_listing_sold, actual_id)
    await ab.db.run_async(
        ab.db.record_audit,
        "sold",
        actual_id,
        actor_id=event.sender_id,
        detail=f"post #{post_num} marked sold (deleted from {deleted_count} destinations)",
    )

    # 5. Admin confirmation
    done_text = ab.texts.SOLD_DONE.format(post=post_num, deleted=deleted_count)
    if hasattr(event, "answer"):
        try:
            await event.answer("🔴 Marked as SOLD", alert=False)
        except Exception:
            pass
    try:
        await event.reply(done_text, parse_mode="markdown")
    except Exception:
        await event.client.send_message(ab.ADMIN_USER_ID, done_text, parse_mode="markdown")


async def _activate_authenticated_forwarder(bot: TelegramClient) -> Optional[str]:
    """Save newly authenticated forwarder, register listeners/pool, and start auto-join."""
    import services.forwarders_manager as fwd_mgr

    acct = await fwd_mgr.save_and_activate_account(ab.ADMIN_USER_ID)
    if not acct:
        return None
    new_cl = acct["client"]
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
    from services.rich_messages import clip, paragraph, screen, table

    body = []
    for p in rows:
        src = ab._pretty_source(p.get("supplier_username"), p.get("supplier_display_name"))
        if not src or src == "?":
            src = (p.get("platform_name") or p.get("game_name") or "Source").title()
        body.append(
            [
                f"#{p['post_number']}" if p.get("post_number") is not None else p.get("id"),
                clip(src, 14),
                clip((p.get("platform_name") or "").title(), 10),
                # Ball only: "🟢 Published" squeezed the last column
                # off a phone screen. Buttons below carry the detail.
                "⚪" if p.get("status") == "sold" else "🟢",
            ]
        )
    footer = ""
    if total is not None:
        _, _, page_count, _, _ = ab._page_window(max(int(total), len(rows)), page)
        footer = ab._page_footer(page, page_count)
    return screen(
        "🟢 Published",
        table(["#", "Source", "Platform", ""], body)
        if body
        else paragraph("Nothing published yet."),
        paragraph(footer),
    )


def _skipped_rich(skips: List[dict], page: int = 0, total: Optional[int] = None) -> str:
    from services.rich_messages import clip, paragraph, screen, table

    body = [
        [
            clip((k.get("reason") or "unknown").replace("_", " "), 16),
            clip(
                ab._pretty_source(k.get("channel_username"), k.get("display_name"))
                or "?",
                14,
            ),
            _relative_time(k.get("timestamp")),
        ]
        for k in skips
    ]
    footer = ""
    if total is not None:
        _, _, page_count, _, _ = ab._page_window(max(int(total), len(skips)), page)
        footer = ab._page_footer(page, page_count)
    return screen(
        "🔴 Skipped",
        table(["Reason", "Source", "Age"], body)
        if body
        else paragraph("Nothing skipped."),
        paragraph(footer),
        paragraph("Tap a row button below to re-review."),
    )
