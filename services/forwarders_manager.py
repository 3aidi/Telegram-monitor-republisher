"""Forwarders manager: multi-account pooling, in-bot authentication, and auto-joining.

Join engine rules (the anti-ban / honesty core):
- Every join attempt is classified. FloodWait / PEER_FLOOD /
  ChannelsTooMuch / unauthorized STOP the whole run for that account and
  persist a cooldown — never fall through to the next strategy or hammer
  the main account for help on top of a restriction.
- A join only counts when membership is verified: a pending join request
  is reported as pending, and landing in a different chat than the
  destination (stale invite, recycled username) is rejected and left.
- One join run per account at a time (per-account lock/queue), jittered
  pacing between joins, and a persisted daily join cap for new accounts.
- Dead stored invite links are cleared so they are not retried forever,
  and every destination ends in exactly one counted outcome.
"""

import asyncio
import logging
import os
import random
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from telethon import TelegramClient
from telethon.errors import (
    ApiIdInvalidError,
    AuthKeyUnregisteredError,
    ChannelsTooMuchError,
    FloodWaitError,
    InviteHashEmptyError,
    InviteHashExpiredError,
    InviteHashInvalidError,
    InviteRequestSentError,
    PeerFloodError,
    PhoneCodeExpiredError,
    PhoneCodeInvalidError,
    PhoneNumberBannedError,
    PhoneNumberInvalidError,
    PhoneNumberUnoccupiedError,
    SendCodeUnavailableError,
    SessionExpiredError,
    SessionPasswordNeededError,
    SessionRevokedError,
    UserAlreadyParticipantError,
    UserChannelsTooMuchError,
    UserDeactivatedBanError,
    UserDeactivatedError,
)
from telethon.tl.functions.auth import ResendCodeRequest
from telethon.tl.functions.channels import InviteToChannelRequest, JoinChannelRequest
from telethon.tl.functions.messages import (
    AddChatUserRequest,
    CheckChatInviteRequest,
    ExportChatInviteRequest,
    ImportChatInviteRequest,
)

import storage.db as db
from core.config import secure_file_permissions

logger = logging.getLogger("forwarders_manager")

# In-flight login state for admin: admin_user_id -> dict
_in_flight_logins: Dict[int, dict] = {}
# Monotonic login generation per admin: a stale QR watcher from a superseded
# login must never clear, disconnect, or activate the newer login (F24).
_login_generations: Dict[int, int] = {}

MAIN_SESSION_NAME = "monitor_session"
PEER_FLOOD_COOLDOWN_SECONDS = int(
    os.environ.get("FORWARD_PEER_FLOOD_COOLDOWN_SECONDS", "21600") or 21600
)
CHANNELS_TOO_MUCH_COOLDOWN_SECONDS = 24 * 3600
# Daily join cap while an account is new to the pool (the highest ban-risk
# window is a fresh account joining every group back-to-back).
JOIN_DAILY_CAP_NEW = int(os.environ.get("FORWARD_JOIN_DAILY_CAP_NEW", "20") or 20)
JOIN_NEW_ACCOUNT_DAYS = int(os.environ.get("FORWARD_JOIN_NEW_ACCOUNT_DAYS", "7") or 7)


def _mask_phone(phone: Optional[str]) -> str:
    """Return a masked phone representation (+***7890) safe for logs."""
    digits = re.sub(r"\D", "", str(phone or ""))
    if len(digits) >= 4:
        return f"+***{digits[-4:]}"
    return "[redacted]"


def session_name_of(client: Any) -> Optional[str]:
    """Stable session identity for a client (its Telethon session file)."""
    if client is None:
        return None
    try:
        filename = getattr(getattr(client, "session", None), "filename", None)
    except Exception:
        filename = None
    if filename:
        name = os.path.splitext(os.path.basename(str(filename)))[0]
        if name:
            return name
    for attr in ("session_name", "name"):
        try:
            value = getattr(client, attr, None)
        except Exception:
            value = None
        if isinstance(value, str) and value:
            return value
    return None


def normalize_phone_number(phone: str) -> Tuple[bool, str, Optional[str]]:
    """Sanitize and validate an international phone number string."""
    clean = re.sub(r"[^\d+]", "", (phone or "").strip())
    if clean.startswith("00"):
        clean = "+" + clean[2:]
    elif clean.startswith("0"):
        return False, "Phone number cannot start with '0'. Please include the international country code (e.g. +1 for USA, +44 for UK, +20 for Egypt, +961 for Lebanon).", None
    elif not clean.startswith("+"):
        clean = "+" + clean

    digits = re.sub(r"\D", "", clean)
    if len(digits) < 7:
        return False, "Invalid phone number format. Please include country code and at least 7 digits (e.g. +1234567890).", None
    return True, "OK", clean


async def _safe_disconnect(client: Any) -> None:
    try:
        await client.disconnect()
    except Exception:
        pass


def current_login_generation(admin_user_id: int) -> Optional[int]:
    entry = _in_flight_logins.get(admin_user_id)
    return entry.get("generation") if entry else None


def _next_login_generation(admin_user_id: int) -> int:
    gen = _login_generations.get(admin_user_id, 0) + 1
    _login_generations[admin_user_id] = gen
    return gen


def clear_in_flight_login(
    admin_user_id: int, generation: Optional[int] = None
) -> bool:
    """Drop an in-flight login. With ``generation``, only that exact login —
    a stale watcher must not disconnect a newer login in progress."""
    entry = _in_flight_logins.get(admin_user_id)
    if entry is None:
        return False
    if generation is not None and entry.get("generation") != generation:
        return False
    _in_flight_logins.pop(admin_user_id, None)
    if "client" in entry:
        try:
            cl = entry["client"]
            if hasattr(cl, "is_connected") and cl.is_connected():
                loop = asyncio.get_running_loop()
                loop.create_task(_safe_disconnect(cl))
        except Exception:
            pass
    return True


def create_forwarder_client(session_path: str, api_id: int, api_hash: str) -> TelegramClient:
    """Create a Telethon TelegramClient for forwarder accounts."""
    return TelegramClient(session_path, api_id, api_hash)


def next_forward_session_name(
    session_prefix: str = "forward_session", base_dir: str = "."
) -> str:
    """Allocate the next unused forwarder session base name."""
    existing_accounts = db.list_forward_accounts()
    existing_sessions = {a["session_name"] for a in existing_accounts}
    counter = 1
    session_name = f"{session_prefix}_{counter}"
    while (
        session_name in existing_sessions
        or os.path.exists(os.path.join(base_dir, f"{session_name}.session"))
    ):
        counter += 1
        session_name = f"{session_prefix}_{counter}"
    return session_name


async def start_login_flow(
    admin_user_id: int,
    phone: str,
    api_id: int,
    api_hash: str,
    session_prefix: str = "forward_session",
    base_dir: str = ".",
) -> Tuple[bool, str, Optional[str]]:
    """Initiate a Telethon client login for a new forwarder account."""
    valid, err_msg, clean_phone = normalize_phone_number(phone)
    if not valid or not clean_phone:
        return False, err_msg, None

    clear_in_flight_login(admin_user_id)
    generation = _next_login_generation(admin_user_id)

    session_name = next_forward_session_name(session_prefix=session_prefix, base_dir=base_dir)
    session_path = os.path.join(base_dir, session_name)
    client = create_forwarder_client(session_path, api_id, api_hash)
    try:
        await client.connect()
        secure_file_permissions(f"{session_path}.session")
        code_request = await client.send_code_request(clean_phone)

        delivery_type = "app"
        type_obj = getattr(code_request, "type", None)
        if type_obj and "sms" in type_obj.__class__.__name__.lower():
            delivery_type = "sms"
        elif type_obj and "call" in type_obj.__class__.__name__.lower():
            delivery_type = "call"

        _in_flight_logins[admin_user_id] = {
            "client": client,
            "phone": clean_phone,
            "phone_code_hash": code_request.phone_code_hash,
            "session_name": session_name,
            "session_path": session_path,
            "login_type": "phone",
            "delivery_type": delivery_type,
            "generation": generation,
        }
        msg = "APP" if delivery_type == "app" else ("SMS" if delivery_type == "sms" else "CALL")
        logger.info("Sent login code to %s (%s, session: %s)", _mask_phone(clean_phone), msg, session_name)
        return True, msg, code_request.phone_code_hash
    except PhoneNumberInvalidError:
        return False, "Invalid phone number. Check the country code and digits.", None
    except PhoneNumberBannedError:
        return False, "This phone number is banned by Telegram.", None
    except PhoneNumberUnoccupiedError:
        return False, "No Telegram account exists with this number.", None
    except FloodWaitError as exc:
        return False, f"Telegram rate limit: please wait {exc.seconds}s.", None
    except SendCodeUnavailableError:
        return False, "Telegram cannot deliver code to this number right now.", None
    except ApiIdInvalidError:
        return False, "Invalid API_ID or API_HASH in your configuration.", None
    except Exception as exc:
        logger.exception("Failed to send login code to %s", _mask_phone(clean_phone))
        try:
            await client.disconnect()
        except Exception:
            pass
        return False, f"Failed to send code: {exc}", None


