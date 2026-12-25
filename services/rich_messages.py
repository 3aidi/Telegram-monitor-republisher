"""Telegram Rich Messages (Bot API 10.1) table screens via raw Bot API HTTP.

Telethon has no sendRichMessage, so table screens go through
api.telegram.org with BOT_TOKEN (httpx is already a dependency).
Every call returns False/None on any failure; callers fall back to the
existing Telethon text screen, so a rich failure never breaks a screen.
"""

import html
import logging
import os
from typing import Optional, Sequence

logger = logging.getLogger("admin_bot")

_API = "https://api.telegram.org/bot{token}/{method}"


def esc(value) -> str:
    return html.escape("" if value is None else str(value), quote=False)


def clip(value, limit: int) -> str:
    """Truncate a table cell so columns fit a phone screen.

    Rich tables size columns to content; one long source name squeezes
    the last column off-screen (Published status wrapped as "Pu/d").
    """
    text = "" if value is None else str(value)
    if len(text) <= limit:
        return text
    return text[: max(limit - 1, 1)].rstrip() + "…"


class Raw(str):
    """Pre-built rich HTML cell content (e.g. a link); not escaped."""


def link(text, url) -> Raw:
    """Clickable cell text. Rich HTML allows inline <a href> in table
    cells; without a URL the text stays plain."""
    if not url:
        return Raw(esc(text))
    return Raw(f'<a href="{html.escape(str(url), quote=True)}">{esc(text)}</a>')


def _cell(c) -> str:
    return str(c) if isinstance(c, Raw) else esc(c)


def table(headers: Sequence, rows: Sequence[Sequence]) -> str:
    """Bordered striped table; cells escaped unless Raw/link()."""
    head = "".join(f"<th>{esc(h)}</th>" for h in headers)
    body = "".join(
        "<tr>" + "".join(f"<td>{_cell(c)}</td>" for c in row) + "</tr>"
        for row in rows
    )
    return f"<table bordered striped><tr>{head}</tr>{body}</table>"


def screen(title: str, *blocks: str) -> str:
    return f"<h2>{esc(title)}</h2>" + "".join(b for b in blocks if b)


def details(summary: str, *blocks: str) -> str:
    return (
        f"<details><summary>{esc(summary)}</summary>"
        + "".join(b for b in blocks if b)
        + "</details>"
    )


def paragraph(text: str) -> str:
    return f"<p>{esc(text)}</p>" if text else ""


def buttons_to_reply_markup(buttons) -> Optional[dict]:
    """Convert Telethon inline buttons to Bot API reply_markup.

    Returns None when any button cannot be represented (reply keyboards,
    switch-inline, etc.) so the caller falls back to the text screen.
    Colours (primary/success/danger) and URL/callback buttons are kept.
    """
    if not buttons:
        return {}
    keyboard = []
    for row in buttons:
        out_row = []
        for btn in row if isinstance(row, (list, tuple)) else [row]:
            text = getattr(btn, "text", None)
            btype = getattr(btn, "type", None)
            if not text or btype is None:
                return None
            item = {"text": text}
            data = getattr(btype, "data", None)
            url = getattr(btype, "url", None)
            if data:
                item["callback_data"] = (
                    data.decode("utf-8", "replace")
                    if isinstance(data, (bytes, bytearray))
                    else str(data)
                )
            elif url:
                item["url"] = url
            else:
                return None
            style = getattr(btn, "style", None)
            for flag, name in (
                ("bg_primary", "primary"),
                ("bg_success", "success"),
                ("bg_danger", "danger"),
            ):
                if style is not None and getattr(style, flag, None):
                    item["style"] = name
                    break
            out_row.append(item)
        if out_row:
            keyboard.append(out_row)
    return {"inline_keyboard": keyboard}


async def _call(method: str, payload: dict, token: Optional[str] = None):
    token = token if token is not None else os.environ.get("BOT_TOKEN", "")
    if not token:
        return None
    try:
        import httpx

        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.post(
                _API.format(token=token, method=method), json=payload
            )
        data = resp.json()
        if resp.status_code == 200 and data.get("ok"):
            return data.get("result") or {}
        logger.info("Rich message %s rejected: %s", method, data.get("description"))
    except Exception:
        logger.info("Rich message %s failed", method, exc_info=True)
    return None


async def send_rich(chat_id, rich_html: str, buttons=None) -> Optional[int]:
    markup = buttons_to_reply_markup(buttons)
    if markup is None or not rich_html:
        return None
    payload = {"chat_id": chat_id, "rich_message": {"html": rich_html}}
    if markup:
        payload["reply_markup"] = markup
    result = await _call("sendRichMessage", payload)
    return result.get("message_id") if result else None


async def edit_rich(chat_id, message_id, rich_html: str, buttons=None) -> bool:
    markup = buttons_to_reply_markup(buttons)
    if markup is None or not rich_html or not message_id:
        return False
    payload = {
        "chat_id": chat_id,
        "message_id": message_id,
        "rich_message": {"html": rich_html},
    }
    if markup:
        payload["reply_markup"] = markup
    return await _call("editMessageText", payload) is not None
