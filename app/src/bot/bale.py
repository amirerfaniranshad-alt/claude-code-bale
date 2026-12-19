"""Bale messenger compatibility layer for the Telegram Bot API client.

Bale (https://docs.bale.ai) exposes a Bot API endpoint that is largely
Telegram-compatible under ``https://tapi.bale.ai/bot<TOKEN>/METHOD``, with a
few differences this module absorbs:

* Message text is always rendered as Bale Markdown; there is no ``parse_mode``
  parameter, so Telegram-HTML markup (``<b>``, ``<code>``, ...) would be shown
  literally. Outgoing HTML is therefore flattened to plain text before sending.
* Telegram-only methods (``sendMessageDraft``, ``sendRichMessage``,
  ``setMessageReaction``) do not exist; draft streaming becomes a no-op.

The hooks are installed on :class:`telegram.ext.ExtBot`, so every send/edit
call in the codebase (direct ``bot.send_*`` calls and the ``Message.reply_*``
/ ``CallbackQuery.edit_message_text`` shortcuts alike) goes through them.
"""

from __future__ import annotations

import functools
import html
import inspect
import os
import re
from typing import Any, Dict, Iterable, Optional, Tuple
from urllib.parse import urlparse

from telegram.ext import ExtBot

_ANCHOR_RE = re.compile(
    r"""<a\s+href=["']([^"']*)["'][^>]*>(.*?)</a>""", re.IGNORECASE | re.DOTALL
)
_BLOCK_END_RE = re.compile(
    r"<br\s*/?>|</p>|</div>|</li>|</blockquote>|</pre>|</h[1-6]>", re.IGNORECASE
)
_TAG_RE = re.compile(r"</?[a-zA-Z][^>]*>")

# Bot methods whose text/caption carries Telegram-HTML when parse_mode="HTML".
_TEXT_FIELDS: Dict[str, Tuple[str, ...]] = {
    "send_message": ("text",),
    "edit_message_text": ("text",),
    "send_photo": ("caption",),
    "send_document": ("caption",),
    "send_video": ("caption",),
    "send_audio": ("caption",),
    "send_voice": ("caption",),
    "send_animation": ("caption",),
    "edit_message_caption": ("caption",),
}


def html_to_bale_text(text: str) -> str:
    """Flatten Telegram-HTML message text into plain text safe for Bale.

    ``<a href="URL">label</a>`` becomes ``label (URL)``; block boundaries
    become newlines; every other tag is dropped and HTML entities decoded.
    Bale has no code/pre formatting, so those blocks keep their text only.
    """
    if not text or "<" not in text:
        return text

    def _link(match: "re.Match[str]") -> str:
        url = match.group(1).strip()
        label = _TAG_RE.sub("", match.group(2)).strip()
        if not url:
            return label
        if not label or label == url:
            return url or label
        return f"{label} ({url})"

    text = _ANCHOR_RE.sub(_link, text)
    text = _BLOCK_END_RE.sub("\n", text)
    text = _TAG_RE.sub("", text)
    return html.unescape(text)


def _is_html(parse_mode: Any) -> bool:
    """True when *parse_mode* asks for Telegram HTML (str or ParseMode enum)."""
    return isinstance(parse_mode, str) and parse_mode.upper() == "HTML"


def _wrap_text_method(method_name: str, fields: Tuple[str, ...]) -> None:
    original = getattr(ExtBot, method_name, None)
    if original is None or getattr(original, "_bale_compat", False):
        return
    signature = inspect.signature(original)

    @functools.wraps(original)
    async def wrapper(self: ExtBot, *args: Any, **kwargs: Any) -> Any:
        try:
            bound = signature.bind(self, *args, **kwargs)
        except TypeError:
            return await original(self, *args, **kwargs)
        bound.apply_defaults()
        arguments = bound.arguments
        if _is_html(arguments.get("parse_mode")):
            for field in fields:
                value = arguments.get(field)
                if isinstance(value, str):
                    arguments[field] = html_to_bale_text(value)
        if "parse_mode" in arguments:
            arguments["parse_mode"] = None
        return await original(*bound.args, **bound.kwargs)

    wrapper._bale_compat = True  # type: ignore[attr-defined]
    setattr(ExtBot, method_name, wrapper)


def _wrap_media_group() -> None:
    original = getattr(ExtBot, "send_media_group", None)
    if original is None or getattr(original, "_bale_compat", False):
        return
    signature = inspect.signature(original)

    @functools.wraps(original)
    async def wrapper(self: ExtBot, *args: Any, **kwargs: Any) -> Any:
        try:
            bound = signature.bind(self, *args, **kwargs)
        except TypeError:
            return await original(self, *args, **kwargs)
        bound.apply_defaults()
        arguments = bound.arguments
        if _is_html(arguments.get("parse_mode")):
            caption = arguments.get("caption")
            if isinstance(caption, str):
                arguments["caption"] = html_to_bale_text(caption)
        if "parse_mode" in arguments:
            arguments["parse_mode"] = None
        for item in arguments.get("media") or ():
            if _is_html(getattr(item, "parse_mode", None)):
                caption = getattr(item, "caption", None)
                if isinstance(caption, str):
                    # PTB TelegramObjects are frozen after init.
                    object.__setattr__(item, "caption", html_to_bale_text(caption))
                object.__setattr__(item, "parse_mode", None)
        return await original(*bound.args, **bound.kwargs)

    wrapper._bale_compat = True  # type: ignore[attr-defined]
    ExtBot.send_media_group = wrapper


def _wrap_draft_streaming() -> None:
    """sendMessageDraft is Telegram-only; make it a silent no-op on Bale."""
    original = getattr(ExtBot, "send_message_draft", None)
    if original is None or getattr(original, "_bale_compat", False):
        return

    @functools.wraps(original)
    async def wrapper(self: ExtBot, *args: Any, **kwargs: Any) -> Any:
        return None

    wrapper._bale_compat = True  # type: ignore[attr-defined]
    ExtBot.send_message_draft = wrapper


def install_bale_compat() -> None:
    """Install the Bale compatibility hooks (idempotent)."""
    for name, fields in _TEXT_FIELDS.items():
        _wrap_text_method(name, fields)
    _wrap_media_group()
    _wrap_draft_streaming()


def ensure_direct_hosts(*urls: str) -> None:
    """Add the hosts of *urls* to ``NO_PROXY`` so env proxies skip them.

    The machine may export ``HTTPS_PROXY`` for other traffic (e.g. the Claude
    API); httpx (used by python-telegram-bot) honours ``NO_PROXY``, so adding
    the Bale hosts here keeps Bot API calls direct without touching the proxy
    used by everything else.
    """
    hosts = []
    for url in urls:
        host = urlparse(url).hostname
        if host and host not in hosts:
            hosts.append(host)
    if not hosts:
        return
    for var in ("NO_PROXY", "no_proxy"):
        current = [h.strip() for h in os.environ.get(var, "").split(",") if h.strip()]
        missing = [h for h in hosts if h not in current]
        if missing:
            os.environ[var] = ",".join(current + missing)
