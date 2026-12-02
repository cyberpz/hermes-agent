"""Ephemeral in-place resolution: payload shape, capability latch, and legacy-edit fallbacks."""

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from gateway.config import PlatformConfig
from plugins.platforms.telegram import telegram_ephemeral
from plugins.platforms.telegram.telegram_ephemeral import (
    ephemeral_enabled,
    ephemeral_replace,
    resolve_in_place,
)
from plugins.platforms.telegram.telegram_resolved_prompt import edit_keeping_prompt


def _adapter(extra=None, bot=None):
    adapter = TelegramAdapterStub(extra)
    adapter._bot = bot if bot is not None else MagicMock(do_api_request=AsyncMock())
    return adapter


class TelegramAdapterStub:
    """The adapter surface ``telegram_ephemeral`` touches, without the 6k-line import chain."""

    name = "telegram"

    def __init__(self, extra=None):
        self.config = PlatformConfig(enabled=True, token="123:abc", extra=extra or {})
        self._bot: Any = None
        self._disable_link_previews = False
        self._ephemeral_disabled = False
        self.edited = []

    def _coerce_bool_extra(self, key, default=False):
        value = self.config.extra.get(key, default)
        return bool(value) if isinstance(value, bool) else default

    def _ea_deadline_line(self):
        return ""

    async def _edit_html_quiet(self, query, text):
        self.edited.append(text)


def _query(callback_id="cb-1", chat_id=-100123):
    return SimpleNamespace(
        id=callback_id,
        edit_message_text=AsyncMock(),
        message=SimpleNamespace(
            chat=SimpleNamespace(id=chat_id),
            text="prompt body",
            text_html="<b>prompt</b> body",
        ),
    )


# --- gating -----------------------------------------------------------------------------

def test_disabled_by_default():
    assert ephemeral_enabled(_adapter()) is False


def test_enabled_by_extra_flag():
    assert ephemeral_enabled(_adapter({"ephemeral_replies": True})) is True


def test_latched_off_after_capability_rejection():
    adapter = _adapter({"ephemeral_replies": True})
    adapter._ephemeral_disabled = True
    assert ephemeral_enabled(adapter) is False


# --- payload ------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_replace_sends_ephemeral_parameters():
    adapter = _adapter({"ephemeral_replies": True})
    assert await ephemeral_replace(adapter, _query(), "decided") is True
    method, kwargs = adapter._bot.do_api_request.call_args
    assert method[0] == "sendMessage"
    payload = kwargs["api_kwargs"]
    assert payload["chat_id"] == -100123
    assert payload["parse_mode"] == "HTML"
    assert payload["ephemeral_message_parameters"] == {
        "callback_query_id": "cb-1", "replace_callback_query_message": True}


@pytest.mark.asyncio
async def test_replace_includes_receiver_when_known():
    adapter = _adapter({"ephemeral_replies": True})
    query = _query()
    query.from_user = SimpleNamespace(id=135605474)
    assert await ephemeral_replace(adapter, query, "x") is True
    params = adapter._bot.do_api_request.call_args.kwargs["api_kwargs"]["ephemeral_message_parameters"]
    assert params["receiver_user_id"] == 135605474


@pytest.mark.asyncio
async def test_replace_without_callback_or_message_is_a_noop():
    adapter = _adapter({"ephemeral_replies": True})
    assert await ephemeral_replace(adapter, _query(callback_id=None), "x") is False
    assert await ephemeral_replace(adapter, SimpleNamespace(id="cb", message=None), "x") is False
    adapter._bot.do_api_request.assert_not_called()


# --- failure handling ---------------------------------------------------------------------

@pytest.mark.asyncio
async def test_transient_failure_does_not_latch():
    adapter = _adapter({"ephemeral_replies": True})
    adapter._bot.do_api_request.side_effect = RuntimeError("timed out")
    assert await ephemeral_replace(adapter, _query(), "x") is False
    assert not getattr(adapter, "_ephemeral_disabled", False)


@pytest.mark.asyncio
async def test_capability_rejection_latches_off():
    adapter = _adapter({"ephemeral_replies": True})
    adapter._bot.do_api_request.side_effect = RuntimeError("Bad Request: EPHEMERAL_NOT_SUPPORTED")
    assert await ephemeral_replace(adapter, _query(), "x") is False
    assert adapter._ephemeral_disabled is True
    # A too-long replacement is per-tap, never a capability gap.
    adapter2 = _adapter({"ephemeral_replies": True})
    adapter2._bot.do_api_request.side_effect = RuntimeError("Bad Request: message is too long")
    assert await ephemeral_replace(adapter2, _query(), "x") is False
    assert not getattr(adapter2, "_ephemeral_disabled", False)


# --- resolve_in_place fallbacks -----------------------------------------------------------

@pytest.mark.asyncio
async def test_resolve_in_place_edits_when_disabled():
    adapter = _adapter()
    await resolve_in_place(adapter, _query(), "text")
    assert adapter.edited == ["text"]
    adapter._bot.do_api_request.assert_not_called()


@pytest.mark.asyncio
async def test_resolve_in_place_prefers_ephemeral():
    adapter = _adapter({"ephemeral_replies": True})
    await resolve_in_place(adapter, _query(), "text")
    assert adapter.edited == []
    adapter._bot.do_api_request.assert_called_once()


@pytest.mark.asyncio
async def test_resolve_in_place_falls_back_on_failure():
    adapter = _adapter({"ephemeral_replies": True})
    adapter._bot.do_api_request.side_effect = RuntimeError("boom")
    await resolve_in_place(adapter, _query(), "text")
    assert adapter.edited == ["text"]


# --- approval/slash-confirm integration ---------------------------------------------------

@pytest.mark.asyncio
async def test_edit_keeping_prompt_uses_ephemeral_when_enabled():
    adapter = _adapter({"ephemeral_replies": True})
    query = _query()
    await edit_keeping_prompt(adapter, query, "Approved once by Gio")
    assert query.edit_message_text.await_count == 0
    payload = adapter._bot.do_api_request.call_args.kwargs["api_kwargs"]
    assert "Approved once by Gio" in payload["text"]
    assert payload["text"].startswith("<b>prompt</b> body")


@pytest.mark.asyncio
async def test_edit_keeping_prompt_legacy_edit_when_disabled():
    adapter = _adapter()
    query = _query()
    await edit_keeping_prompt(adapter, query, "Approved once by Gio")
    adapter._bot.do_api_request.assert_not_called()
    assert query.edit_message_text.await_count == 1
    assert "Approved once by Gio" in query.edit_message_text.await_args.kwargs["text"]
