"""Tests for MessageOrchestrator.agentic_model (/model) and its buttons."""

import json
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.bot.orchestrator import MessageOrchestrator
from src.claude import desktop_gateway as dg
from src.config import create_test_config


@pytest.fixture
def tmp_dir():
    with tempfile.TemporaryDirectory() as d:
        yield Path(d)


def _make_orchestrator(approved, tmp_dir, **overrides):
    settings = create_test_config(
        approved_directory=str(approved),
        agentic_mode=True,
        database_url=f"sqlite:///{tmp_dir / 'data' / 'bot.db'}",
        **overrides,
    )
    sdk_manager = MagicMock()
    sdk_manager.config = settings
    integration = SimpleNamespace(sdk_manager=sdk_manager)
    deps = {"claude_integration": integration, "audit_logger": MagicMock()}
    deps["audit_logger"].log_command = AsyncMock()
    return MessageOrchestrator(settings, deps), settings, deps


def _ctx(bot_data=None):
    context = MagicMock()
    context.user_data = {}
    context.bot_data = bot_data if bot_data is not None else {}
    return context


def _update(args, text=None):
    update = MagicMock()
    update.effective_user.id = 123
    update.message.text = text or ("/model " + " ".join(args)).strip()
    update.message.reply_text = AsyncMock()
    context = MagicMock()
    context.args = args
    context.user_data = {}
    context.bot_data = {"audit_logger": MagicMock()}
    context.bot_data["audit_logger"].log_command = AsyncMock()
    return update, context


MODELS = [
    {"id": "claude-opus-5-5", "owned_by": "anthropic", "billing": ""},
    {"id": "claude-sonnet-5-5", "owned_by": "anthropic", "billing": ""},
    {
        "id": "claude-opus-4.7",
        "owned_by": "anthropic",
        "billing": "purchased_credits",
    },
    {"id": "gpt-6.2-astra", "owned_by": "openai", "billing": ""},
]


@pytest.fixture
def fake_gateway(monkeypatch):
    monkeypatch.setattr(dg, "list_gateway_models", lambda *a, **k: list(MODELS))


async def test_model_command_shows_claude_buttons(tmp_dir, fake_gateway):
    approved = tmp_dir / "approved"
    approved.mkdir()
    orchestrator, settings, _ = _make_orchestrator(approved, tmp_dir)

    update, context = _update([])
    await orchestrator.agentic_model(update, context)

    kwargs = update.message.reply_text.call_args.kwargs
    markup = kwargs["reply_markup"]
    labels = [row[0].text for row in markup.inline_keyboard]
    callbacks = [row[0].callback_data for row in markup.inline_keyboard]
    assert labels[0] == "claude-opus-5-5"
    assert labels[2] == "💳 claude-opus-4.7"
    assert "gpt-6.2-astra" not in labels  # non-Claude models are not buttons
    assert labels[-1] == "✅ پیش‌فرض"  # nothing selected yet
    assert callbacks[0] == "model:claude-opus-5-5"
    assert callbacks[-1] == "model:__default__"


async def test_model_button_marks_current(tmp_dir, fake_gateway):
    approved = tmp_dir / "approved"
    approved.mkdir()
    orchestrator, settings, _ = _make_orchestrator(
        approved, tmp_dir, claude_model="claude-sonnet-5-5"
    )
    update, context = _update([])
    await orchestrator.agentic_model(update, context)
    labels = [
        row[0].text
        for row in update.message.reply_text.call_args.kwargs[
            "reply_markup"
        ].inline_keyboard
    ]
    assert "✅ claude-sonnet-5-5" in labels
    assert labels[-1] == "پیش‌فرض"


