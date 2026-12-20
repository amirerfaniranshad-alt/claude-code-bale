"""Tests for the main-menu keyboard, /menu, and the /effort button picker."""

import tempfile
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from telegram import InlineKeyboardMarkup, ReplyKeyboardMarkup
from telegram.ext import ApplicationHandlerStop

from src.bot import orchestrator as orch_mod
from src.bot.menu import MENU_LABEL_TO_COMMAND, MENU_ROWS, main_menu_keyboard
from src.bot.orchestrator import MessageOrchestrator
from src.bot.utils.effort import get_effort
from src.config import create_test_config


@pytest.fixture
def tmp_dir():
    with tempfile.TemporaryDirectory() as d:
        yield Path(d)


def _make(approved, tmp_dir):
    settings = create_test_config(
        approved_directory=str(approved),
        agentic_mode=True,
        database_url=f"sqlite:///{tmp_dir / 'data' / 'bot.db'}",
    )
    deps = {"claude_integration": None, "audit_logger": MagicMock()}
    deps["audit_logger"].log_command = AsyncMock()
    return MessageOrchestrator(settings, deps), settings, deps


def _ctx(deps=None):
    context = MagicMock()
    context.user_data = {}
    context.args = None
    context.bot_data = deps or {}
    return context


async def _tap(orchestrator, update, ctx):
    """Tap a menu button; the handler must stop propagation to other groups."""
    with pytest.raises(ApplicationHandlerStop):
        await orchestrator._handle_menu_button(update, ctx)


def _update(text):
    update = MagicMock()
    update.effective_user.id = 123
    update.effective_user.first_name = "Test"
    update.message.text = text
    update.message.reply_text = AsyncMock()
    return update


def test_main_menu_keyboard_shape():
    kb = main_menu_keyboard()
    assert isinstance(kb, ReplyKeyboardMarkup)
    assert [[b.text for b in row] for row in kb.keyboard] == [
        [label for label, _ in row] for row in MENU_ROWS
    ]
    assert len(MENU_LABEL_TO_COMMAND) == sum(len(r) for r in MENU_ROWS)
    assert MENU_LABEL_TO_COMMAND["🗂 سشن‌ها"] == "sessions"
    assert MENU_LABEL_TO_COMMAND["🔄 ری‌استارت"] == "restart"


async def test_menu_command_sends_keyboard_and_guide(tmp_dir):
    approved = tmp_dir / "approved"
    approved.mkdir()
    orchestrator, _, _ = _make(approved, tmp_dir)
    update = _update("/menu")
    await orchestrator.agentic_menu(update, _ctx())
    kwargs = update.message.reply_text.call_args.kwargs
    assert isinstance(kwargs["reply_markup"], ReplyKeyboardMarkup)
    assert "منوی اصلی" in update.message.reply_text.call_args.args[0]


@pytest.mark.parametrize(
    "label,method",
    [
        ("🗂 سشن‌ها", "agentic_sessions"),
        ("🆕 سشن جدید", "agentic_new"),
        ("📜 تاریخچه", "agentic_history"),
        ("👁 واچ", "agentic_watch"),
        ("🤖 مدل", "agentic_model"),
        ("🎚 افورت", "agentic_effort"),
        ("📊 وضعیت", "agentic_status"),
        ("📂 ریپو", "agentic_repo"),
        ("❓ راهنما", "agentic_menu"),
    ],
)
async def test_menu_button_dispatches_to_command(tmp_dir, label, method):
    approved = tmp_dir / "approved"
    approved.mkdir()
    orchestrator, _, deps = _make(approved, tmp_dir)
    spy = AsyncMock()
    setattr(orchestrator, method, spy)
    update = _update(label)
    await _tap(orchestrator, update, _ctx(deps))
    spy.assert_awaited_once()


async def test_menu_restart_button_calls_restart(tmp_dir, monkeypatch):
    approved = tmp_dir / "approved"
    approved.mkdir()
    orchestrator, _, deps = _make(approved, tmp_dir)
    spy = AsyncMock()
    monkeypatch.setattr(orch_mod, "restart_command", spy)
    await _tap(orchestrator, _update("🔄 ری‌استارت"), _ctx(deps))
    spy.assert_awaited_once()