async def resend_login_code(admin_user_id: int) -> Tuple[bool, str]:
    """Request code resend (preferring SMS) for an in-flight phone login."""
    entry = _in_flight_logins.get(admin_user_id)
    if not entry or "client" not in entry:
        return False, "No login in progress."
    client: TelegramClient = entry["client"]
    phone = entry.get("phone")
    phone_code_hash = entry.get("phone_code_hash")
    if not phone or not phone_code_hash:
        return False, "Login session expired or invalid."
    try:
        req = await client(ResendCodeRequest(phone_number=phone, phone_code_hash=phone_code_hash))
        entry["phone_code_hash"] = req.phone_code_hash
        return True, "Code resent via SMS/Telegram."
    except FloodWaitError as fwe:
        return False, f"Telegram rate limit: wait {fwe.seconds}s before resending."
    except SendCodeUnavailableError:
        return False, "SMS resend is not available for this number right now."
    except Exception as exc:
        return False, f"Resend failed: {exc}"


async def start_qr_login_flow(
    admin_user_id: int,
    api_id: int,
    api_hash: str,
    session_prefix: str = "forward_session",
    base_dir: str = ".",
) -> Tuple[bool, str, Optional[bytes]]:
    """Initiate a QR code login for a new forwarder account."""
    import io
    import qrcode

    clear_in_flight_login(admin_user_id)
    generation = _next_login_generation(admin_user_id)

    session_name = next_forward_session_name(session_prefix=session_prefix, base_dir=base_dir)
    session_path = os.path.join(base_dir, session_name)
    client = create_forwarder_client(session_path, api_id, api_hash)

    try:
        await client.connect()
        secure_file_permissions(f"{session_path}.session")
        qr_login = await client.qr_login()
        img = qrcode.make(qr_login.url)
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        png_bytes = buf.getvalue()

        _in_flight_logins[admin_user_id] = {
            "client": client,
            "qr_login": qr_login,
            "session_name": session_name,
            "session_path": session_path,
            "login_type": "qr",
            "generation": generation,
        }
        logger.info("Generated QR login for session: %s", session_name)
        return True, "QR generated", png_bytes
    except Exception as exc:
        logger.exception("Failed to initiate QR login")
        try:
            await client.disconnect()
        except Exception:
            pass
        return False, f"QR login failed: {exc}", None


async def wait_for_qr_login(
    admin_user_id: int,
    timeout: float = 120.0,
    generation: Optional[int] = None,
) -> Tuple[bool, str, Optional[TelegramClient]]:
    """Wait for admin to scan the QR code in their mobile Telegram app.

    Generation-guarded: if a newer login superseded this one while waiting,
    the stale watcher reports STALE and touches nothing of the new login.
    """
    entry = _in_flight_logins.get(admin_user_id)
    if not entry or "qr_login" not in entry:
        return False, "NO_LOGIN", None
    if generation is not None and entry.get("generation") != generation:
        return False, "STALE", None
    my_generation = entry.get("generation")

    qr_login = entry["qr_login"]
    client: TelegramClient = entry["client"]

    def _is_current() -> bool:
        current = _in_flight_logins.get(admin_user_id)
        return current is entry and current.get("generation") == my_generation

    try:
        await qr_login.wait(timeout=timeout)
    except SessionPasswordNeededError:
        if not _is_current():
            await _safe_disconnect(client)
            return False, "STALE", None
        logger.info("2FA password required after QR scan")
        return False, "2FA_REQUIRED", client
    except asyncio.TimeoutError:
        if not _is_current():
            return False, "STALE", None  # cancelled while waiting
        logger.info("QR login timed out")
        clear_in_flight_login(admin_user_id, generation=my_generation)
        return False, "EXPIRED", None
    except Exception as exc:
        logger.warning("QR login failed: %s", exc)
        clear_in_flight_login(admin_user_id, generation=my_generation)
        return False, f"Failed: {exc}", None
    if not _is_current():
        # Superseded while the scan completed: never activate the stale
        # account over the login the admin actually finished last.
        await _safe_disconnect(client)
        return False, "STALE", None
    logger.info("QR login scanned and approved successfully")
    return True, "SUCCESS", client


async def submit_login_code(
    admin_user_id: int,
    code: str,
) -> Tuple[bool, str, Optional[TelegramClient]]:
    """Submit verification code received by the user."""
    entry = _in_flight_logins.get(admin_user_id)
    if not entry:
        return False, "No login in progress. Please start by adding an account.", None

    clean_code = re.sub(r"\D", "", code.strip())
    if not clean_code or len(clean_code) < 4:
        return False, "Invalid code format. Enter the verification code (e.g. 1 2 3 4 5).", None

    client: TelegramClient = entry["client"]
    phone = entry.get("phone")
    phone_code_hash = entry.get("phone_code_hash")

    try:
        await client.sign_in(phone=phone, code=clean_code, phone_code_hash=phone_code_hash)
        if _in_flight_logins.get(admin_user_id) is not entry:
            await _safe_disconnect(client)
            return False, "STALE", None
        logger.info("Successfully signed in account %s", _mask_phone(phone))
        return True, "SUCCESS", client
    except SessionPasswordNeededError:
        if _in_flight_logins.get(admin_user_id) is not entry:
            await _safe_disconnect(client)
            return False, "STALE", None
        logger.info("2FA password required for account %s", _mask_phone(phone))
        return False, "2FA_REQUIRED", client
    except PhoneCodeExpiredError:
        return False, "The code has expired. Please try again.", None
    except PhoneCodeInvalidError:
        return False, "Incorrect code. Please try again.", None
    except FloodWaitError as exc:
        return False, f"Too many attempts: please wait {exc.seconds}s.", None
    except Exception as exc:
        logger.warning("Code verification failed for %s: %s", _mask_phone(phone), exc)
        return False, f"Verification failed: {exc}", None


async def submit_login_2fa(
    admin_user_id: int,
    password: str,
) -> Tuple[bool, str, Optional[TelegramClient]]:
    """Submit 2FA cloud password if enabled on the account."""
    entry = _in_flight_logins.get(admin_user_id)
    if not entry:
        return False, "No login in progress.", None

    client: TelegramClient = entry["client"]
    try:
        await client.sign_in(password=password.strip())
        if _in_flight_logins.get(admin_user_id) is not entry:
            await _safe_disconnect(client)
            return False, "STALE", None
        logger.info("Successfully authenticated 2FA for %s", _mask_phone(entry.get("phone")))
        return True, "SUCCESS", client
    except Exception as exc:
        logger.warning("2FA authentication failed: %s", exc)
        return False, f"Password incorrect: {exc}", None