async def test_model_callback_sets_and_persists(tmp_dir, fake_gateway):
    approved = tmp_dir / "approved"
    approved.mkdir()
    orchestrator, settings, deps = _make_orchestrator(approved, tmp_dir)

    update = MagicMock()
    update.effective_user.id = 123
    update.callback_query.data = "model:claude-opus-5-5"
    update.callback_query.answer = AsyncMock()
    update.callback_query.edit_message_text = AsyncMock()

    await orchestrator._handle_model_callback(update, _ctx(deps))

    assert settings.claude_model == "claude-opus-5-5"
    saved = json.loads((tmp_dir / "data" / "model_override.json").read_text("utf-8"))
    assert saved == {"model": "claude-opus-5-5"}
    update.callback_query.answer.assert_awaited_once()
    assert "claude-opus-5-5" in update.callback_query.edit_message_text.call_args[0][0]


async def test_model_callback_default_clears_override(tmp_dir, fake_gateway):
    approved = tmp_dir / "approved"
    approved.mkdir()
    orchestrator, settings, deps = _make_orchestrator(
        approved, tmp_dir, claude_model="claude-opus-5-5"
    )
    (tmp_dir / "data").mkdir(parents=True, exist_ok=True)
    (tmp_dir / "data" / "model_override.json").write_text(
        '{"model": "claude-opus-5-5"}', encoding="utf-8"
    )

    update = MagicMock()
    update.effective_user.id = 123
    update.callback_query.data = "model:__default__"
    update.callback_query.answer = AsyncMock()
    update.callback_query.edit_message_text = AsyncMock()

    await orchestrator._handle_model_callback(update, _ctx(deps))

    assert settings.claude_model is None
    assert not (tmp_dir / "data" / "model_override.json").exists()
    assert "پیش‌فرض" in update.callback_query.edit_message_text.call_args[0][0]


async def test_model_text_arg_rejects_unknown(tmp_dir, fake_gateway):
    approved = tmp_dir / "approved"
    approved.mkdir()
    orchestrator, settings, _ = _make_orchestrator(approved, tmp_dir)

    update, context = _update(["not-a-model"])
    await orchestrator.agentic_model(update, context)

    text = update.message.reply_text.call_args[0][0]
    assert "در فهرست گیت‌وی نیست" in text
    assert settings.claude_model is None


async def test_model_text_arg_accepts_non_claude_gateway_id(tmp_dir, fake_gateway):
    approved = tmp_dir / "approved"
    approved.mkdir()
    orchestrator, settings, _ = _make_orchestrator(approved, tmp_dir)

    update, context = _update(["gpt-6.2-astra"])
    await orchestrator.agentic_model(update, context)

    assert settings.claude_model == "gpt-6.2-astra"


async def test_model_default_arg(tmp_dir, fake_gateway):
    approved = tmp_dir / "approved"
    approved.mkdir()
    orchestrator, settings, _ = _make_orchestrator(
        approved, tmp_dir, claude_model="claude-opus-5-5"
    )
    update, context = _update(["default"])
    await orchestrator.agentic_model(update, context)
    assert settings.claude_model is None
    assert "به پیش‌فرض برگشت" in update.message.reply_text.call_args[0][0]


async def test_model_list_arg(tmp_dir, fake_gateway):
    approved = tmp_dir / "approved"
    approved.mkdir()
    orchestrator, settings, _ = _make_orchestrator(approved, tmp_dir)
    update, context = _update(["list"])
    await orchestrator.agentic_model(update, context)
    text = update.message.reply_text.call_args[0][0]
    assert "claude-opus-5-5" in text and "gpt-6.2-astra" in text


async def test_model_command_unreachable_gateway(tmp_dir, monkeypatch):
    approved = tmp_dir / "approved"
    approved.mkdir()
    orchestrator, settings, _ = _make_orchestrator(approved, tmp_dir)

    def boom(*a, **k):
        raise RuntimeError("no base url")

    monkeypatch.setattr(dg, "list_gateway_models", boom)
    update, context = _update([])
    await orchestrator.agentic_model(update, context)
    assert "نتوانستم فهرست" in update.message.reply_text.call_args[0][0]

    # explicit id still works when the catalogue cannot be fetched
    update2, context2 = _update(["claude-sonnet-5-5"])
    await orchestrator.agentic_model(update2, context2)
    assert settings.claude_model == "claude-sonnet-5-5"