async def test_menu_button_sessions_ignores_label_as_query(tmp_dir, monkeypatch):
    """Tapping «سشن‌ها» must list everything, not search for the label text."""
    approved = tmp_dir / "approved"
    approved.mkdir()
    orchestrator, _, deps = _make(approved, tmp_dir)
    seen = {}

    def fake_list(root, query, limit):
        seen["query"] = query
        return []

    from src.claude import external_sessions as exs

    monkeypatch.setattr(exs, "list_attachable_sessions", fake_list)
    monkeypatch.setattr(exs, "live_session_ids", lambda: set())
    await orchestrator.agentic_sessions(_update("🗂 سشن‌ها"), _ctx(deps))
    assert seen["query"] is None


async def test_unknown_text_is_not_a_menu_button(tmp_dir):
    approved = tmp_dir / "approved"
    approved.mkdir()
    orchestrator, _, deps = _make(approved, tmp_dir)
    spy = AsyncMock()
    orchestrator.agentic_status = spy
    await orchestrator._handle_menu_button(_update("سلام"), _ctx(deps))
    spy.assert_not_awaited()


async def test_menu_button_stops_propagation_to_text_group(tmp_dir):
    """Regression: button tap used to also reach the group-10 Claude handler."""
    approved = tmp_dir / "approved"
    approved.mkdir()
    orchestrator, _, deps = _make(approved, tmp_dir)
    spy = AsyncMock()
    orchestrator.agentic_sessions = spy
    with pytest.raises(ApplicationHandlerStop):
        await orchestrator._handle_menu_button(_update("🗂 سشن‌ها"), _ctx(deps))
    spy.assert_awaited_once()


async def test_agentic_text_never_forwards_menu_labels(tmp_dir):
    approved = tmp_dir / "approved"
    approved.mkdir()
    orchestrator, _, deps = _make(approved, tmp_dir)
    fake_claude = MagicMock()
    fake_claude.send_message = AsyncMock()
    deps["claude_integration"] = fake_claude
    update = _update("🗂 سشن‌ها")
    await orchestrator.agentic_text(update, _ctx(deps))
    fake_claude.send_message.assert_not_awaited()
    update.message.reply_text.assert_not_awaited()


async def test_effort_picker_buttons(tmp_dir):
    approved = tmp_dir / "approved"
    approved.mkdir()
    orchestrator, _, _ = _make(approved, tmp_dir)
    update = _update("/effort")
    await orchestrator.agentic_effort(update, _ctx())
    kwargs = update.message.reply_text.call_args.kwargs
    markup = kwargs["reply_markup"]
    assert isinstance(markup, InlineKeyboardMarkup)
    callbacks = [row[0].callback_data for row in markup.inline_keyboard]
    assert callbacks == [
        "effort:low",
        "effort:medium",
        "effort:high",
        "effort:xhigh",
        "effort:max",
        "effort:default",
    ]
    assert markup.inline_keyboard[-1][0].text == "✅ پیش‌فرض"


async def test_effort_callback_sets_effort(tmp_dir):
    approved = tmp_dir / "approved"
    approved.mkdir()
    orchestrator, _, deps = _make(approved, tmp_dir)
    context = _ctx(deps)
    update = MagicMock()
    update.effective_user.id = 123
    update.callback_query.data = "effort:high"
    update.callback_query.answer = AsyncMock()
    update.callback_query.edit_message_text = AsyncMock()
    await orchestrator._handle_effort_callback(update, context)
    assert get_effort(context) == "high"
    assert "high" in update.callback_query.edit_message_text.call_args.args[0]


async def test_effort_callback_default_clears(tmp_dir):
    approved = tmp_dir / "approved"
    approved.mkdir()
    orchestrator, _, deps = _make(approved, tmp_dir)
    context = _ctx(deps)
    context.user_data["claude_effort"] = "max"
    update = MagicMock()
    update.effective_user.id = 123
    update.callback_query.data = "effort:default"
    update.callback_query.answer = AsyncMock()
    update.callback_query.edit_message_text = AsyncMock()
    await orchestrator._handle_effort_callback(update, context)
    assert get_effort(context) is None


async def test_effort_direct_arg_and_invalid(tmp_dir):
    approved = tmp_dir / "approved"
    approved.mkdir()
    orchestrator, _, _ = _make(approved, tmp_dir)
    context = _ctx()
    context.args = ["xhigh"]
    await orchestrator.agentic_effort(_update("/effort xhigh"), context)
    assert get_effort(context) == "xhigh"

    bad = _ctx()
    bad.args = ["bogus"]
    update = _update("/effort bogus")
    await orchestrator.agentic_effort(update, bad)
    assert "نامعتبر" in update.message.reply_text.call_args.args[0]
    assert get_effort(bad) is None