async def save_and_activate_account(
    admin_user_id: int,
    generation: Optional[int] = None,
    main_user_id: Optional[int] = None,
) -> Optional[Dict[str, Any]]:
    """Save authenticated account to DB and clear in-flight state.

    Verifies the session is REALLY authorized (is_user_authorized + a real
    get_me identity) before registering it active, refuses the main account
    as a forwarder, and dedupes by Telegram user_id. Returns None when
    there is no (current) login, or ``{"error": ...}`` when the login
    completed but must not be activated.
    """
    entry = _in_flight_logins.get(admin_user_id)
    if not entry:
        return None
    if generation is not None and entry.get("generation") != generation:
        return None
    _in_flight_logins.pop(admin_user_id, None)

    client: TelegramClient = entry["client"]
    session_name = entry["session_name"]
    phone = entry.get("phone")

    authorized = None
    check = getattr(client, "is_user_authorized", None)
    if callable(check):
        try:
            authorized = bool(await check())
        except Exception:
            authorized = False
    me = None
    try:
        me = await client.get_me()
    except Exception:
        me = None
    if authorized is False or me is None or not getattr(me, "id", None):
        logger.warning(
            "Refusing to activate %s: session is not authorized", session_name
        )
        await _safe_disconnect(client)
        return {"error": "not_authorized", "session_name": session_name}

    user_id = int(me.id)
    if main_user_id and user_id == int(main_user_id):
        logger.warning("Refusing main account as forwarder (%s)", session_name)
        # Kill this duplicate credential; the main session itself is a
        # different session and is untouched.
        try:
            await client.log_out()
        except Exception:
            await _safe_disconnect(client)
        return {"error": "main_account", "session_name": session_name,
                "user_id": user_id}

    username = getattr(me, "username", None)
    first_name = getattr(me, "first_name", "") or ""
    last_name = getattr(me, "last_name", "") or ""
    full_name = f"{first_name} {last_name}".strip()
    if getattr(me, "phone", None):
        phone = me.phone
    display_name = full_name or (f"@{username}" if username else phone or session_name)

    previous = None
    try:
        previous = db.get_forward_account_by_user_id(user_id)
    except Exception:
        previous = None
    previous_session = (
        previous.get("session_name")
        if previous and previous.get("session_name") != session_name
        else None
    )
    account_id = db.add_forward_account(
        session_name=session_name,
        phone=phone,
        username=username,
        display_name=display_name,
        active=True,
        user_id=user_id,
        status="ok",
    )
    return {
        "id": account_id,
        "session_name": session_name,
        "phone": phone,
        "username": username,
        "display_name": display_name,
        "user_id": user_id,
        "previous_session_name": previous_session,
        "duplicate": bool(previous_session),
        "client": client,
    }


# ---------------------------------------------------------------------------
# Account health: probe / record / remove / pause
# ---------------------------------------------------------------------------

_UNAUTHORIZED_ERRORS = (
    AuthKeyUnregisteredError, SessionRevokedError, SessionExpiredError,
)
_DEAD_ERRORS = (UserDeactivatedError, UserDeactivatedBanError, PhoneNumberBannedError)


def classify_join_error(exc: BaseException) -> Tuple[str, int]:
    """Classify a join/account error: (kind, cooldown_seconds).

    Stop kinds (floodwait / peer_flood / channels_too_much / unauthorized /
    dead) must halt the run and cool the account down; invite_dead means
    the stored link is garbage to clear; pending means a join request is
    awaiting admin approval (NOT a join).
    """
    if isinstance(exc, UserAlreadyParticipantError):
        return "already", 0
    if isinstance(exc, InviteRequestSentError):
        return "pending", 0
    if isinstance(exc, FloodWaitError):
        return "floodwait", int(getattr(exc, "seconds", 60) or 60)
    if isinstance(exc, PeerFloodError):
        return "peer_flood", PEER_FLOOD_COOLDOWN_SECONDS
    if isinstance(exc, (ChannelsTooMuchError, UserChannelsTooMuchError)):
        return "channels_too_much", CHANNELS_TOO_MUCH_COOLDOWN_SECONDS
    if isinstance(
        exc, (InviteHashExpiredError, InviteHashInvalidError, InviteHashEmptyError)
    ):
        return "invite_dead", 0
    if isinstance(exc, _DEAD_ERRORS):
        return "dead", 0
    if isinstance(exc, _UNAUTHORIZED_ERRORS):
        return "unauthorized", 0
    return "other", 0


STOP_KINDS = ("floodwait", "peer_flood", "channels_too_much", "unauthorized", "dead")


def env_forward_sessions() -> List[str]:
    """Session names the environment will re-add on every restart."""
    names = [
        s.strip()
        for s in os.environ.get("FORWARD_SESSION_NAMES", "").split(",")
        if s.strip()
    ]
    single = os.environ.get("FORWARD_SESSION_NAME", "").strip()
    if single and single not in names:
        names.append(single)
    return names


def env_readd_warning(session_name: Optional[str]) -> Optional[str]:
    if session_name and session_name in env_forward_sessions():
        return (
            f"⚠️ `{session_name}` is in FORWARD_SESSION_NAMES in .env — it "
            "will be re-added on restart until you remove it from .env."
        )
    return None


async def probe_forward_account(
    client: Any,
    main_user_id: Optional[int] = None,
    seen_user_ids: Optional[set] = None,
) -> Dict[str, Any]:
    """Connected/authorized/identity probe for one forwarder client."""
    result: Dict[str, Any] = {
        "status": "ok", "user_id": None, "me": None, "reason": "",
        "connected": False, "authorized": None,
    }
    if client is None:
        result.update(status="offline", reason="no client")
        return result
    try:
        check = getattr(client, "is_connected", None)
        result["connected"] = bool(check()) if callable(check) else True
    except Exception:
        result["connected"] = False
    if not result["connected"]:
        result.update(status="offline", reason="disconnected")
        return result
    auth_check = getattr(client, "is_user_authorized", None)
    if callable(auth_check):
        try:
            result["authorized"] = bool(await auth_check())
        except Exception as exc:
            kind, _ = classify_join_error(exc)
            result["authorized"] = False
            result["status"] = "dead" if kind == "dead" else "unauthorized"
            result["reason"] = f"{type(exc).__name__}: {exc}"
            return result
        if not result["authorized"]:
            result.update(status="unauthorized", reason="session not authorized")
            return result
    try:
        me = await client.get_me()
    except Exception as exc:
        kind, _ = classify_join_error(exc)
        if kind in ("unauthorized", "dead"):
            result.update(status=kind, authorized=False,
                          reason=f"{type(exc).__name__}: {exc}")
        else:
            result.update(status="offline", reason=f"{type(exc).__name__}: {exc}")
        return result
    if me is None or not getattr(me, "id", None):
        result.update(status="unauthorized", authorized=False,
                      reason="get_me returned no identity")
        return result
    result["me"] = me
    result["user_id"] = int(me.id)
    result["authorized"] = True
    if main_user_id and result["user_id"] == int(main_user_id):
        result.update(status="rejected_main",
                      reason="this is the main account, not a forwarder")
    elif seen_user_ids is not None and result["user_id"] in seen_user_ids:
        result.update(status="duplicate",
                      reason="same Telegram account already in the pool")
    return result


async def check_and_record_account_health(
    client: Any,
    session_name: Optional[str] = None,
    bot_client: Optional[Any] = None,
    admin_user_id: Optional[int] = None,
    main_user_id: Optional[int] = None,
    seen_user_ids: Optional[set] = None,
) -> Dict[str, Any]:
    """Probe one account, persist status/identity, alert once per episode.

    The alert throttle is marked sent only after the DM succeeds.
    """
    session = session_name or session_name_of(client)
    probe = await probe_forward_account(
        client, main_user_id=main_user_id, seen_user_ids=seen_user_ids
    )
    try:
        import services.forwarding_health as forwarding_health

        forwarding_health.health.note_authorized(
            client, False if probe["status"] in ("unauthorized", "dead",
                                                 "rejected_main") else
            (True if probe["authorized"] else None)
        )
    except Exception:
        pass
    if session:
        record_status = probe["status"]
        if record_status == "ok":
            try:
                import services.forwarding_health as _fh

                if _fh.health.cooldown_remaining(client) > 0:
                    record_status = "restricted"
            except Exception:
                pass
        try:
            await db.run_async(
                db.set_forward_account_status,
                session, record_status,
                reason=probe["reason"] or None,
                user_id=probe["user_id"],
            )
        except Exception:
            logger.debug("Could not persist account status for %s", session,
                         exc_info=True)
    if probe["status"] in ("unauthorized", "dead", "rejected_main", "duplicate"):
        logger.warning(
            "Forwarder account %s is %s (%s)", session, probe["status"],
            probe["reason"],
        )
        if bot_client and admin_user_id:
            import services.forwarding_health as forwarding_health

            key = f"account_health:{session}:{probe['status']}"
            health = forwarding_health.health
            if health.alert_due(key):
                health.note_alert_attempt(key)
                try:
                    await bot_client.send_message(
                        admin_user_id,
                        f"⚠️ Forwarder account `{session}` is "
                        f"**{probe['status']}**: {probe['reason']}. "
                        "It is out of the forwarding pool until fixed "
                        "(re-add it in Forwarders).",
                        parse_mode="markdown",
                    )
                    health.mark_alert_sent(key, 6 * 3600)
                except Exception:
                    logger.exception("Failed to DM account-health alert %s", key)
    return probe


# Paused clients stay connected (but out of every pool) so Resume can put
# the same client back without a restart or a fresh login.
_paused_clients: Dict[str, Any] = {}


def register_paused_client(session_name: str, client: Any) -> None:
    if session_name and client is not None:
        _paused_clients[session_name] = client


