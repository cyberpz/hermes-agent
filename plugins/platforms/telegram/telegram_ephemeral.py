"""Ephemeral in-place resolution for Telegram button taps (Bot API 10.2-10.4).

When ``ephemeral_replies`` is enabled on the Telegram platform, a resolved tap replaces the
prompt message *for the user who tapped* via an ephemeral reply to the callback query
(``ephemeral_message_parameters.replace_callback_query_message``) instead of editing the message
for everyone. The original message stays untouched server-side and the replacement leaves no chat
history, so every caller keeps its own audit line (``log_resolved`` / ``logger.info``) before or
after calling here — the ephemeral path must never be the only record of a decision.

Any failure falls back to the caller's legacy edit: the ephemeral path is an optimization, never
a requirement. A BadRequest latches the capability off for the session (same pattern as the
rich-message latch) so a server that does not know the parameter never pays a doomed roundtrip
per tap.
"""

from __future__ import annotations

import logging
from typing import Any, Optional

logger = logging.getLogger(__name__)

# Keys of ``display.platforms.telegram`` read through the adapter's extra coercion.
OPTION_KEY = "ephemeral_replies"


def ephemeral_enabled(adapter: Any) -> bool:
    """True when ephemeral replies are opted in and not latched off by a past rejection."""
    coerce = getattr(adapter, "_coerce_bool_extra", None)
    if coerce is None or getattr(adapter, "_ephemeral_disabled", False):
        return False
    try:
        return bool(coerce(OPTION_KEY, False))
    except Exception:
        return False


def _chat_id_of(query: Any) -> Optional[int | str]:
    message = getattr(query, "message", None)
    chat = getattr(message, "chat", None)
    raw = getattr(chat, "id", None)
    if raw is None:
        return None
    try:
        from plugins.platforms.telegram.telegram_ids import normalize_telegram_chat_id
        return normalize_telegram_chat_id(raw)
    except Exception:
        return int(raw)


async def ephemeral_replace(adapter: Any, query: Any, html_text: str) -> bool:
    """Replace the tapped message in place for the tapper; True on confirmed delivery.

    ``query`` must carry both ``id`` (the callback query) and ``message`` (the prompt being
    replaced); anything else returns False so the caller edits the legacy way. The bot must
    still answer the callback query separately (``answer_callback``) — callers already do.
    """
    callback_query_id = getattr(query, "id", None)
    chat_id = _chat_id_of(query)
    if not callback_query_id or chat_id is None:
        return False
    from_user = getattr(getattr(query, "from_user", None), "id", None)
    ephemeral_params: dict[str, Any] = {
        "callback_query_id": str(callback_query_id),
        "replace_callback_query_message": True,
    }
    if from_user is not None:
        # 10.2 required receiver_user_id alongside callback_query_id; 10.4 made it optional but
        # servers observed silently downgrading the replace without it. Send it whenever known.
        ephemeral_params["receiver_user_id"] = int(from_user)
    payload: dict[str, Any] = {
        "chat_id": chat_id,
        "text": html_text,
        "parse_mode": "HTML",
        "ephemeral_message_parameters": ephemeral_params,
    }
    disable_previews = getattr(adapter, "_disable_link_previews", False)
    if disable_previews:
        payload["link_preview_options"] = {"is_disabled": True}
    try:
        result = await adapter._bot.do_api_request("sendMessage", api_kwargs=payload)
    except Exception as exc:
        text = str(exc).lower()
        # Only a rejection that names the ephemeral machinery is a capability gap ("Bad Request:
        # EPHEMERAL_...", unknown parameter on an old server): latch off so later taps skip the
        # doomed roundtrip (mirrors the rich latch). Other BadRequests — a too-long replacement,
        # an unparsable entity — are per-tap failures and must not disable the feature globally.
        if any(marker in text for marker in ("ephemeral", "callback_query", "callback query")):
            adapter._ephemeral_disabled = True
            logger.info(
                "[%s] ephemeral replies rejected (%s) — falling back to in-place edits",
                getattr(adapter, "name", "telegram"), exc)
        else:
            logger.debug(
                "[%s] ephemeral replace transient failure (%s) — legacy edit this tap",
                getattr(adapter, "name", "telegram"), exc)
        return False
    # The replacement leaves no chat history: this line is the durable audit record of the tap.
    logger.info(
        "[%s] ephemeral replace ok (callback %s, message %s)",
        getattr(adapter, "name", "telegram"), callback_query_id,
        result.get("message_id") if isinstance(result, dict) else "?")
    return True


async def resolve_in_place(adapter: Any, query: Any, html_text: str) -> None:
    """Render a resolved-tap state: ephemeral replace when enabled, legacy HTML edit otherwise.

    The fallback is ``adapter._edit_html_quiet`` — the exact call every wired site used before
    this module existed, so a disabled or failed ephemeral path is byte-identical to the old
    behavior.
    """
    if ephemeral_enabled(adapter) and await ephemeral_replace(adapter, query, html_text):
        return
    await adapter._edit_html_quiet(query, html_text)
