"""Telegram native chat picker (request_chat) for Add Source/Destination/Main.

Reply-keyboard buttons using Telethon raw InputButtonTypeRequestPeer:
Telegram lists the admin's own channels/groups; tapping one shares it
back to the bot as a MessageActionRequestedPeerSentMe service message. For destinations
the picker asks for bot administrator rights (post/edit/delete) so the
bot becomes admin on pick. Manual typing stays available in the same
wizard step; if the picker cannot be sent, callers fall back to the
old manual prompt.
"""

from typing import Optional

from telethon.tl.types import (
    ChatAdminRights,
    InputButtonTypeRequestPeer,
    KeyboardButton,
    KeyboardButtonRow,
    ButtonTypeDefault,
    ReplyKeyboardMarkup,
    RequestPeerTypeBroadcast,
    RequestPeerTypeChat,
)

# button_id encodes purpose + kind: 1x source, 2x destination, 3x main;
# x=1 channel, x=2 group.
PURPOSES = {"source": 10, "destination": 20, "main": 30}
MANUAL_LABEL = "✍️ Type manually"
CANCEL_LABEL = "❌ Cancel"


def purpose_for_button(button_id) -> Optional[str]:
    try:
        base = (int(button_id) // 10) * 10
    except (TypeError, ValueError):
        return None
    for name, code in PURPOSES.items():
        if code == base:
            return name
    return None


def _bot_rights(channel: bool) -> ChatAdminRights:
    # post/edit rights exist for channels only; asking for them on a group
    # makes Telegram reject the whole keyboard (old manual prompt showed).
    if channel:
        return ChatAdminRights(
            post_messages=True, edit_messages=True, delete_messages=True
        )
    return ChatAdminRights(delete_messages=True, pin_messages=True)


def _user_rights(channel: bool) -> ChatAdminRights:
    # Picker only lists chats where the admin can promote the bot.
    if channel:
        return ChatAdminRights(post_messages=True, add_admins=True)
    return ChatAdminRights(add_admins=True)


def picker_keyboard(purpose: str, admin_rights: bool = True) -> ReplyKeyboardMarkup:
    base = PURPOSES[purpose]
    needs_admin = admin_rights and purpose in ("destination", "main")
    channel_type = RequestPeerTypeBroadcast(
        user_admin_rights=_user_rights(True) if needs_admin else None,
        bot_admin_rights=_bot_rights(True) if needs_admin else None,
    )
    group_type = RequestPeerTypeChat(
        user_admin_rights=_user_rights(False) if needs_admin else None,
        bot_admin_rights=_bot_rights(False) if needs_admin else None,
    )
    return ReplyKeyboardMarkup(
        rows=[
            KeyboardButtonRow(
                buttons=[
                    KeyboardButton(
                        text="📢 Choose Channel",
                        type=InputButtonTypeRequestPeer(
                            button_id=base + 1,
                            peer_type=channel_type,
                            max_quantity=1,
                            name_requested=True,
                            username_requested=True,
                        ),
                    ),
                    KeyboardButton(
                        text="👥 Choose Group",
                        type=InputButtonTypeRequestPeer(
                            button_id=base + 2,
                            peer_type=group_type,
                            max_quantity=1,
                            name_requested=True,
                            username_requested=True,
                        ),
                    ),
                ]
            ),
            KeyboardButtonRow(
                buttons=[
                    KeyboardButton(text=MANUAL_LABEL, type=ButtonTypeDefault()),
                    KeyboardButton(text=CANCEL_LABEL, type=ButtonTypeDefault()),
                ]
            ),
        ],
        resize=True,
        single_use=True,
    )


def parse_shared_peer(action) -> Optional[dict]:
    """RequestedPeerSentMe action -> {purpose, raw_id, title, username, is_channel}."""
    purpose = purpose_for_button(getattr(action, "button_id", None))
    peers = getattr(action, "peers", None) or []
    if not purpose or not peers:
        return None
    peer = peers[0]
    raw_id = getattr(peer, "channel_id", None)
    is_channel = raw_id is not None
    if raw_id is None:
        raw_id = getattr(peer, "chat_id", None)
    if raw_id is None:
        return None
    return {
        "purpose": purpose,
        "raw_id": int(raw_id),
        "title": getattr(peer, "title", None) or "",
        "username": (getattr(peer, "username", None) or "").lstrip("@") or None,
        "is_channel": is_channel,
    }