def pop_paused_client(session_name: str) -> Optional[Any]:
    return _paused_clients.pop(session_name, None)


def peek_paused_client(session_name: str) -> Optional[Any]:
    return _paused_clients.get(session_name)


# Per-account join lock/queue + task registry (cancel on remove/pause).
_join_locks: Dict[str, Tuple[asyncio.Lock, Any]] = {}
_join_tasks: Dict[str, set] = {}
_main_assist_lock: Optional[Tuple[asyncio.Lock, Any]] = None


def _join_key(client: Any) -> str:
    return session_name_of(client) or f"client:{id(client)}"


def _lock_for_key(key: str) -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    entry = _join_locks.get(key)
    if entry is None or (entry[1] is not loop and not entry[0].locked()):
        entry = (asyncio.Lock(), loop)
        _join_locks[key] = entry
    return entry[0]


def _get_main_assist_lock() -> asyncio.Lock:
    """Serialize main-account assists: parallel join runs must never make
    the main account invite/export in several groups at once."""
    global _main_assist_lock
    loop = asyncio.get_running_loop()
    if _main_assist_lock is None or (
        _main_assist_lock[1] is not loop and not _main_assist_lock[0].locked()
    ):
        _main_assist_lock = (asyncio.Lock(), loop)
    return _main_assist_lock[0]


def cancel_join_tasks(session_or_client: Any) -> int:
    """Cancel queued/running join runs for one account. Returns count."""
    key = (
        session_or_client
        if isinstance(session_or_client, str)
        else _join_key(session_or_client)
    )
    current = None
    try:
        current = asyncio.current_task()
    except RuntimeError:
        pass
    cancelled = 0
    for task in list(_join_tasks.get(key, ())):
        if task is not current and not task.done():
            task.cancel()
            cancelled += 1
    return cancelled


async def remove_forward_account_session(
    client: Optional[Any],
    session_name: str,
    base_dir: str = ".",
) -> Dict[str, Any]:
    """Real removal: cancel join work, log_out, delete session files.

    Returns an honest report dict; the caller deletes the DB row and shows
    the env re-add warning when present.
    """
    report: Dict[str, Any] = {
        "logged_out": False,
        "session_files_deleted": [],
        "join_tasks_cancelled": cancel_join_tasks(session_name),
        "env_warning": env_readd_warning(session_name),
        "errors": [],
    }
    _paused_clients.pop(session_name, None)
    if client is not None:
        log_out = getattr(client, "log_out", None)
        if callable(log_out):
            try:
                await log_out()
                report["logged_out"] = True
            except Exception as exc:
                report["errors"].append(f"log_out failed: {exc}")
                await _safe_disconnect(client)
        else:
            await _safe_disconnect(client)
    candidates = set()
    filename = None
    try:
        filename = getattr(getattr(client, "session", None), "filename", None)
    except Exception:
        filename = None
    if filename:
        candidates.add(str(filename))
    candidates.add(os.path.join(base_dir, f"{session_name}.session"))
    for path in list(candidates):
        for suffix in ("", "-journal", "-wal", "-shm"):
            target = path + suffix
            # Only ever delete files belonging to this session.
            if not os.path.basename(target).startswith(session_name):
                continue
            try:
                if os.path.exists(target):
                    os.remove(target)
                    report["session_files_deleted"].append(target)
            except OSError as exc:
                report["errors"].append(f"could not delete {target}: {exc}")
    return report


async def all_dialogs(client: Any) -> List[Any]:
    """Every dialog, paginated past the old 250 cap.

    Accounts in >250 groups used to re-attempt joins for groups they were
    already in on every sync. iter_dialogs(limit=None) pages through all.
    """
    iter_dialogs = getattr(client, "iter_dialogs", None)
    if callable(iter_dialogs):
        dialogs = []
        async for dialog in iter_dialogs(limit=None):
            dialogs.append(dialog)
        return dialogs
    get_dialogs = getattr(client, "get_dialogs", None)
    if callable(get_dialogs):
        try:
            return list(await get_dialogs(limit=None) or [])
        except TypeError:
            return list(await get_dialogs(limit=250) or [])
    return []


def parse_invite_hash(chat_ref: str) -> Optional[str]:
    """Extract invite hash from private group invite link if present."""
    m = re.search(r"(?:t\.me/\+|joinchat/)([\w-]+)", str(chat_ref or ""))
    return m.group(1) if m else None


# ---------------------------------------------------------------------------
# Classified join engine
# ---------------------------------------------------------------------------

class _JoinStop(Exception):
    """Account-level stop: halt the run, cool the account, alert."""

    def __init__(self, kind: str, seconds: int, reason: str, actor: str = "forwarder"):
        super().__init__(reason)
        self.kind = kind
        self.seconds = seconds
        self.reason = reason
        self.actor = actor


class _InviteDead(Exception):
    pass


class _JoinFailed(Exception):
    pass


def _expected_identity(dest: Dict[str, Any]) -> Tuple[Optional[int], Optional[str]]:
    """(marked peer id, username) the join MUST land in, when known."""
    peer_id = dest.get("peer_id")
    if peer_id is None and dest.get("invite_peer_id"):
        # Bound invite (F29): the peer the link was verified to open.
        try:
            peer_id = int(dest["invite_peer_id"])
        except (TypeError, ValueError):
            peer_id = None
    if peer_id is None:
        peer_id = dest.get("channel_id")
    chat_ref = str(dest.get("chat_id") or "").strip()
    username = None
    if chat_ref.startswith("@"):
        username = chat_ref[1:].lower()
    elif dest.get("username"):
        username = str(dest["username"]).lstrip("@").lower()
    if peer_id is None and chat_ref and not chat_ref.startswith("@") \
            and "t.me/" not in chat_ref:
        try:
            peer_id = int(chat_ref)
        except ValueError:
            peer_id = None
    return (int(peer_id) if peer_id is not None else None), username


def _chat_matches(chat: Any, expected_id: Optional[int],
                  expected_username: Optional[str]) -> bool:
    if expected_id is not None:
        marked = db.normalize_channel_id(chat)
        if marked == expected_id:
            return True
        bare = getattr(chat, "id", None)
        if bare is not None:
            try:
                bare = int(bare)
            except (TypeError, ValueError):
                return False
            # Basic groups mark as -id; channels as -100<id>.
            return -abs(bare) == expected_id or bare == expected_id
        return False
    if expected_username:
        uname = (getattr(chat, "username", None) or "").lower()
        # Joining @name resolves through Telegram; a result chat without a
        # username (renamed since) cannot be proven wrong from here. With a
        # known peer id the branch above is the strict check.
        return not uname or uname == expected_username
    return True


async def _leave_wrong_chat(client: Any, chat: Any) -> None:
    try:
        delete_dialog = getattr(client, "delete_dialog", None)
        if callable(delete_dialog):
            await delete_dialog(chat)
            return
    except Exception:
        pass
    try:
        from telethon.tl.functions.channels import LeaveChannelRequest

        await client(LeaveChannelRequest(chat))
    except Exception:
        pass


async def _verify_join_result(
    client: Any,
    result: Any,
    expected_id: Optional[int],
    expected_username: Optional[str],
) -> Tuple[str, str]:
    """('joined'|'pending'|'wrong_chat', reason) for a join RPC result."""
    chats = getattr(result, "chats", None)
    entity = None
    if chats is not None:
        chats = list(chats or [])
        if not chats:
            # Updates with no chat = join request / no membership granted.
            return "pending", "join request sent, awaiting admin approval"
        matched = [c for c in chats if _chat_matches(c, expected_id, expected_username)]
        if (expected_id is not None or expected_username) and not matched:
            for chat in chats:
                await _leave_wrong_chat(client, chat)
            return "wrong_chat", "invite/username resolved to a different chat"
        entity = matched[0] if matched else chats[0]
    else:
        entity = f"@{expected_username}" if expected_username else expected_id

    get_permissions = getattr(client, "get_permissions", None)
    if callable(get_permissions) and entity is not None:
        try:
            perms = await get_permissions(entity, "me")
        except Exception as exc:
            kind, seconds = classify_join_error(exc)
            if kind in STOP_KINDS:
                raise _JoinStop(kind, seconds, f"{type(exc).__name__}: {exc}")
            if type(exc).__name__ in (
                "UserNotParticipantError", "ChannelPrivateError",
                "ChatAdminRequiredError",
            ):
                return "pending", "not a member yet (approval pending?)"
            perms = None  # unverifiable here; the matched result stands
        if perms is not None:
            participant = getattr(perms, "participant", None)
            if getattr(perms, "has_left", False) or (
                participant is not None
                and type(participant).__name__ == "ChannelParticipantLeft"
            ):
                return "pending", "not a member yet (approval pending?)"
    return "joined", ""


