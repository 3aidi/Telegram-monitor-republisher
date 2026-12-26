"""Header capture and wizard plain-text input handlers."""

import logging

from telethon import Button, events
from telethon.tl.types import (
    MessageActionRequestedPeer,
    MessageActionRequestedPeerSentMe,
    MessageService,
    PeerUser,
    UpdateNewChannelMessage,
    UpdateNewMessage,
)

import admin_bot as ab

logger = logging.getLogger("admin_bot")


class _SharedPeerEvent:
    """Minimal event shim so _handle_shared_peer can reply to a picker pick.

    The pick arrives as a raw service-message update, not a NewMessage
    event, so there is no event.reply to reuse; route replies to the
    admin chat through the bot client instead.
    """

    def __init__(self, bot, message):
        self.client = bot
        self.message = message
        self.sender_id = ab.ADMIN_USER_ID

    async def reply(self, text, **kwargs):
        return await self.client.send_message(ab.ADMIN_USER_ID, text, **kwargs)


def _shared_peer_sender_id(message):
    for peer in (getattr(message, "from_id", None), getattr(message, "peer_id", None)):
        if isinstance(peer, PeerUser):
            return peer.user_id
    return None


def register(bot, check_admin):
    @bot.on(events.Raw(types=(UpdateNewMessage, UpdateNewChannelMessage)))
    async def handle_chat_picker_pick(update):
        """Native chat-picker selection (Add Source/Destination/Main).

        Telegram delivers the pick to the BOT as a MessageService carrying
        MessageActionRequestedPeerSentMe (the plain MessageActionRequestedPeer
        variant is what the *user's* client sees in their own chat; checking
        only that class made every live pick fall through silently — PR #54).
        Telethon's NewMessage builder drops
        MessageService updates outright ("We don't care about
        MessageService's here") and ChatAction does not cover this
        action either, so this must listen to the raw update — the old
        NewMessage branch never fired and picks vanished silently.
        """
        message = getattr(update, "message", None)
        if not isinstance(message, MessageService):
            return
        action = getattr(message, "action", None)
        if not isinstance(
            action, (MessageActionRequestedPeerSentMe, MessageActionRequestedPeer)
        ):
            return
        logger.info(
            "Chat-picker pick received: action=%s button_id=%s sender=%s out=%s",
            type(action).__name__, getattr(action, "button_id", None),
            _shared_peer_sender_id(message), getattr(message, "out", None),
        )
        if getattr(message, "out", False):
            return
        if _shared_peer_sender_id(message) != ab.ADMIN_USER_ID:
            logger.warning(
                "Chat-picker pick from unauthorized sender %s ignored",
                _shared_peer_sender_id(message),
            )
            return
        from services.chat_picker import parse_shared_peer

        event = _SharedPeerEvent(bot, message)
        ab._wizard_state.pop(ab.ADMIN_USER_ID, None)
        shared = parse_shared_peer(action)
        if not shared:
            logger.warning(
                "Unparseable chat-picker pick: button_id=%s peers=%r",
                getattr(action, "button_id", None), getattr(action, "peers", None),
            )
            await event.reply(
                "⚠️ **Couldn't read that pick.** Please try Add again, "
                "or type the @username / link manually.",
                buttons=ab._home_keyboard(), parse_mode="markdown",
            )
            return
        try:
            await ab._handle_shared_peer(event, shared)
        except Exception:
            logger.exception(
                "Chat-picker pick failed (purpose=%s raw_id=%s)",
                shared.get("purpose"), shared.get("raw_id"),
            )
            await event.reply(
                "⚠️ **Something went wrong adding that chat.** "
                "It was not saved — please try again.",
                buttons=ab._home_keyboard(), parse_mode="markdown",
            )

    @bot.on(events.NewMessage())
    async def handle_header_capture(event):
        """Capture the admin's custom emoji as a new header.

        Armed by the ➕ Add Header row in the /headers list (the "addheader" step
        name is the internal state key, not a command — there is no /addheader).

        Registered ABOVE the generic wizard fallback on purpose: Telethon calls
        EVERY matching handler in registration order rather than stopping at the
        first, so this must claim the message before handle_wizard_input can
        interpret it. Claiming = popping the wizard state, which makes the
        fallback's `if not state: return` bail out on the very same message.

        On any validation failure the state is ALSO popped: a mis-sent message
        must not leave the bot silently waiting for the next one, which the admin
        may have intended as something else entirely. Each rejection still ships
        the header-list buttons so there is always a way back or a retry.
        """
        if not await check_admin(event):
            return
        state = ab._wizard_state.get(ab.ADMIN_USER_ID)
        if not state or state.get("step") != "addheader":
            return
        # Consumed regardless of the outcome — see the docstring.
        ab._wizard_state.pop(ab.ADMIN_USER_ID, None)
        if (getattr(event, "text", "") or "").strip() == "/cancel":
            await event.reply(
                ab.texts.CANCELLED, buttons=ab._headers_buttons(ab.db.list_headers()),
                parse_mode="markdown",
            )
            return

        message = getattr(event, "message", None)
        spans = ab._custom_emoji_spans(message)
        # Footer for every rejection below: ➕ re-arms the capture, 🏠 gets out.
        retry_buttons = ab._headers_buttons(ab.db.list_headers())
        if not spans:
            await event.reply(
                ab.texts.HEADER_NO_EMOJI,
                buttons=retry_buttons,
                parse_mode="markdown",
            )
            return
        if len(spans) != ab.HEADER_EMOJI_COUNT:
            await event.reply(
                ab.texts.HEADER_WRONG_COUNT.format(got=len(spans), need=ab.HEADER_EMOJI_COUNT),
                buttons=retry_buttons,
                parse_mode="markdown",
            )
            return
        # Any other text means this wasn't a bare header attempt (a pasted
        # sentence, a price, a link). Refuse rather than silently dropping it.
        stray = ab._non_emoji_residue(message, spans)
        if stray:
            await event.reply(
                ab.texts.HEADER_STRAY.format(stray=stray, need=ab.HEADER_EMOJI_COUNT),
                buttons=retry_buttons,
                parse_mode="markdown",
            )
            return

        emoji = [{"alt": s["alt"], "doc_id": s["doc_id"]} for s in spans]
        try:
            header_id = await ab.db.run_async(ab.db.add_header, emoji)
        except Exception:
            logger.exception("Failed to save a custom-emoji header")
            await event.reply(
                ab.texts.HEADER_SAVE_FAIL,
                buttons=retry_buttons,
            )
            return

        logger.info(
            "Saved header #%s: %s", header_id, "".join(p["alt"] for p in emoji)
        )
        await ab.db.run_async(
            ab.db.record_audit,
            "header_added",
            None,
            actor_id=ab.ADMIN_USER_ID,
            detail=f"header #{header_id} ({len(emoji)} emoji)",
        )
        saved = ab.db.list_headers()
        text, entities = ab._headers_menu_payload(saved, prefix_note=ab.texts.HEADER_SAVED.format(n=len(saved)))
        buttons = ab._headers_buttons(saved)
        if entities:
            try:
                await event.reply(text, buttons=buttons, formatting_entities=entities)
                return
            except Exception:
                pass
        await event.reply(
            text,
            buttons=buttons,
            parse_mode="markdown",
        )

    @bot.on(events.NewMessage())
    async def handle_wizard_input(event):
        """Fallback: complete the Add Source wizard by plain-text reply
        or by forwarding a message from the channel."""
        if not await check_admin(event):
            return
        state = ab._wizard_state.get(ab.ADMIN_USER_ID)

        # Native chat-picker picks are service messages; NewMessage never
        # delivers them. They are handled by handle_chat_picker_pick above.

        fwd = (
            getattr(event.message, "fwd_from", None)
            if getattr(event, "message", None)
            else None
        )
        if state and state.get("step") == "add" and fwd is not None:
            ab._wizard_state.pop(ab.ADMIN_USER_ID, None)
            await ab._run_add_supplier_flow(event, None, fwd=fwd)
            return

        if state and state.get("step") == "adddest" and fwd is not None:
            ab._wizard_state.pop(ab.ADMIN_USER_ID, None)
            await ab._run_add_destination_flow(event, None, fwd=fwd)
            return

        if state and state.get("step") == "set_main_channel" and fwd is not None:
            ab._wizard_state.pop(ab.ADMIN_USER_ID, None)
            await ab._run_set_main_channel_flow(event, None, fwd=fwd)
            return

        text = event.text
        if not text:
            return
        text = text.strip()
        from services.chat_picker import CANCEL_LABEL, MANUAL_LABEL

        if state and state.get("picker") and text == MANUAL_LABEL:
            await event.reply(
                "✍️ Type the @username, link, or ID:",
                buttons=ab._home_keyboard(),
            )
            return
        if state and state.get("picker") and text == CANCEL_LABEL:
            ab._wizard_state.pop(ab.ADMIN_USER_ID, None)
            await event.reply(
                ab.texts.CANCELLED + "\n\n" + ab._home_text(),
                buttons=ab._home_inline_keyboard(), parse_mode="html",
            )
            return
        if text == "/cancel":
            ab._wizard_state.pop(ab.ADMIN_USER_ID, None)
            return
        if text.startswith("/"):
            return
        # Menu taps must not be swallowed while a wizard is waiting.
        # HEADERS_BTN is still listed even though no button carries it any more:
        # it costs nothing, and if the label is ever re-added to a keyboard the
        # allowlist must already be covering it.
        if text.startswith(("🟡 Pending", "⏳ Pending")) or text in (
                    "📊 Status", "📋 Sources", ab.DESTINATIONS_BTN,
                    "⏸ All Stop", "▶ All Start", "🟡 Pause", "⏸ Pause", "▶ Resume", "❓ Help",
                    "🟢 Published", "✅ Published", "🔴 Skipped", "🚫 Skipped", "🏠 Home", "👥 Forwarders",
                    "⚙️ Settings", "💤 I'm Asleep", "☀️ I'm Awake",
                    "💤 Sleep", "☀️ Wake", ab.HEADERS_BTN):
            ab._wizard_state.pop(ab.ADMIN_USER_ID, None)
            return

        if not state:
            return
        prompt_message_id = state.get("prompt_message_id")
        ab._wizard_state.pop(ab.ADMIN_USER_ID, None)

        # Login codes and 2FA passwords must not stay in the chat history:
        # delete the message that carried the secret as soon as we have it.
        if state["step"] in ("add_fwd_code", "add_fwd_password"):
            try:
                await event.delete()
            except Exception:
                logger.warning("Could not delete the message carrying a login secret", exc_info=True)

        if state["step"] == "add":
            await ab._run_add_supplier_flow(event, text)
            return

        # WIZ-1: while the "Add anyway?" confirmation is up, a typed reply is the
        # admin correcting the reference — retry the resolution with it instead
        # of swallowing the message and dropping the wizard silently.
        if state["step"] == "add_confirm_unresolved":
            await ab._run_add_supplier_flow(event, text)
            return

        if state["step"] == "adddest_confirm_unresolved":
            await ab._run_add_destination_flow(event, text)
            return

        if state["step"] == "dest_set_link":
            did = state.get("dest_id")
            dest_name = state.get("dest_name", "Destination")
            import services.forwarders_manager as fwd_mgr
            inv_hash = fwd_mgr.parse_invite_hash(text)
            if not inv_hash:
                await event.reply(
                    "⚠️ **Invalid invite link format**.\n\n"
                    "Please provide a valid Telegram invite link like `https://t.me/+AbCdEf` or `https://t.me/joinchat/...`.\n"
                    "Or tap /destinations to exit.",
                    parse_mode="markdown",
                )
                return

            # Bind the link to THIS destination (F29): verify which chat
            # it opens before saving. A link to a different group is
            # rejected outright; an unverifiable one is saved bound to
            # this row and re-verified at join time (mismatch = refused
            # + cleared there). The full link never enters the audit log.
            dest_row = ab.db.get_destination_by_id(did) or {}
            dest_chat_id = str(dest_row.get("chat_id") or "")
            bound_peer_id = None
            verified = False
            from telethon.tl.functions.messages import CheckChatInviteRequest
            from telethon.tl.types import ChatInviteAlready

            check_clients = [
                c for c in [*ab.forward_clients_ref, ab.user_client_ref]
                if c and hasattr(c, "is_connected") and c.is_connected()
            ]
            for cl in check_clients:
                try:
                    check = await cl(CheckChatInviteRequest(inv_hash))
                except Exception:
                    continue
                if isinstance(check, ChatInviteAlready):
                    peer_id = ab.db.normalize_peer_id(check.chat)
                    if not fwd_mgr._invite_peer_matches(
                        dest_chat_id, peer_id, check.chat
                    ):
                        await event.reply(
                            "⚠️ **Invite link rejected:** it opens a "
                            "different chat than this destination. Send "
                            "the invite link for this group.",
                            parse_mode="markdown",
                        )
                        return
                    bound_peer_id = peer_id
                    verified = True
                break

            await ab.db.run_async(
                ab.db.set_destination_invite_link,
                did, text.strip(),
                bound_peer_id=bound_peer_id, verified=verified,
            )
            await ab.db.run_async(
                ab.db.record_audit,
                "destination_link_updated",
                None,
                actor_id=ab.ADMIN_USER_ID,
                # Never put the invite link itself in the audit log.
                detail=f"id={did} invite link updated (bound, "
                       f"verified={verified})",
            )

            # Join through the classified engine: verified membership,
            # wrong-chat rejection, pending != joined, restriction stops.
            # The bound invite is re-verified by that join (expected peer);
            # a wrong-chat outcome clears the stored link.
            dest_row = ab.db.get_destination_by_id(did) or {
                "id": did, "chat_id": dest_chat_id, "title": dest_name,
            }
            dest_row = dict(dest_row, invite_link=text.strip())
            outcomes = await fwd_mgr.join_destination_for_all_accounts(
                dest_row, list(ab.forward_clients_ref),
                user_client=ab.user_client_ref,
            )
            details = [d for o in outcomes for _t, d in o.get("details", [])]
            if any("wrong_chat" in str(d) for d in details):
                await ab.db.run_async(ab.db.clear_destination_invite_link, did)
                verified = False
            elif not verified and any(o.get("joined") for o in outcomes):
                await ab.db.run_async(
                    ab.db.set_destination_invite_link,
                    did, text.strip(),
                    bound_peer_id=dest_row.get("peer_id") or bound_peer_id,
                    verified=True,
                )
                verified = True
            await event.reply(
                f"✅ **Invite Link Saved for {dest_name}!**\n"
                f"• Bound to this destination"
                f"{' (verified)' if verified else ' (verified at join)'}\n\n"
                f"{fwd_mgr.format_join_report(outcomes)}",
                parse_mode="markdown",
            )
            refreshed = ab.db.get_destination_by_id(did, with_health=True)
            if refreshed:
                await ab._edit_destination_menu(event, refreshed)
            return

        if state["step"] == "add_fwd_phone":
            import services.forwarders_manager as fwd_mgr
            wait_msg = await event.reply("Connecting...")
            ok, msg, code_hash = await fwd_mgr.start_login_flow(
                ab.ADMIN_USER_ID, text, ab.API_ID, ab.API_HASH
            )
            if not ok:
                await wait_msg.edit(
                    f"❌ {msg}\n\nEnter phone number (+1234567890):",
                    buttons=[[Button.inline(ab.texts.BTN_CANCEL_X, data="wiz:cancel")]],
                )
                ab._wizard_state[ab.ADMIN_USER_ID] = {"step": "add_fwd_phone"}
                return

            ab._wizard_state[ab.ADMIN_USER_ID] = {"step": "add_fwd_code"}
            if msg == "APP":
                dest_text = "📲 Telegram sent a verification code to your **Telegram app** (look in the chat from official 'Telegram')."
            elif msg == "SMS":
                dest_text = "📩 Telegram sent a verification code via **SMS** to your phone."
            else:
                dest_text = "📞 Telegram is delivering your verification code."

            await wait_msg.edit(
                f"{dest_text}\n\nEnter code sent to Telegram:\n(Example: 1 2 3 4 5)",
                buttons=[
                    [Button.inline("📩 Resend via SMS", data="fwdadd:resendsms")],
                    [Button.inline(ab.texts.BTN_CANCEL_X, data="wiz:cancel")],
                ],
                parse_mode="markdown",
            )
            return

        if state["step"] == "add_fwd_code":
            import services.forwarders_manager as fwd_mgr
            wait_msg = await event.reply("Verifying...")
            ok, status, client = await fwd_mgr.submit_login_code(ab.ADMIN_USER_ID, text)
            if status == "2FA_REQUIRED":
                ab._wizard_state[ab.ADMIN_USER_ID] = {"step": "add_fwd_password"}
                await wait_msg.edit(
                    "Enter 2FA password:",
                    buttons=[[Button.inline(ab.texts.BTN_CANCEL_X, data="wiz:cancel")]],
                )
                return
            if not ok:
                await wait_msg.edit(
                    f"❌ {status}\n\nEnter code sent to Telegram:",
                    buttons=[
                        [Button.inline("📩 Resend via SMS", data="fwdadd:resendsms")],
                        [Button.inline(ab.texts.BTN_CANCEL_X, data="wiz:cancel")],
                    ],
                )
                ab._wizard_state[ab.ADMIN_USER_ID] = {"step": "add_fwd_code"}
                return

            disp = await ab._activate_authenticated_forwarder(bot)
            if disp:
                await wait_msg.edit(
                    f"✅ Added forwarder: **{disp}**",
                    buttons=ab._home_keyboard(),
                    parse_mode="markdown",
                )
            else:
                await wait_msg.edit(
                    "❌ Account was not added (see the message above).",
                    buttons=ab._home_keyboard(),
                )
            return

        if state["step"] == "add_fwd_password":
            import services.forwarders_manager as fwd_mgr
            wait_msg = await event.reply("Verifying...")
            ok, status, client = await fwd_mgr.submit_login_2fa(ab.ADMIN_USER_ID, text)
            if not ok:
                await wait_msg.edit(
                    f"❌ {status}\n\nEnter 2FA password:",
                    buttons=[[Button.inline(ab.texts.BTN_CANCEL_X, data="wiz:cancel")]],
                )
                ab._wizard_state[ab.ADMIN_USER_ID] = {"step": "add_fwd_password"}
                return

            disp = await ab._activate_authenticated_forwarder(bot)
            if disp:
                await wait_msg.edit(
                    f"✅ Added forwarder: **{disp}**",
                    buttons=ab._home_keyboard(),
                    parse_mode="markdown",
                )
            else:
                await wait_msg.edit(
                    "❌ Account was not added (see the message above).",
                    buttons=ab._home_keyboard(),
                )
            return

        if state["step"] == "adddest":
            await ab._run_add_destination_flow(event, text)
            return

        if state["step"] == "set_main_channel":
            await ab._run_set_main_channel_flow(event, text)
            return

        if state["step"] == "edit":
            listing_id = state.get("listing_id")
            listing = ab.db.get_listing_by_id(listing_id)
            if not listing:
                await event.reply(ab.texts.NOT_FOUND_LISTING, buttons=ab._home_keyboard())
                return
            if not ab.listing_is_editable(listing["status"]):
                ab._drafts.pop(listing_id, None)
                await event.reply(
                    ab.texts.EDIT_LOCKED.format(id=listing_id, status=listing['status']),
                    buttons=ab._home_keyboard(),
                )
                return
            draft = text
            ab._drafts[listing_id] = draft
            try:
                preview_text = await ab._build_preview_text(ab._listing_with_draft(listing, draft))
            except Exception:
                logger.exception("Could not build draft preview for listing #%s", listing_id)
                await event.reply(
                    ab.texts.EDIT_PREVIEW_FAIL,
                    buttons=ab._home_keyboard(),
                )
                return
            # The "send your draft" prompt is spent — delete it so the chat shows
            # only the draft preview, then the Approve/Edit buttons on it.
            if prompt_message_id:
                try:
                    await bot.delete_messages(ab.ADMIN_USER_ID, [prompt_message_id])
                except Exception:
                    pass
            await event.reply(
                ab.texts.DRAFT.format(id=listing_id, price_note="", text=preview_text),
                buttons=ab._listing_action_buttons(listing),
                parse_mode="markdown",
            )
            return

        if state["step"] == "post_search":
            if not text.isdigit():
                await event.reply(
                    ab.texts.POST_NOT_NUMBER.format(text=text),
                    buttons=ab._home_keyboard(),
                    parse_mode="markdown",
                )
                return
            post = ab.db.get_post_by_number(int(text))
            if not post:
                await event.reply(
                    ab.texts.POST_NOT_FOUND.format(text=text),
                    buttons=ab._home_keyboard(),
                    parse_mode="markdown",
                )
                return
            if prompt_message_id:
                try:
                    await bot.delete_messages(ab.ADMIN_USER_ID, [prompt_message_id])
                except Exception:
                    pass
            card, buttons = ab._post_card(post)
            await event.reply(card, buttons=buttons, parse_mode="markdown")
            return