async def _attempt_join(
    client: Any,
    request: Any,
    expected_id: Optional[int],
    expected_username: Optional[str],
    actor: str = "forwarder",
) -> Tuple[str, str]:
    """One join RPC through classification + verification.

    Returns (joined|already_member|pending, reason). Raises _JoinStop for
    account-level restrictions, _InviteDead for a dead invite link, and
    _JoinFailed for an ordinary per-strategy failure.
    """
    try:
        result = await client(request)
    except Exception as exc:
        kind, seconds = classify_join_error(exc)
        if kind == "already":
            return "already_member", ""
        if kind == "pending":
            return "pending", "join request sent, awaiting admin approval"
        if kind == "invite_dead":
            raise _InviteDead(str(exc)) from exc
        if kind in STOP_KINDS:
            # ChannelsTooMuch on an invite-by-main is about the TARGET
            # (forwarder); flood/peer-flood is about the ACTOR.
            stop_actor = actor
            if kind in ("channels_too_much", "unauthorized", "dead"):
                stop_actor = "forwarder"
            raise _JoinStop(
                kind, seconds, f"{type(exc).__name__}: {exc}", actor=stop_actor
            ) from exc
        raise _JoinFailed(f"{type(exc).__name__}: {exc}") from exc
    status, reason = await _verify_join_result(
        client, result, expected_id, expected_username
    )
    if status == "wrong_chat":
        raise _JoinFailed(f"wrong_chat: {reason}")
    return status, reason


async def _clear_dead_invite(dest: Dict[str, Any]) -> None:
    dest_id = dest.get("id")
    if dest_id:
        try:
            clear = getattr(db, "clear_destination_invite_link", None)
            if clear is not None:
                await db.run_async(clear, dest_id)
            else:
                await db.run_async(db.set_destination_invite_link, dest_id, None)
            logger.warning(
                "Cleared dead invite link for destination %s (%s)",
                dest_id, dest.get("title") or dest.get("chat_id"),
            )
        except Exception:
            logger.debug("Could not clear dead invite link", exc_info=True)


async def _join_one_destination(
    client: Any,
    dest: Dict[str, Any],
    user_client: Optional[Any],
    acct_label: str,
) -> Tuple[str, str]:
    """Try every strategy for one destination. Exactly one outcome:
    (joined|already_member|pending|failed, reason). _JoinStop propagates."""
    chat_ref = str(dest.get("chat_id") or "").strip()
    invite_link = str(dest.get("invite_link") or "").strip()
    expected_id, expected_username = _expected_identity(dest)
    errors: List[str] = []

    async def _try(request, actor="forwarder", joining_client=None):
        return await _attempt_join(
            joining_client or client, request, expected_id, expected_username,
            actor=actor,
        )

    # 1. Stored invite link.
    if invite_link and "t.me/" in invite_link:
        inv_hash = parse_invite_hash(invite_link)
        if inv_hash:
            try:
                return await _try(ImportChatInviteRequest(inv_hash))
            except _InviteDead:
                await _clear_dead_invite(dest)
                errors.append("invite_dead_cleared")
            except _JoinFailed as exc:
                if str(exc).startswith("wrong_chat"):
                    # Bound invite opened a different chat: refuse + clear.
                    await _clear_dead_invite(dest)
                errors.append(str(exc))

    # 2. Public group by @username (stored ref, or pinned username on a
    # numeric row — pkgA identity).
    if expected_username and not chat_ref.startswith("@"):
        try:
            return await _try(JoinChannelRequest(f"@{expected_username}"))
        except _InviteDead:
            errors.append("invite_dead")
        except _JoinFailed as exc:
            errors.append(str(exc))
        # fall through to numeric/main-assist strategies
    if chat_ref.startswith("@"):
        try:
            return await _try(JoinChannelRequest(chat_ref))
        except _InviteDead:
            errors.append("invite_dead")
        except _JoinFailed as exc:
            errors.append(str(exc))
        return "failed", errors[-1] if errors else "join_failed"

    # 3. chat_ref itself is an invite link.
    if "t.me/" in chat_ref:
        inv_hash = parse_invite_hash(chat_ref)
        if not inv_hash:
            return "failed", "invalid_invite_link"
        try:
            return await _try(ImportChatInviteRequest(inv_hash))
        except _InviteDead:
            await _clear_dead_invite(dest)
            return "failed", "invite_dead_cleared"
        except _JoinFailed as exc:
            return "failed", str(exc)

    # 4. Numeric id.
    try:
        peer = int(chat_ref)
    except (TypeError, ValueError):
        return "failed", errors[-1] if errors else "invalid_destination_ref"

    # 4a. Client can resolve + join directly.
    ent = None
    get_entity = getattr(client, "get_entity", None)
    if callable(get_entity):
        try:
            ent = await get_entity(peer)
        except Exception as exc:
            kind, seconds = classify_join_error(exc)
            if kind in STOP_KINDS:
                raise _JoinStop(kind, seconds, f"{type(exc).__name__}: {exc}")
            errors.append(f"resolve: {type(exc).__name__}")
    if ent is not None:
        try:
            return await _try(JoinChannelRequest(ent))
        except _InviteDead:
            errors.append("invite_dead")
        except _JoinFailed as exc:
            errors.append(str(exc))

    # 4b. Main account assists (it is already in the group). Serialized
    # globally, and a restriction on the main account stops everything —
    # the main account is the one account that must never be hammered.
    if (
        user_client is not None
        and user_client is not client
        and getattr(user_client, "is_connected", lambda: False)()
    ):
        async with _get_main_assist_lock():
            outcome = await _main_assist_join(
                client, user_client, dest, peer, expected_id,
                expected_username, acct_label, errors,
            )
            if outcome is not None:
                return outcome

    for err in errors:
        if err.startswith("wrong_chat"):
            return "failed", err
    return "failed", "private_group_no_invite"


async def _main_assist_join(
    client: Any,
    user_client: Any,
    dest: Dict[str, Any],
    peer: int,
    expected_id: Optional[int],
    expected_username: Optional[str],
    acct_label: str,
    errors: List[str],
) -> Optional[Tuple[str, str]]:
    """Main-account-assisted strategies; None = nothing worked (errors noted)."""
    title = dest.get("title") or str(peer)
    try:
        main_ent = await user_client.get_entity(peer)
    except Exception as exc:
        kind, seconds = classify_join_error(exc)
        if kind in ("floodwait", "peer_flood"):
            raise _JoinStop(kind, seconds, f"main: {type(exc).__name__}: {exc}",
                            actor="main")
        errors.append(f"main_resolve: {type(exc).__name__}")
        return None

    # Public username discovered via main: forwarder joins itself. NOTE: no
    # duplicate @username destination row is created here (that was F2).
    main_uname = getattr(main_ent, "username", None)
    if main_uname:
        try:
            return await _attempt_join(
                client, JoinChannelRequest(f"@{main_uname}"),
                expected_id, expected_username,
            )
        except _InviteDead:
            errors.append("invite_dead")
        except _JoinFailed as exc:
            errors.append(str(exc))

    # Direct add by main (channel/supergroup, then basic group).
    client_me = None
    try:
        client_me = await client.get_me()
    except Exception:
        client_me = None
    target_user = None
    if client_me is not None and getattr(client_me, "username", None):
        try:
            target_user = await user_client.get_input_entity(
                f"@{client_me.username}"
            )
        except Exception:
            target_user = None
    if target_user is None:
        target_user = client_me
    if target_user is not None:
        try:
            return await _attempt_join(
                user_client,
                InviteToChannelRequest(channel=main_ent, users=[target_user]),
                expected_id, expected_username, actor="main",
            )
        except _InviteDead:
            errors.append("invite_dead")
        except _JoinFailed as exc:
            errors.append(f"direct_invite: {exc}")
        if peer > -1000000000000:  # basic group only
            try:
                return await _attempt_join(
                    user_client,
                    AddChatUserRequest(
                        chat_id=abs(peer), user_id=target_user, fwd_limit=0
                    ),
                    expected_id, expected_username, actor="main",
                )
            except _InviteDead:
                errors.append("invite_dead")
            except _JoinFailed as exc:
                errors.append(f"basic_add: {exc}")

    # Export an invite via main (needs admin there), forwarder imports it.
    exported_link = None
    try:
        inv = await user_client(ExportChatInviteRequest(peer=main_ent))
        exported_link = getattr(inv, "link", None)
    except Exception as exc:
        kind, seconds = classify_join_error(exc)
        if kind in ("floodwait", "peer_flood"):
            raise _JoinStop(kind, seconds, f"main: {type(exc).__name__}: {exc}",
                            actor="main")
        errors.append(f"export_invite: {type(exc).__name__}")

    # Or discover an existing invite in group info / bio.
    if not exported_link:
        try:
            from telethon.tl.types import Channel

            if isinstance(main_ent, Channel) or peer < -1000000000000:
                from telethon.tl.functions.channels import GetFullChannelRequest

                full_info = await user_client(GetFullChannelRequest(main_ent))
            else:
                from telethon.tl.functions.messages import GetFullChatRequest

                full_info = await user_client(GetFullChatRequest(abs(peer)))
            full_chat = getattr(full_info, "full_chat", None)
            if full_chat:
                exp = getattr(full_chat, "exported_invite", None)
                if exp and getattr(exp, "link", None):
                    exported_link = exp.link
                elif getattr(full_chat, "about", None):
                    m_bio = re.search(
                        r"https?://(?:t\.me/\+|t\.me/joinchat/)[\w-]+",
                        full_chat.about,
                    )
                    if m_bio:
                        exported_link = m_bio.group(0)
        except Exception as exc:
            kind, seconds = classify_join_error(exc)
            if kind in ("floodwait", "peer_flood"):
                raise _JoinStop(
                    kind, seconds, f"main: {type(exc).__name__}: {exc}",
                    actor="main",
                )
            errors.append(f"group_info: {type(exc).__name__}")

    if exported_link:
        inv_hash = parse_invite_hash(exported_link)
        if inv_hash:
            try:
                outcome = await _attempt_join(
                    client, ImportChatInviteRequest(inv_hash),
                    expected_id, expected_username,
                )
            except _InviteDead:
                errors.append("invite_dead")
                return None
            except _JoinFailed as exc:
                errors.append(str(exc))
                return None
            if outcome[0] == "joined" and dest.get("id"):
                try:
                    await db.run_async(
                        db.set_destination_invite_link, dest["id"], exported_link
                    )
                except Exception:
                    pass
            logger.info("Auto-joined %s into %s via main-exported invite",
                        acct_label, title)
            return outcome
    return None


async def _account_row(session: Optional[str]) -> Optional[Dict[str, Any]]:
    if not session:
        return None
    try:
        return await db.run_async(db.get_forward_account_by_session, session)
    except Exception:
        return None


def _daily_cap_state(row: Optional[Dict[str, Any]]) -> Tuple[bool, int, int]:
    """(cap_applies, joins_today, cap) — cap only while the account is new."""
    if not row or JOIN_DAILY_CAP_NEW <= 0:
        return False, 0, JOIN_DAILY_CAP_NEW
    created_raw = row.get("created_at")
    try:
        created = datetime.fromisoformat(str(created_raw))
        if created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return False, 0, JOIN_DAILY_CAP_NEW
    if datetime.now(timezone.utc) - created > timedelta(days=JOIN_NEW_ACCOUNT_DAYS):
        return False, 0, JOIN_DAILY_CAP_NEW
    today = datetime.now(timezone.utc).date().isoformat()
    joins = int(row.get("joins_today") or 0) if row.get("join_day") == today else 0
    return True, joins, JOIN_DAILY_CAP_NEW
def _invite_peer_matches(dest_chat_id, peer_id, entity=None) -> bool:
    """Does an invite's resolved peer equal the destination it is bound to?"""
    dest = str(dest_chat_id or "").strip()
    if dest.startswith("@"):
        username = (getattr(entity, "username", None) or "").strip().lstrip("@")
        return bool(username) and f"@{username.lower()}" == dest.lower()
    try:
        return peer_id is not None and int(peer_id) == int(dest)
    except (TypeError, ValueError):
        return False


async def join_via_bound_invite(client, inv_hash, dest_chat_id):
    """Join via an invite link ONLY if it opens ``dest_chat_id`` (F29).

    Returns ``(status, peer_id)`` with status ``joined`` / ``already`` /
    ``mismatch``. The link is checked before joining when Telegram lets
    us (ChatInviteAlready names the chat); after joining, the joined
    chat is verified and LEFT immediately on mismatch, so a pasted link
    to a different group never parks a forwarder account in the wrong
    chat. FloodWait/expired-hash errors propagate to the caller's
    classified handling.
    """
    from telethon.tl.types import ChatInviteAlready

    check = None
    try:
        check = await client(CheckChatInviteRequest(inv_hash))
    except UserAlreadyParticipantError:
        return "already", None
    except (FloodWaitError, InviteHashExpiredError, InviteHashInvalidError):
        raise
    except Exception:
        check = None  # unverifiable up front; post-join check still applies
    if isinstance(check, ChatInviteAlready):
        peer_id = db.normalize_peer_id(check.chat)
        if _invite_peer_matches(dest_chat_id, peer_id, check.chat):
            return "already", peer_id
        return "mismatch", peer_id
    try:
        upd = await client(ImportChatInviteRequest(inv_hash))
    except UserAlreadyParticipantError:
        return "already", None
    chats = getattr(upd, "chats", None) or []
    if chats:
        peer_id = db.normalize_peer_id(chats[0])
        if not _invite_peer_matches(dest_chat_id, peer_id, chats[0]):
            logger.warning(
                "Invite link bound to %s opened a different chat %s; "
                "leaving it immediately.", dest_chat_id, peer_id,
            )
            try:
                await client.delete_dialog(peer_id)
            except Exception:
                logger.debug("Could not leave mismatched invite chat",
                             exc_info=True)
            return "mismatch", peer_id
        return "joined", peer_id
    return "joined", None


async def auto_join_destinations_for_client(
    client: TelegramClient,
    bot_client: Optional[TelegramClient] = None,
    admin_user_id: Optional[int] = None,
    delay_seconds: float = 12.0,
    status_message: Optional[Any] = None,
    user_client: Optional[TelegramClient] = None,
    destinations: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Auto-join a forwarder client to active destination groups.

    Serialized per account (concurrent taps queue instead of doubling),
    jittered pacing, daily cap for new accounts, classified stops with
    persisted cooldown, verified membership. The main account is never a
    join subject here.
    """
    results: Dict[str, Any] = {
        "joined": 0,
        "already_member": 0,
        "pending": 0,
        "failed": 0,
        "skipped": 0,
        "details": [],
        "stopped_reason": None,
        "cooldown_seconds": 0,
        "account_label": "forwarder",
    }
    if not client or not hasattr(client, "is_connected") or not client.is_connected():
        results["stopped_reason"] = "offline"
        return results
    session = session_name_of(client)
    if session == MAIN_SESSION_NAME or (user_client is not None and client is user_client):
        logger.warning("Refusing auto-join for the main account (%s)", session)
        results["stopped_reason"] = "main_account"
        return results

    key = _join_key(client)
    task = asyncio.current_task()
    if task is not None:
        _join_tasks.setdefault(key, set()).add(task)
    try:
        async with _lock_for_key(key):
            return await _auto_join_locked(
                client, results, session,
                bot_client=bot_client, admin_user_id=admin_user_id,
                delay_seconds=delay_seconds, status_message=status_message,
                user_client=user_client, destinations=destinations,
            )
    finally:
        if task is not None:
            _join_tasks.get(key, set()).discard(task)


async def _auto_join_locked(
    client, results, session, *, bot_client, admin_user_id, delay_seconds,
    status_message, user_client, destinations,
) -> Dict[str, Any]:
    import services.forwarding_health as forwarding_health

    health = forwarding_health.health

    # Identity + authorization gate: a dead/unauthorized session is
    # recorded and alerted, not retried destination by destination.
    me = None
    auth_check = getattr(client, "is_user_authorized", None)
    if callable(auth_check):
        try:
            if not await auth_check():
                results["stopped_reason"] = "unauthorized"
                await _record_join_stop(
                    client, session,
                    _JoinStop("unauthorized", 0, "session not authorized"),
                    bot_client, admin_user_id, results,
                )
                return results
        except Exception as exc:
            kind, seconds = classify_join_error(exc)
            if kind in STOP_KINDS:
                results["stopped_reason"] = kind
                await _record_join_stop(
                    client, session, _JoinStop(kind, seconds, str(exc)),
                    bot_client, admin_user_id, results,
                )
                return results
    try:
        me = await client.get_me()
    except Exception as exc:
        kind, seconds = classify_join_error(exc)
        if kind in STOP_KINDS:
            results["stopped_reason"] = kind
            await _record_join_stop(
                client, session, _JoinStop(kind, seconds, str(exc)),
                bot_client, admin_user_id, results,
            )
            return results
        me = None
    if me is not None and getattr(me, "id", None):
        health.note_authorized(client, True)
        if session and health.cooldown_remaining(client) <= 0:
            try:
                await db.run_async(
                    db.set_forward_account_status, session, "ok",
                    user_id=int(me.id),
                )
            except Exception:
                pass
    acct_label = (
        f"@{me.username}" if me is not None and getattr(me, "username", None)
        else (getattr(me, "phone", "") if me is not None else "") or session or "forwarder"
    )
    results["account_label"] = acct_label

    # Persisted restriction still cooling down: do not probe at all.
    remaining = health.cooldown_remaining(client)
    if remaining > 0:
        results["stopped_reason"] = "cooldown"
        results["cooldown_seconds"] = int(remaining)
        logger.info(
            "Auto-join skipped for %s: cooling down %ss (%s)",
            acct_label, int(remaining), health.reason(client),
        )
        await _send_join_summary(
            bot_client, admin_user_id, status_message, acct_label, results, 0
        )
        return results

    if destinations is not None:
        dest_rows = destinations
    else:
        dest_rows = await db.run_async(db.list_destinations, active_only=True)
    if not dest_rows:
        logger.info("No active destinations found to auto-join for %s", acct_label)
        return results

    # Membership pre-check over ALL dialogs (paginated past 250).
    joined_refs = set()
    try:
        for dialog in await all_dialogs(client):
            ent = getattr(dialog, "entity", None)
            if ent:
                norm_id = db.normalize_channel_id(ent)
                if norm_id:
                    joined_refs.add(str(norm_id))
                bare = getattr(ent, "id", None)
                if bare is not None:
                    joined_refs.add(str(-abs(int(bare))))
                uname = getattr(ent, "username", None)
                if uname:
                    joined_refs.add(f"@{uname.lower()}")
    except Exception as exc:
        kind, seconds = classify_join_error(exc)
        if kind in STOP_KINDS:
            results["stopped_reason"] = kind
            await _record_join_stop(
                client, session, _JoinStop(kind, seconds, str(exc)),
                bot_client, admin_user_id, results,
            )
            return results
        logger.debug("Could not pre-warm dialogs for auto-join: %s", exc)

    if user_client is not None and user_client is not client and getattr(
        user_client, "is_connected", lambda: False
    )():
        try:
            await all_dialogs(user_client)
        except Exception as exc:
            logger.debug("Could not pre-warm dialogs for user_client: %s", exc)

    row = await _account_row(session)
    cap_applies, joins_today, cap = _daily_cap_state(row)
    total = len(dest_rows)
    logger.info("Starting auto-join to %s destinations for %s", total, acct_label)

    for idx, dest in enumerate(dest_rows, start=1):
        chat_ref = str(dest.get("chat_id") or "").strip()
        title = dest.get("title") or chat_ref
        expected_id, expected_username = _expected_identity(dest)
        refs = {chat_ref, chat_ref.lower()}
        if expected_id is not None:
            refs.add(str(expected_id))
        if expected_username:
            refs.add(f"@{expected_username}")
        if refs & joined_refs:
            results["already_member"] += 1
            results["details"].append((title, "already_member"))
            continue

        if cap_applies and joins_today >= cap:
            results["stopped_reason"] = "daily_cap"
            results["skipped"] += total - idx + 1
            results["details"].append((title, "daily_cap"))
            logger.warning(
                "Daily join cap reached for new account %s (%s/%s)",
                acct_label, joins_today, cap,
            )
            break

        try:
            status, reason = await _join_one_destination(
                client, dest, user_client, acct_label
            )
        except _JoinStop as stop:
            results["failed"] += 1
            results["details"].append((title, stop.kind))
            results["skipped"] += total - idx
            results["stopped_reason"] = stop.kind
            results["cooldown_seconds"] = stop.seconds
            await _record_join_stop(
                client, session, stop, bot_client, admin_user_id, results,
                user_client=user_client,
            )
            break
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # never swallow: counted + reported
            status, reason = "failed", f"{type(exc).__name__}: {exc}"
            logger.warning("Failed to auto-join %s for %s: %s",
                           title, acct_label, exc)

        if status in ("joined", "already_member") and dest.get("id"):
            # pkgA F19: pin canonical peer identity on the SAME row now that
            # this account can resolve the chat (never a duplicate @row).
            try:
                ent = await client.get_entity(
                    db.to_peer_reference(
                        str(dest["peer_id"]) if dest.get("peer_id") is not None
                        else chat_ref
                    )
                )
                await db.run_async(
                    db.update_destination_identity, dest["id"],
                    peer_id=db.normalize_channel_id(ent),
                    username=getattr(ent, "username", None),
                    title=getattr(ent, "title", None) or title,
                )
            except Exception:
                pass
        if status == "joined":
            results["joined"] += 1
            results["details"].append((title, "joined"))
            logger.info("Auto-joined group %s (%s) for %s",
                        title, chat_ref, acct_label)
            if expected_id is not None:
                joined_refs.add(str(expected_id))
            if cap_applies:
                joins_today += 1
            if session:
                try:
                    await db.run_async(db.record_forward_join, session)
                except Exception:
                    pass
        elif status == "already_member":
            results["already_member"] += 1
            results["details"].append((title, "already_member"))
        elif status == "pending":
            results["pending"] += 1
            results["details"].append((title, "pending_approval"))
            if cap_applies:
                joins_today += 1
            if session:
                try:
                    await db.run_async(db.record_forward_join, session)
                except Exception:
                    pass
        else:
            results["failed"] += 1
            results["details"].append((title, reason or "join_failed"))

        # Jittered anti-ban pacing between actual join attempts.
        if delay_seconds > 0 and idx < total:
            await asyncio.sleep(delay_seconds * random.uniform(0.7, 1.6))

    await _send_join_summary(
        bot_client, admin_user_id, status_message, acct_label, results, total
    )
    return results


async def _record_join_stop(
    client, session, stop: _JoinStop, bot_client, admin_user_id, results,
    user_client=None,
) -> None:
    """Persist cooldown/status for a stop and alert the admin once."""
    import services.forwarding_health as forwarding_health

    health = forwarding_health.health
    actor_client = user_client if (stop.actor == "main" and user_client) else client
    actor_session = session_name_of(actor_client)
    label = results.get("account_label") or actor_session or "forwarder"
    if stop.actor == "main":
        label = "main account"
    if stop.seconds > 0:
        health.trip(actor_client, stop.seconds, f"join:{stop.kind}")
    if stop.kind in ("unauthorized", "dead"):
        health.note_authorized(actor_client, False)
    if actor_session and stop.actor != "main":
        status = {
            "unauthorized": "unauthorized",
            "dead": "dead",
        }.get(stop.kind, "restricted")
        try:
            await db.run_async(
                db.set_forward_account_status, actor_session, status,
                reason=f"join {stop.kind}: {stop.reason}"[:300],
            )
            if stop.seconds > 0:
                until = datetime.now(timezone.utc) + timedelta(seconds=stop.seconds)
                await db.run_async(
                    db.set_forward_account_cooldown, actor_session,
                    until.isoformat(), reason=f"join:{stop.kind}",
                )
        except Exception:
            logger.debug("Could not persist join stop", exc_info=True)
    logger.warning(
        "Auto-join stopped for %s: %s (%s)", label, stop.kind, stop.reason
    )
    if bot_client and admin_user_id:
        wait_note = (
            f" Cooling down for {stop.seconds}s — joins resume after that."
            if stop.seconds > 0 else ""
        )
        try:
            await bot_client.send_message(
                admin_user_id,
                f"⏸️ **Auto-join stopped for {label}**: {stop.kind}."
                f"{wait_note}\n{stop.reason}",
                parse_mode="markdown",
            )
        except Exception:
            pass


async def _send_join_summary(
    bot_client, admin_user_id, status_message, acct_label, results, total
) -> None:
    if not (bot_client and admin_user_id):
        return
    stopped = results.get("stopped_reason")
    processed = (
        results["joined"] + results["already_member"]
        + results["pending"] + results["failed"]
    )
    if stopped == "cooldown":
        text = (
            f"⏸️ **Auto-Join Cooling Down for {acct_label}**\n\n"
            f"Telegram restriction still active for "
            f"**{results.get('cooldown_seconds', 0)}s**. No joins attempted."
        )
    elif stopped:
        text = (
            f"⏸️ **Auto-Join Paused for {acct_label}** ({stopped})\n\n"
            f"• 🟢 Joined: **{results['joined']}**\n"
            f"• ℹ️ Already Member: **{results['already_member']}**\n"
            f"• 🟡 Pending Approval: **{results['pending']}**\n"
            f"• 🔴 Failed / Private: **{results['failed']}**\n"
            f"• ⏳ Processed {processed} of {total} groups."
        )
    else:
        text = (
            f"✅ **Auto-Join Complete for {acct_label}**\n\n"
            f"• 🟢 Joined: **{results['joined']}**\n"
            f"• ℹ️ Already Member: **{results['already_member']}**\n"
            f"• 🟡 Pending Approval: **{results['pending']}**\n"
            f"• 🔴 Failed / Private: **{results['failed']}**\n"
            f"• 📊 Total Verified: **{total}** groups"
        )
    failed_lines = []
    for title, reason in results["details"]:
        if reason in ("joined", "already_member"):
            continue
        if reason == "pending_approval":
            desc = "Join request sent — awaiting admin approval (not joined yet)"
        elif reason == "daily_cap":
            desc = "Daily join cap for new accounts reached — resumes tomorrow"
        elif reason == "private_group_no_invite":
            desc = "Private group (requires invite link or manual add)"
        elif reason == "channels_too_much":
            desc = "Account in too many groups (Telegram limit)"
        elif reason in ("floodwait", "peer_flood"):
            desc = "Telegram rate limit — account cooling down"
        elif reason in ("unauthorized", "dead"):
            desc = "Session unauthorized/dead — re-add the account"
        elif "invite_dead" in reason or reason == "invalid_invite_link":
            desc = "Invite link expired / invalid (cleared)"
        elif reason.startswith("wrong_chat"):
            desc = "Invite/username led to a different chat — rejected and left"
        else:
            desc = str(reason).split(" (caused by")[0].replace("_", " ").title()[:60]
        failed_lines.append(f"• **{title}**: _{desc}_")
    if failed_lines:
        text += "\n\n📋 **Not Joined:**\n" + "\n".join(failed_lines[:15])
        if len(failed_lines) > 15:
            text += f"\n_...and {len(failed_lines) - 15} more_"
        text += (
            "\n\n💡 **To connect private groups:**\n"
            f"1. Open the group in Telegram and add {acct_label} as a member, OR\n"
            "2. Add the destination in **Destinations** using its invite "
            "link (`https://t.me/+...`)."
        )
    try:
        if status_message:
            await status_message.edit(text, parse_mode="markdown")
        else:
            await bot_client.send_message(admin_user_id, text, parse_mode="markdown")
    except Exception:
        pass


async def join_destination_for_all_accounts(
    dest: Dict[str, Any],
    clients: List[Any],
    user_client: Optional[Any] = None,
    delay_seconds: float = 0.0,
) -> List[Dict[str, Any]]:
    """Join every connected forwarder into ONE destination, sequentially.

    Used right after a destination is added (picker/manual/invite) so the
    success message can honestly say which accounts can actually deliver.
    """
    connected = [
        c for c in (clients or [])
        if c is not None and getattr(c, "is_connected", lambda: False)()
        and c is not user_client
    ]
    outcomes = []
    for client in connected:
        outcomes.append(
            await auto_join_destinations_for_client(
                client,
                user_client=user_client,
                destinations=[dest],
                delay_seconds=delay_seconds,
            )
        )
    return outcomes


def format_join_report(outcomes: List[Dict[str, Any]]) -> str:
    """Honest per-account join lines for add-destination replies."""
    if not outcomes:
        return (
            "⚠️ **No forwarder account is connected** — nothing joined this "
            "group yet. Use **Sync Accounts** on the destination once a "
            "forwarder is online."
        )
    lines = []
    for res in outcomes:
        label = res.get("account_label") or "forwarder"
        if res.get("joined"):
            lines.append(f"• **{label}**: 🟢 Joined (verified)")
        elif res.get("already_member"):
            lines.append(f"• **{label}**: ℹ️ Already a member")
        elif res.get("pending"):
            lines.append(
                f"• **{label}**: 🟡 Join request pending admin approval — "
                "not joined yet"
            )
        elif res.get("stopped_reason") == "cooldown":
            lines.append(
                f"• **{label}**: ⏸️ Cooling down "
                f"({res.get('cooldown_seconds', 0)}s) — not joined"
            )
        elif res.get("stopped_reason") == "daily_cap":
            lines.append(
                f"• **{label}**: ⏸️ Daily join cap reached — joins tomorrow"
            )
        elif res.get("stopped_reason") in ("unauthorized", "dead"):
            lines.append(
                f"• **{label}**: 🔴 Session unauthorized/dead — re-add it"
            )
        elif res.get("stopped_reason"):
            lines.append(
                f"• **{label}**: ⏸️ Stopped ({res['stopped_reason']}) — not joined"
            )
        else:
            reason = ""
            for _title, detail in res.get("details", []):
                if detail not in ("joined", "already_member"):
                    reason = detail
            hint = (
                "private group — needs invite link or manual add"
                if reason == "private_group_no_invite"
                else (reason.replace("_", " ") if reason else "could not join")
            )
            lines.append(f"• **{label}**: 🔴 Not joined ({hint})")
    return "**Forwarder accounts:**\n" + "\n".join(lines)


async def join_via_invite_link(
    client: Any, invite_link: str
) -> Dict[str, Any]:
    """Join one account via an invite link, returning the landed chat.

    Used when adding a destination by invite: the peer id is learned from
    the FORWARDER's join, never by making the main account join the group.
    Pending approval and dead links are reported, not counted as joins.
    """
    outcome: Dict[str, Any] = {
        "status": "failed", "peer_id": None, "title": None, "reason": "",
        "account_label": session_name_of(client) or "forwarder",
    }
    inv_hash = parse_invite_hash(invite_link)
    if not inv_hash:
        outcome["reason"] = "invalid_invite_link"
        return outcome
    if not client or not getattr(client, "is_connected", lambda: False)():
        outcome["reason"] = "offline"
        return outcome
    session = session_name_of(client)
    if session == MAIN_SESSION_NAME:
        outcome["reason"] = "main_account"
        return outcome
    key = _join_key(client)
    task = asyncio.current_task()
    if task is not None:
        _join_tasks.setdefault(key, set()).add(task)
    try:
        async with _lock_for_key(key):
            import services.forwarding_health as forwarding_health

            remaining = forwarding_health.health.cooldown_remaining(client)
            if remaining > 0:
                outcome.update(status="cooldown", reason="cooldown",
                               cooldown_seconds=int(remaining))
                return outcome
            try:
                me = await client.get_me()
                if me is not None and getattr(me, "username", None):
                    outcome["account_label"] = f"@{me.username}"
            except Exception:
                pass
            try:
                result = await client(ImportChatInviteRequest(inv_hash))
            except Exception as exc:
                kind, seconds = classify_join_error(exc)
                if kind == "already":
                    outcome["status"] = "already_member"
                    return outcome
                if kind == "pending":
                    outcome.update(
                        status="pending",
                        reason="join request sent, awaiting admin approval",
                    )
                    return outcome
                if kind == "invite_dead":
                    outcome["reason"] = "invite_dead"
                    return outcome
                if kind in STOP_KINDS:
                    stop = _JoinStop(kind, seconds, f"{type(exc).__name__}: {exc}")
                    await _record_join_stop(
                        client, session, stop, None, None,
                        {"account_label": outcome["account_label"]},
                    )
                    outcome.update(status=kind, reason=stop.reason)
                    return outcome
                outcome["reason"] = f"{type(exc).__name__}: {exc}"
                return outcome
            status, reason = await _verify_join_result(client, result, None, None)
            chats = list(getattr(result, "chats", None) or [])
            if chats:
                outcome["peer_id"] = db.normalize_channel_id(chats[0])
                outcome["title"] = getattr(chats[0], "title", None)
            outcome["status"] = status
            outcome["reason"] = reason
            if status in ("joined", "pending") and session:
                try:
                    await db.run_async(db.record_forward_join, session)
                except Exception:
                    pass
            return outcome
    finally:
        if task is not None:
            _join_tasks.get(key, set()).discard(task)
